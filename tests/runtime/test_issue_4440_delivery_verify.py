"""Issue #4440：Coding 交付核实（统一入口 + 双收尾路径）回归测试。

缺陷背景：Coding（atomcode-bug-fix 工作流）以 ACP end_turn 提前结束后仍被记为
成功，无关联 PR 也放行进下游（QA/自动流转）。修复后：

- 统一入口 ``delivery_verify.verify_coding_delivery``（无 PR / 查询失败 fail-closed，
  有 PR 放行；仅对核实清单内 skill 生效）；
- 远程 Worker 收尾 ``service.complete_task`` 与 direct 收尾
  ``direct_executor._execute_agent_inner`` 共用同一入口；
- 未通过 → 状态改记「Coding 未交付」（failed + 结构化错误码 + 原因），
  成功路径自动推进不触发；
- 其他 Coding 工作流（skill 未命中清单）行为零改动。
"""
import inspect
import json
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_i4440_delivery.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

REPO = "gitcode:i4440/dev-repo"
VERIFY_SKILL = "atomcode-bug-fix"


# ===== 工具：假 VCS client（三种场景：无 PR / 查询失败 / 有 PR） =====

class _StubVcsClient:
    def __init__(self, prs=None, error=None, boom=False):
        self._prs = prs if prs is not None else []
        self._error = error
        self._boom = boom

    def list_prs(self, state="all", **kw):
        if self._boom:
            raise RuntimeError("network unreachable")
        if self._error:
            return {"error": self._error}
        return list(self._prs)


def _pr(num, issue=4440):
    """结构化关联 fixture：`issues` 是 PR↔Issue 的权威关联信号（正文 #N 不参与）。"""
    pr = {"number": num, "title": f"pr #{num}"}
    if issue is not None:
        pr["issues"] = [{"number": issue}]
    return pr


@pytest.fixture(autouse=True)
def _env_default(monkeypatch):
    monkeypatch.delenv("GRAPE_DELIVERY_VERIFY_SKILLS", raising=False)


@pytest.fixture()
def _vcs(monkeypatch):
    """替换 issues_center._pr_vcs_client；返回计数器 dict（断言外呼次数）。"""
    import src.domains.runtime.issues_center as issues_center
    state = {"n": 0}

    def _factory(repo_key, prs=None, error=None, boom=False, none=False):
        def _client(rk):
            state["n"] += 1
            return None if none else _StubVcsClient(prs, error, boom)
        monkeypatch.setattr(issues_center, "_pr_vcs_client", _client)
        return state
    return _factory


# ===== 统一入口：交付核实单元测试 =====

class TestVerifyCodingDelivery:
    def _verify(self, issue_id="#4440", skill=VERIFY_SKILL, agent_type="coding"):
        from src.domains.runtime.engine.delivery_verify import verify_coding_delivery
        return verify_coding_delivery(REPO, issue_id, agent_type, skill)

    def test_not_applies_for_other_agent(self):
        r = self._verify(agent_type="qa")
        assert r["applies"] is False and r["delivered"] is True

    def test_not_applies_for_other_skill(self):
        r = self._verify(skill="coding-cli-1")
        assert r["applies"] is False and r["delivered"] is True

    def test_skill_match_case_insensitive(self):
        assert self._verify(skill="AtomCode-Bug-Fix")["applies"] is True

    def test_env_override_skill_list(self, monkeypatch):
        monkeypatch.setenv("GRAPE_DELIVERY_VERIFY_SKILLS", "my-flow,other-flow")
        from src.domains.runtime.engine.delivery_verify import (
            delivery_verify_skills, delivery_verify_applies)
        assert delivery_verify_skills() == ("my-flow", "other-flow")
        assert delivery_verify_applies("coding", "my-flow") is True
        assert delivery_verify_applies("coding", VERIFY_SKILL) is False

    def test_no_issue_number(self, _vcs):
        calls = _vcs(REPO)
        r = self._verify(issue_id="")
        assert r["applies"] is True and r["delivered"] is False
        assert r["code"] == "no_issue_number"
        assert calls["n"] == 0, "无需求编号不得外呼查询"

    def test_safe_wrapper_does_not_kill_other_skills_on_crash(self, monkeypatch):
        """核实链路异常兜底只作用于命中清单的工作流，未命中清单不得误杀。"""
        import src.domains.runtime.engine.delivery_verify as dv

        def _boom(*a, **k):
            raise RuntimeError("boom")
        monkeypatch.setattr(dv, "verify_coding_delivery", _boom)
        other = dv.verify_coding_delivery_safe(REPO, "#4440", "coding", "coding-cli-1")
        assert other["applies"] is False and other["delivered"] is True
        selected = dv.verify_coding_delivery_safe(REPO, "#4440", "coding", VERIFY_SKILL)
        assert selected["applies"] is True and selected["delivered"] is False
        assert selected["code"] == "pr_query_failed"

    def test_issue_ident_parse_dedup(self):
        """伪 id 解析与编号解析共用同一规范化实现（复审判断项：去重复解析）。"""
        from src.domains.runtime.engine.delivery_verify import (
            _issue_number_of, is_pr_subscription_issue_id)
        assert is_pr_subscription_issue_id("#pr_123_scene") is True
        assert _issue_number_of("#pr_123_scene") == 0
        assert _issue_number_of(" #4440 ") == 4440

    def test_pr_subscription_pseudo_issue_id_skips(self, _vcs):
        calls = _vcs(REPO)
        r = self._verify(issue_id="#pr_123_scene")
        assert r["applies"] is False and r["delivered"] is True, "PR 订阅不是新交付目标，双路径同口径跳过"
        assert calls["n"] == 0, "PR 订阅不得外呼查询"

    def test_no_linked_pr(self, _vcs):
        _vcs(REPO, prs=[])
        r = self._verify()
        assert r["delivered"] is False and r["code"] == "no_linked_pr"
        assert "无关联 PR" in r["reason"]

    def test_query_error_dict(self, _vcs):
        _vcs(REPO, error="403 forbidden")
        r = self._verify()
        assert r["delivered"] is False and r["code"] == "pr_query_failed"
        assert "403" in r["reason"]

    def test_query_exception(self, _vcs):
        _vcs(REPO, boom=True)
        r = self._verify()
        assert r["delivered"] is False and r["code"] == "pr_query_failed"

    def test_no_bot_token_is_query_failure(self, _vcs):
        _vcs(REPO, none=True)
        r = self._verify()
        assert r["delivered"] is False and r["code"] == "pr_query_failed"
        assert "bot token" in r["reason"]

    def test_delivered_with_linked_pr(self, _vcs):
        _vcs(REPO, prs=[_pr(101), _pr(102, issue=None)])
        r = self._verify()
        assert r["delivered"] is True and r["prs"] == [101]

    def test_pr_related_via_inner_issue_nums(self, _vcs):
        _vcs(REPO, prs=[{"number": 9, "issues": [{"number": 4440}]}])
        r = self._verify()
        assert r["delivered"] is True and r["prs"] == [9]


# ===== 远程 Worker 收尾路径：service.complete_task =====

WSEQ = 94440
WTASK = "t_i4440_worker"


def _seed_worker_task(skill=VERIFY_SKILL, issue_id="#4440", agent_type="coding",
                      event_type="a2a_event"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (WTASK,))
        c.execute("DELETE FROM events WHERE seq=?", (WSEQ,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at) "
            "VALUES (?, 'sess-4440', 0, ?, ?, ?, ?, 'running', 'p', '/tmp', ?, ?, ?)",
            (WTASK, REPO, issue_id, agent_type, event_type, skill, WSEQ,
             "2026-11-25T16:00:00+00:00"))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 'A2A: → coding', '')",
            (WSEQ, REPO, issue_id, "a2a_event", "coding"))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result_text, errors FROM agent_tasks WHERE id=?",
                  (WTASK,))
        row = c.fetchone()
    return row


def _event_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result FROM events WHERE seq=?", (WSEQ,))
        row = c.fetchone()
    return row


def _event_failure_info():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT failure_info FROM events WHERE seq=?", (WSEQ,))
        row = c.fetchone()
    return json.loads(row[0] or "{}") if row else {}


@pytest.fixture()
def _worker_hooks(monkeypatch):
    """屏蔽 complete_task 的外呼/推进副作用，记录自动推进调用。"""
    import src.domains.runtime.engine.service as svc
    import src.api.event_archive as event_archive
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.mgmt.vcs as mgmt_vcs
    import src.domains.runtime.engine.backend_health as backend_health
    advances = []
    notes = []
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete",
                        lambda *a, **k: advances.append(a))
    monkeypatch.setattr(backend_health, "note_task_success",
                        lambda rid: notes.append(rid))
    monkeypatch.setattr(event_archive, "finalize_event_archive", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda *a, **k: None)
    return {"advances": advances, "notes": notes}


def _complete(skill=VERIFY_SKILL, issue_id="#4440", agent_type="coding", exit_code=0,
              event_type="a2a_event"):
    from src.domains.runtime.engine.service import complete_task
    _seed_worker_task(skill, issue_id, agent_type, event_type)
    complete_task(WTASK, json.dumps({"actions": ["x"], "conclusion": "done"}),
                  exit_code=exit_code)


class TestWorkerCompleteTaskPath:
    def test_no_pr_marks_not_delivered_and_blocks_advance(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[])
        _complete()
        row = _task_row()
        assert row[0] == "failed", "无关联 PR 不得记录为成功"
        assert row[1] == 1
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED"
                   for e in errs), f"结构化错误码缺失: {errs}"
        ev = _event_row()
        assert ev[0] == "failed"
        assert "Coding 未交付" in (ev[2] or "")
        assert not _worker_hooks["advances"], "未交付不得触发成功路径自动推进"
        assert not _worker_hooks["notes"], "未交付不得释放后端成功态（副作用须在核实后）"

    def test_query_failure_marks_not_delivered(self, _vcs, _worker_hooks):
        _vcs(REPO, error="500 server error")
        _complete()
        assert _task_row()[0] == "failed", "查询失败不静默记成功"
        assert "Coding 未交付" in (_event_row()[2] or "")
        assert not _worker_hooks["advances"]
        assert not _worker_hooks["notes"]

    def test_delivered_with_pr_records_success(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[_pr(101)])
        _complete()
        row = _task_row()
        assert row[0] == "completed" and row[1] == 0
        assert _event_row()[0] == "completed"
        assert len(_worker_hooks["advances"]) == 1, "核实通过才推进下游"
        assert _worker_hooks["notes"], "核实通过才释放后端成功态"

    def test_other_skill_unchanged_no_verify(self, _vcs, _worker_hooks):
        calls = _vcs(REPO, prs=[])
        _complete(skill="coding-cli-1", event_type="issue_comment")
        assert _task_row()[0] == "completed", "非 A2A、非核实清单工作流行为不变"
        assert calls["n"] == 0, "未命中清单不得外呼查询"
        assert len(_worker_hooks["advances"]) == 1

    def test_no_issue_id_marks_not_delivered(self, _vcs, _worker_hooks):
        """命中核实清单但无需求编号 → 同样核实并记未交付（不得 fail-open）。"""
        calls = _vcs(REPO, prs=[])
        _complete(issue_id="")
        row = _task_row()
        assert row[0] == "failed", "无需求编号不得记录为成功（模块契约 no_issue_number）"
        assert row[1] == 1
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED"
                   and e.get("code") == "no_issue_number" for e in errs), errs
        assert "Coding 未交付" in (_event_row()[2] or "")
        assert calls["n"] == 0, "无需求编号不得外呼查询"
        assert not _worker_hooks["advances"]
        assert not _worker_hooks["notes"]

    def test_non_coding_agent_skips_gate(self, _vcs, _worker_hooks):
        calls = _vcs(REPO, prs=[])
        _complete(agent_type="qa", skill=VERIFY_SKILL)
        assert _task_row()[0] == "completed"
        assert calls["n"] == 0

    def test_structured_output_revival_requires_delivery(self, _vcs, _worker_hooks):
        """-15 + actions/conclusion 的「复活为 completed」通道同样要经过核实。"""
        _vcs(REPO, prs=[])
        _complete(exit_code=-15)
        row = _task_row()
        assert row[0] == "failed", "非零退出码 + 自述不是交付证据，不得复活为成功"
        assert row[1] == 1
        assert "Coding 未交付" in (_event_row()[2] or "")
        assert not _worker_hooks["advances"]
        assert not _worker_hooks["notes"]

    def test_structured_output_revival_with_pr_succeeds(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[_pr(101)])
        _complete(exit_code=-15)
        row = _task_row()
        assert row[0] == "completed" and row[1] == 0
        assert _event_row()[0] == "completed"

    def test_pr_subscription_skips_gate_symmetry(self, _vcs, _worker_hooks):
        """worker 对 PR 订阅伪 issue_id 与 direct 同口径跳过（不误判未交付）。"""
        calls = _vcs(REPO, prs=[])
        _complete(issue_id="#pr_123_scene")
        assert _task_row()[0] == "completed", "PR 订阅不是新交付目标"
        assert calls["n"] == 0, "PR 订阅不得外呼查询"
        assert len(_worker_hooks["advances"]) == 1


class TestTransientDegradeDeliveryGate:
    """transient_retry 降级为 completed 也是成功通道，须先过交付核实。"""

    def _degrade(self):
        from src.domains.runtime.engine.transient_retry import retry_transient_task
        _seed_worker_task()
        return retry_transient_task(
            WTASK, -1, "connection reset by peer", has_output=True,
            tool_uses=[{"cmd": "grape git push origin feat/issue-4440"}],
            result_text="代码已推送")

    def test_transient_degrade_blocked_without_pr(self, _vcs):
        _vcs(REPO, prs=[])
        r = self._degrade()
        assert r is False, "交付核实未通过不得降级为 completed"
        row = _task_row()
        assert row[0] == "running", "保持 running，交由调用方判死写 failed"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED"
                   for e in errs), f"结构化错误码缺失: {errs}"

    def test_transient_degrade_allowed_with_pr(self, _vcs):
        _vcs(REPO, prs=[_pr(101)])
        r = self._degrade()
        assert r is True
        assert _task_row()[0] == "completed", "有可核实 PR 才允许降级完成"

    def test_complete_task_propagates_transient_block(self, _vcs, _worker_hooks,
                                                      monkeypatch):
        """瞬时降级被核实拒绝 → 调用方落 exit_code=1 + 「Coding 未交付」前缀。"""
        import src.domains.runtime.engine.transient_retry as tr
        _vcs(REPO, prs=[])
        _seed_worker_task()
        blocked = {"applies": True, "delivered": False, "code": "no_linked_pr",
                   "reason": "Issue #4440 在托管平台无关联 PR", "prs": []}

        def _blocked_retry(task_id, exit_code, error_text, **kw):
            out = kw.get("delivery_out")
            if out is not None:
                out.update(blocked)
            return False

        monkeypatch.setattr(tr, "retry_transient_task", _blocked_retry)
        from src.domains.runtime.engine.service import complete_task
        complete_task(WTASK, "代码已推送", exit_code=-1)
        row = _task_row()
        assert row[0] == "failed" and row[1] == 1, "瞬时降级被拒须落 failed + exit_code=1"
        assert "Coding 未交付" in (_event_row()[2] or ""), "事件 result 必须带未交付前缀"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED"
                   for e in errs), errs
        fi = _event_failure_info()
        assert fi.get("phase") == "completion_gate", fi
        assert fi.get("phase_label") == "完成校验阶段", fi
        assert fi.get("error_type") == "DeliveryVerificationUnverified", fi
        assert fi.get("error_code") == "CODING_DELIVERY_UNVERIFIED", fi
        assert fi.get("message") == blocked["reason"], fi
        assert not _worker_hooks["advances"]
        assert not _worker_hooks["notes"]


class TestLateReportPromotionGate:
    """enrich_task_on_late_report 的 failed→completed 提升也是成功通道（复审 Spec 2）。"""

    def _seed_failed_placeholder(self):
        _seed_worker_task()
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET status='failed', self_reported=1, "
                      "exit_code=0, result_text='' WHERE id=?", (WTASK,))
            c.execute("UPDATE events SET status='failed' WHERE seq=?", (WSEQ,))
            db.commit()

    def test_promotion_blocked_without_pr(self, _vcs):
        _vcs(REPO, prs=[])
        self._seed_failed_placeholder()
        structured = json.dumps({"actions": ["x"], "conclusion": "done"})
        from src.domains.runtime.engine.service import enrich_task_on_late_report
        r = enrich_task_on_late_report(WTASK, structured)
        assert r == "blocked", "无关联 PR 不得提升为 completed"
        row = _task_row()
        assert row[0] == "failed", "保持 failed"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED"
                   for e in errs), errs

    def test_promotion_allowed_with_pr(self, _vcs):
        _vcs(REPO, prs=[_pr(101)])
        self._seed_failed_placeholder()
        structured = json.dumps({"actions": ["x"], "conclusion": "done"})
        from src.domains.runtime.engine.service import enrich_task_on_late_report
        r = enrich_task_on_late_report(WTASK, structured)
        assert r == "promoted"
        assert _task_row()[0] == "completed"


# ===== direct 收尾路径：direct_executor._execute_agent_inner =====

DTASK = "t_i4440_direct"
DSEQ = 94441


@pytest.fixture()
def _direct_env(monkeypatch, tmp_path):
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.engine.executor as executor_mod
    import src.domains.runtime.event_store as event_store
    import src.api.session_store as session_store
    import src.domains.runtime.engine.instances as instances
    import src.kernel.prompt_builder as pb
    import src.domains.runtime.issues_center as issues_center
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.insight.public as insight_public
    import src.domains.runtime.engine.transient_retry as transient_retry
    import src.domains.runtime.engine.repogit as repogit

    fails = []
    # coding 是 git agent：direct 收尾链路会先建 worktree（不 mock 会真连远端）。
    monkeypatch.setattr(repogit, "ensure_issue_worktree",
                        lambda *a, **k: str(tmp_path / "ws"))
    # 临时工作区不属于目标仓库，跳过仓库归属守卫（与既有 direct 用例同口径）。
    monkeypatch.setattr(repogit, "repo_session_mismatch_block", lambda *a, **k: None)
    statuses = []
    events_done = []
    advances = []
    recorded_errors = []
    idles = []

    monkeypatch.setattr(ep, "_fail_event",
                        lambda seq, reason, exit_code=1, diag=None: fails.append(reason))
    monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(ep, "resolve_actor_account", lambda evt, rk: "tester")
    monkeypatch.setattr(ep, "get_agent_display_name", lambda at: at)
    monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
    def _inject_identity(env_extra, *a, **k):
        env_extra["GIT_COMMIT_USERNAME"] = env_extra.get("GIT_COMMIT_USERNAME") or "grape_bot"
        env_extra["GIT_COMMIT_EMAIL"] = (env_extra.get("GIT_COMMIT_EMAIL")
                                         or "grape_bot@users.noreply.gitcode.com")
    monkeypatch.setattr(ep, "_inject_bot_agent_env", _inject_identity)
    monkeypatch.setattr(ep, "_read_scene_linked_repos", lambda *a, **k: "")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_result_to_pr", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(direct_executor_mod(), "_materialize_workdir_and_skill_gate",
                        lambda **kw: (kw.get("prompt", ""), True))
    monkeypatch.setattr(session_store, "get_or_create_issue_session",
                        lambda rk, at, iid, pr="": {"id": "sess-4440"})
    monkeypatch.setattr(session_store, "guard_issue_session_pointer", lambda s, backend: "")
    monkeypatch.setattr(session_store, "is_subtask_mode_enabled", lambda rk, iid: False)
    monkeypatch.setattr(event_store, "evaluate_agent_output",
                        lambda at, tools, text: (True, text or "done"))
    monkeypatch.setattr(event_store, "update_event_config", lambda *a, **k: None)

    def _evt_complete(seq, status, exit_code=0, result="", **kw):
        events_done.append({"seq": seq, "status": status, "exit_code": exit_code,
                            "result": result, "kw": kw})
    monkeypatch.setattr(event_store, "update_event_complete", _evt_complete)

    def _upd_status(tid, status, **kw):
        statuses.append((tid, status, kw))
    monkeypatch.setattr(svc, "update_task_status", _upd_status)
    monkeypatch.setattr(svc, "set_task_signal", lambda *a, **k: None)
    monkeypatch.setattr(svc, "get_task", lambda tid: {})
    monkeypatch.setattr(svc, "run_auto_advance_hook",
                        lambda *a, **k: (advances.append(a) or {"action": ""}))
    monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "p")
    monkeypatch.setattr(pb, "resolve_task_server_env", lambda rid: {})
    monkeypatch.setattr(instances, "runtime_instance_name", lambda rid: "oc-test")
    monkeypatch.setattr(issues_center, "finalize_issue_to_pending_review", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")

    def _append_err(tid, entry):
        recorded_errors.append((tid, entry))
    monkeypatch.setattr(transient_retry, "_append_task_error", _append_err)
    monkeypatch.setattr(direct_executor_mod(), "_mark_session_idle",
                        lambda rk: idles.append(rk))

    class _StubUsage:
        def start(self):
            pass

        def feed(self, *a, **k):
            pass

        def finish(self, *a, **k):
            pass

    monkeypatch.setattr(insight_public, "master_usage_for_task", lambda *a, **k: _StubUsage())

    def _fake_stream(*a, **k):
        yield ("done", {"exit_code": 0, "text": "task done", "oc_session_id": "",
                        "errors": [], "stderr": ""})

    monkeypatch.setattr(executor_mod, "stream_devops_agent", _fake_stream)

    return {"fails": fails, "statuses": statuses, "events": events_done,
            "advances": advances, "errors": recorded_errors, "idles": idles}


def direct_executor_mod():
    import src.domains.runtime.engine.direct_executor as de
    return de


def _run_direct(skill=VERIFY_SKILL, issue_id="#4440", event_type="a2a_event"):
    de = direct_executor_mod()
    evt = {"repo_key": REPO, "repository": "i4440/dev-repo", "issue_id": issue_id,
           "type": event_type, "payload": {}}
    de._execute_agent_inner(REPO, DSEQ, "coding", "opencode", skill, evt, 0, DTASK)


class TestDirectExecPath:
    def test_no_pr_marks_not_delivered(self, _vcs, _direct_env):
        _vcs(REPO, prs=[])
        _run_direct()
        assert not _direct_env["fails"]
        assert _direct_env["statuses"], "必须写入终态"
        tid, status, kw = _direct_env["statuses"][-1]
        assert status == "failed", "direct 无关联 PR 不得记成功"
        assert kw.get("exit_code") == 1, "direct 交付失败须与 worker 同口径 exit_code=1"
        assert any(e[0] == DTASK and e[1].get("error_code") == "CODING_DELIVERY_UNVERIFIED"
                   for e in _direct_env["errors"]), "结构化错误码必须落档"
        ev = _direct_env["events"][-1]
        assert ev["status"] == "failed"
        assert ev["exit_code"] == 1
        assert "Coding 未交付" in (ev["result"] or "")
        assert not _direct_env["advances"], "direct 未交付不得触发自动推进"
        assert not _direct_env["idles"], "未交付不得重置会话成功态（副作用须在核实后）"

    def test_query_failure_marks_not_delivered(self, _vcs, _direct_env):
        _vcs(REPO, error="403 forbidden")
        _run_direct()
        assert _direct_env["statuses"][-1][1] == "failed"
        assert "Coding 未交付" in (_direct_env["events"][-1]["result"] or "")
        assert not _direct_env["advances"]

    def test_delivered_with_pr_records_success(self, _vcs, _direct_env):
        _vcs(REPO, prs=[_pr(201)])
        _run_direct()
        assert _direct_env["statuses"][-1][1] == "completed"
        assert _direct_env["statuses"][-1][2].get("exit_code") == 0
        assert _direct_env["events"][-1]["status"] == "completed"
        assert _direct_env["advances"], "核实通过才推进（auto-advance 钩子执行）"
        assert _direct_env["idles"], "核实通过才重置会话成功态"

    def test_other_skill_unchanged(self, _vcs, _direct_env):
        calls = _vcs(REPO, prs=[])
        _run_direct(skill="coding-cli-1", event_type="issue_comment")
        assert _direct_env["statuses"][-1][1] == "completed", "非 A2A、非核实清单工作流行为不变"
        assert calls["n"] == 0
        assert _direct_env["advances"]

    def test_pr_subscription_skips_gate_symmetry(self, _vcs, _direct_env):
        calls = _vcs(REPO, prs=[])
        _run_direct(issue_id="#pr_123_scene")
        assert _direct_env["statuses"][-1][1] == "completed", "PR 订阅不是新交付目标"
        assert calls["n"] == 0, "PR 订阅不得外呼查询"

    def test_no_issue_id_marks_not_delivered(self, _vcs, _direct_env):
        """命中核实清单但无需求编号 → direct 同样核实并记未交付（不得 fail-open）。"""
        calls = _vcs(REPO, prs=[])
        _run_direct(issue_id="")
        tid, status, kw = _direct_env["statuses"][-1]
        assert status == "failed", "无需求编号不得记成功"
        assert kw.get("exit_code") == 1
        assert "Coding 未交付" in (_direct_env["events"][-1]["result"] or "")
        assert calls["n"] == 0
        assert not _direct_env["advances"]
        assert not _direct_env["idles"]

    def test_transient_block_propagates_reason(self, _vcs, _direct_env, monkeypatch,
                                               tmp_path):
        """direct 瞬时降级被核实拒绝 → exit_code=1 + 「Coding 未交付」前缀。"""
        import src.domains.runtime.engine.executor as executor_mod
        _vcs(REPO, prs=[])
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (DTASK,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "issue_id, agent_type, event_type, status, prompt, cwd, skill, event_seq) "
                "VALUES (?, 'sess-4440', 0, ?, ?, 'coding', 'a2a_event', 'running', "
                "'p', '/tmp', ?, ?)",
                (DTASK, REPO, "#4440", VERIFY_SKILL, DSEQ))
            db.commit()

        def _transient_stream(*a, **k):
            yield ("tool_use", {"cmd": "grape git push origin feat/issue-4440"})
            yield ("done", {"exit_code": 1, "text": "已修复上游请求超时问题",
                            "oc_session_id": "",
                            "errors": ["connection reset by peer"], "stderr": ""})
        monkeypatch.setattr(executor_mod, "stream_devops_agent", _transient_stream)
        _run_direct()
        tid, status, kw = _direct_env["statuses"][-1]
        assert status == "failed" and kw.get("exit_code") == 1
        assert "Coding 未交付" in (_direct_env["events"][-1]["result"] or "")
        fi = (_direct_env["events"][-1].get("kw") or {}).get("failure_info") or {}
        assert fi.get("phase") == "completion_gate", fi
        assert fi.get("phase_label") == "完成校验阶段", fi
        assert fi.get("error_type") == "DeliveryVerificationUnverified", fi
        assert fi.get("error_code") == "CODING_DELIVERY_UNVERIFIED", fi
        assert "无关联 PR" in str(fi.get("message") or ""), fi
        assert "超时" not in str(fi.get("message") or ""), fi
        assert fi.get("next_step"), fi
        assert not _direct_env["advances"]


# ===== 双路径共用同一入口（源级守卫） =====

class TestSharedEntrySourceGuard:
    def test_both_paths_call_same_entry(self):
        """两条收尾路径必须调用同一 verify_coding_delivery（禁止两套逻辑分叉）。"""
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.engine.direct_executor as de
        svc_src = inspect.getsource(svc.complete_task) + "".join(
            inspect.getsource(f) for f in (svc.COMPLETE_TASK_STAGE_FUNCS + svc.COMPLETE_TASK_STAGE_HELPERS))
        de_src = inspect.getsource(de._execute_agent_inner)
        assert "verify_coding_delivery" in svc_src, "worker 收尾必须调用统一核实入口"
        assert "verify_coding_delivery" in de_src, "direct 收尾必须调用统一核实入口"

    def test_worker_gate_before_auto_advance(self):
        """核实必须在成功判定/自动推进之前（exit_code 覆盖先于 completed 分支）。"""
        import src.domains.runtime.engine.service as svc
        src = inspect.getsource(svc.complete_task) + "".join(
            inspect.getsource(f) for f in (svc.COMPLETE_TASK_STAGE_FUNCS + svc.COMPLETE_TASK_STAGE_HELPERS))
        assert src.index("verify_coding_delivery") < src.index(
            "_schedule_auto_advance_after_complete"), "核实入口必须在自动推进之前"

    def test_direct_gate_before_terminal_write(self):
        import src.domains.runtime.engine.direct_executor as de
        src = inspect.getsource(de._execute_agent_inner)
        assert src.index("verify_coding_delivery") < src.index(
            "update_task_status(task_id, new_status"), "direct 核实必须在终态写入之前"


# ===== Issue #6390：A2A 进入的 coding 无关联 PR = 零交付 =====

A2A_ISSUE = "#6390"


class TestA2AEnteredZeroDelivery:
    """A2A 进入的 coding 任务以 PR 为交付目标，无关联 PR 即零交付（不置 completed）。"""

    def _verify(self, entered_via_a2a, skill="coding-cli-1", issue_id=A2A_ISSUE):
        from src.domains.runtime.engine.delivery_verify import verify_coding_delivery
        return verify_coding_delivery(REPO, issue_id, "coding", skill, entered_via_a2a)

    def test_unit_a2a_no_pr_is_zero_delivery(self, _vcs):
        _vcs(REPO, prs=[])
        r = self._verify(entered_via_a2a=True)
        assert r["applies"] is True and r["delivered"] is False
        assert r["code"] == "zero_delivery"
        assert r["next_step"], "零交付必须携带可操作下一步"

    def test_unit_dispatch_skill_skips_zero_delivery(self, _vcs):
        """组织派发节点（org-dispatch-cli）交付物是子 Issue/派发记录，不要求 PR。"""
        from src.domains.runtime.engine.delivery_verify import verify_coding_delivery
        r = verify_coding_delivery(REPO, "#5", "coding", "org-dispatch-cli",
                                   entered_via_a2a=True)
        assert r["applies"] is False and r["delivered"] is True, r

    def test_worker_a2a_dispatch_skill_completes_without_pr(self, _vcs, _worker_hooks):
        """A2A 派发节点无 PR 也应按成功收尾（#6390 零交付不适用于 org-dispatch-cli）。"""
        _vcs(REPO, prs=[])
        _complete(skill="org-dispatch-cli", issue_id="#5", event_type="a2a_event")
        assert _task_row()[0] == "completed" and _task_row()[1] == 0
        assert _worker_hooks["advances"]

    def test_unit_a2a_delivered_with_pr_keeps_success(self, _vcs):
        _vcs(REPO, prs=[_pr(301, issue=6390)])
        r = self._verify(entered_via_a2a=True)
        assert r["delivered"] is True and r["prs"] == [301]

    def test_unit_no_pr_non_a2a_keeps_no_linked_pr(self, _vcs):
        _vcs(REPO, prs=[])
        r = self._verify(entered_via_a2a=False, skill=VERIFY_SKILL)
        assert r["code"] == "no_linked_pr"
        assert not r["next_step"]

    def test_worker_a2a_other_skill_no_pr_is_zero_delivery(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[])
        _complete(skill="coding-cli-1", issue_id=A2A_ISSUE, event_type="a2a_event")
        row = _task_row()
        assert row[0] == "failed" and row[1] == 1, "A2A 零交付不得记录为成功"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("code") == "zero_delivery"
                   and e.get("next_step") for e in errs), errs
        ev = _event_row()
        assert ev[0] == "failed" and "下一步" in (ev[2] or "")
        assert not _worker_hooks["advances"]
        assert not _worker_hooks["notes"]

    def test_worker_a2a_delivered_with_pr_succeeds(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[_pr(302, issue=6390)])
        _complete(skill="coding-cli-1", issue_id=A2A_ISSUE, event_type="a2a_event")
        assert _task_row()[0] == "completed" and _task_row()[1] == 0
        assert _worker_hooks["advances"]

    def test_direct_a2a_other_skill_no_pr_is_zero_delivery(self, _vcs, _direct_env):
        _vcs(REPO, prs=[])
        _run_direct(skill="coding-cli-1", issue_id=A2A_ISSUE, event_type="a2a_event")
        tid, status, kw = _direct_env["statuses"][-1]
        assert status == "failed" and kw.get("exit_code") == 1
        assert any(e[0] == DTASK and e[1].get("code") == "zero_delivery"
                   and e[1].get("next_step") for e in _direct_env["errors"])
        assert "下一步" in (_direct_env["events"][-1]["result"] or "")
        assert not _direct_env["advances"]
        assert not _direct_env["idles"]

    def test_direct_a2a_delivered_with_pr_succeeds(self, _vcs, _direct_env):
        _vcs(REPO, prs=[_pr(303, issue=6390)])
        _run_direct(skill="coding-cli-1", issue_id=A2A_ISSUE, event_type="a2a_event")
        assert _direct_env["statuses"][-1][1] == "completed"
        assert _direct_env["statuses"][-1][2].get("exit_code") == 0
        assert _direct_env["advances"]


class TestDeliveryAttribution:
    """Issue #7434：交付核实失败的归因必须落 completion_gate，不看 result_text 关键词。"""

    def test_worker_attribution_ignores_timeout_text(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[])
        _seed_worker_task(skill="coding-cli-1", issue_id=A2A_ISSUE,
                          event_type="a2a_event")
        from src.domains.runtime.engine.service import complete_task
        complete_task(WTASK, "已修复上游请求超时问题，仍未创建 PR", exit_code=0)
        fi = _event_failure_info()
        errs = json.loads(_task_row()[3] or "[]")
        entry = next(e for e in errs if isinstance(e, dict)
                     and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED")
        assert fi.get("phase") == "completion_gate", fi
        assert fi.get("phase_label") == "完成校验阶段", fi
        assert fi.get("error_type") == "DeliveryVerificationUnverified", fi
        assert fi.get("error_code") == "CODING_DELIVERY_UNVERIFIED", fi
        assert fi.get("message") == entry.get("message"), fi
        assert "超时" not in str(fi.get("message") or ""), fi

    def test_direct_attribution_ignores_timeout_text(self, _vcs, _direct_env,
                                                     monkeypatch):
        import src.domains.runtime.engine.executor as executor_mod
        _vcs(REPO, prs=[])

        def _fake_stream_timeout(*a, **k):
            yield ("done", {"exit_code": 0,
                            "text": "已修复上游请求超时问题，仍未创建 PR",
                            "oc_session_id": "", "errors": [], "stderr": ""})

        monkeypatch.setattr(executor_mod, "stream_devops_agent", _fake_stream_timeout)
        _run_direct()
        ev = _direct_env["events"][-1]
        fi = (ev.get("kw") or {}).get("failure_info") or {}
        errs = [e[1] for e in _direct_env["errors"] if e[0] == DTASK]
        entry = next(e for e in errs
                     if isinstance(e, dict) and e.get("error_code") == "CODING_DELIVERY_UNVERIFIED")
        assert fi.get("phase") == "completion_gate", fi
        assert fi.get("phase_label") == "完成校验阶段", fi
        assert fi.get("error_type") == "DeliveryVerificationUnverified", fi
        assert fi.get("error_code") == "CODING_DELIVERY_UNVERIFIED", fi
        assert fi.get("message") == entry.get("message"), fi
        assert "超时" not in str(fi.get("message") or ""), fi


# ===== Issue #6748：Gitee 字母数字 ident 的交付核实 =====

GITEE_IDENT = "#IL2G9R"


class TestGiteeAlnumIssueIdent:
    """字母数字 ident 按平台原生形态解析与匹配，不再剥离数字（#IL2G9R ≠ 29）。"""

    def _verify(self, issue_id=GITEE_IDENT):
        from src.domains.runtime.engine.delivery_verify import verify_coding_delivery
        return verify_coding_delivery(REPO, issue_id, "coding", VERIFY_SKILL)

    def test_issue_number_keeps_native_ident(self):
        from src.domains.runtime.engine.delivery_verify import _issue_number_of
        assert _issue_number_of(GITEE_IDENT) == "IL2G9R"
        assert _issue_number_of("IL2G9R") == "IL2G9R"
        assert _issue_number_of("#4440") == 4440, "纯数字编号仍为 int，零回归"

    def test_delivered_via_issues_array(self, _vcs):
        _vcs(REPO, prs=[{"number": 1, "issues": [{"number": "IL2G9R"}]}])
        r = self._verify()
        assert r["delivered"] is True and r["prs"] == [1]

    def test_delivered_via_title(self, _vcs):
        _vcs(REPO, prs=[{"number": 2, "title": "feat: fix #IL2G9R"}])
        r = self._verify()
        assert r["delivered"] is True and r["prs"] == [2]

    def test_delivered_via_body(self, _vcs):
        _vcs(REPO, prs=[{"number": 3, "title": "feat: fix", "body": "关联 #IL2G9R"}])
        r = self._verify()
        assert r["delivered"] is True and r["prs"] == [3]

    def test_no_pr_reason_keeps_native_ident(self, _vcs):
        _vcs(REPO, prs=[])
        r = self._verify()
        assert r["delivered"] is False and r["code"] == "no_linked_pr"
        assert "Issue #IL2G9R" in r["reason"], "错误文案必须保留原始 ident"
        assert "Issue #29" not in r["reason"], "不得出现剥离字母后的伪数字"

    def test_fenced_ident_in_body_not_matched(self, _vcs):
        _vcs(REPO, prs=[{"number": 4, "title": "feat: fix",
                         "body": "```\n#IL2G9R\n```\n`#IL2G9R`"}])
        r = self._verify()
        assert r["delivered"] is False and r["code"] == "no_linked_pr"

    def test_worker_path_gitee_ident_completes(self, _vcs, _worker_hooks):
        """收尾链路（issue_id 取自 agent_tasks）对字母数字 ident 同样判交付。"""
        _vcs(REPO, prs=[{"number": 5, "issues": [{"number": "IL2G9R"}]}])
        _complete(issue_id=GITEE_IDENT, event_type="a2a_event")
        row = _task_row()
        assert row[0] == "completed" and row[1] == 0
        assert _worker_hooks["advances"]

    def test_worker_path_gitee_ident_no_pr_reports_ident(self, _vcs, _worker_hooks):
        _vcs(REPO, prs=[])
        _complete(issue_id=GITEE_IDENT, event_type="a2a_event")
        assert _task_row()[0] == "failed"
        assert "Issue #IL2G9R" in (_event_row()[2] or "")
        assert "Issue #29" not in (_event_row()[2] or "")
