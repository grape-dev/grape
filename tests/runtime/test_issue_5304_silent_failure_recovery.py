"""Issue #5304：worker 派发链两类静默失败 + resume 追补消息补投 回归测试。

覆盖 Spec 三类验收场景：
1. coding 完成但 QA 自动派发失败 → 需求显式 failed + 重试 + 告警（不再静默 processing）；
2. PR merged → 关联需求单状态自动回写 pending_review（幂等、在途/终态不误伤）；
3. 终态单 cancel+resume → 追补用户消息按 seq 去重补投。
"""
import os

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_i5304_recovery.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

RK = "gitcode:test/i5304"
NUM = 53041
ISSUE_ID = f"#{NUM}"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "issue", "agent_tasks",
                      "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (RK,))
            except Exception:
                pass
        db.commit()


def _seed_issue(status="processing", stage="coding", owner="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUM))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            ("0", "", RK, NUM, "派发链缺陷", "d", status, stage, owner))
        db.commit()


def _issue_status():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, NUM)).fetchone()


def _task(status="completed"):
    from src.domains.runtime.event_store import append_event
    seq = append_event(RK, "a2a_event", title="coding", issue_id=ISSUE_ID,
                       agent_type="coding", status=status, payload={})
    return {"id": f"t5304-{seq}", "repo_key": RK, "issue_id": ISSUE_ID,
            "agent_type": "coding", "event_seq": seq}


# ===== 场景 1：QA 派发失败显式化 + 重试 + 告警 =====

class TestQaDispatchRecovery:
    def setup_method(self):
        _clean()
        from src.domains.runtime.engine import qa_dispatch_recovery as m
        m._reset_for_tests()

    def test_first_failure_marks_failed_alerts_and_schedules_retry(self, monkeypatch):
        _seed_issue()
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        alerts, schedules = [], []
        monkeypatch.setattr(m, "_notify", lambda rk, iid, body: alerts.append(body) or True)
        monkeypatch.setattr(m, "_schedule",
                            lambda task, text, attempt, attempts, delay=None:
                            schedules.append(attempt))
        monkeypatch.setenv("GRAPE_QA_DISPATCH_RETRY_ATTEMPTS", "3")
        task = _task()

        out = m.handle_qa_dispatch_failure(task, "dispatch_failed")

        assert out["failed"] is True
        assert out["scheduled"] is True
        assert _issue_status()[0] == "failed"
        assert alerts and "自动重试" in alerts[0]
        assert schedules == [1]

    def test_retry_exhausted_alerts_and_stops(self, monkeypatch):
        _seed_issue(status="failed")
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        alerts, schedules = [], []
        monkeypatch.setattr(m, "_notify", lambda rk, iid, body: alerts.append(body) or True)
        monkeypatch.setattr(m, "_schedule",
                            lambda *a, **k: schedules.append(a[2] if len(a) > 2 else 0))
        monkeypatch.setattr(
            "src.domains.runtime.engine.service.run_auto_advance_hook",
            lambda *a, **k: {"action": "none", "reason": "dispatch_failed"})
        monkeypatch.setenv("GRAPE_QA_DISPATCH_RETRY_ATTEMPTS", "2")
        task = _task()

        # 重试链内的失败由 _run_attempt 自行收口（handle 只管首次失败）
        m._run_attempt(task, "", 2, 2)

        assert schedules == []
        assert alerts and "重试 2 次后仍失败" in alerts[0]
        assert _issue_status()[0] == "failed"

    def test_retry_attempt_success_resumes_issue(self, monkeypatch):
        _seed_issue(status="failed", stage="coding")
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        scheduled = []
        monkeypatch.setattr(m, "_schedule", lambda *a, **k: scheduled.append(1))
        monkeypatch.setattr(
            "src.domains.runtime.engine.service.run_auto_advance_hook",
            lambda *a, **k: {"action": "a2a", "seq": 99, "next_role": "qa"})
        task = _task()

        m._run_attempt(task, "", 1, 3)

        assert _issue_status()[0] == "processing"
        assert scheduled == []

    def test_auto_advance_wires_recovery_for_coding(self):
        import inspect
        import src.domains.runtime.engine.service as svc
        src = inspect.getsource(svc._auto_advance_after_complete)
        assert "qa_dispatch_recovery" in src
        assert "handle_qa_dispatch_failure" in src
        # 两条收尾通道（worker complete_task / direct run_auto_advance_hook）共用同一实现
        assert "retry_attempt" in inspect.getsource(svc.run_auto_advance_hook)

    def test_notify_uses_direct_ledgered_delivery(self, monkeypatch):
        import src.domains.mgmt.public as pub
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        sent = []
        monkeypatch.setattr(pub, "get_repo_token_with_refresh", lambda rk: "tok")
        monkeypatch.setattr(
            "src.kernel.repo_key.from_repo_key", lambda rk: "test/i5304")
        monkeypatch.setattr(
            ep, "_post_issue_comment_ledgered",
            lambda repo, num, body, tok, repo_key="", origin_task="":
            sent.append((repo, str(num), body)) or True)

        assert m._notify(RK, ISSUE_ID, "[Coding Agent] 派发失败告警") is True
        assert sent == [("test/i5304", str(NUM), "[Coding Agent] 派发失败告警")]

        monkeypatch.setattr(ep, "_post_issue_comment_ledgered",
                            lambda *a, **k: False)
        assert m._notify(RK, ISSUE_ID, "[Coding Agent] 告警") is False

    def test_duplicate_first_failure_schedules_only_one_chain(self, monkeypatch):
        _seed_issue()
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        schedules, alerts = [], []
        monkeypatch.setattr(m, "_notify", lambda rk, iid, body: alerts.append(body) or True)
        monkeypatch.setattr(m, "_schedule",
                            lambda task, text, attempt, attempts, delay=None:
                            schedules.append(attempt))
        task = _task()

        first = m.handle_qa_dispatch_failure(task, "dispatch_failed")
        second = m.handle_qa_dispatch_failure(task, "dispatch_failed")

        assert first["scheduled"] is True
        assert second["scheduled"] is False
        assert schedules == [1]
        assert len(alerts) == 1

    def test_sync_exception_triggers_recovery_for_coding(self, monkeypatch):
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        calls = []
        monkeypatch.setattr(
            "src.api.session_store.get_issue_stage",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stage boom")))
        monkeypatch.setattr(
            m, "handle_qa_dispatch_failure",
            lambda task, reason, **kw: calls.append((reason, kw)) or {})

        out = svc._auto_advance_after_complete(
            {"repo_key": RK, "issue_id": ISSUE_ID, "agent_type": "coding"},
            result_text="done")

        assert out["reason"].startswith("error:")
        assert calls and calls[0][1].get("next_role") == "qa"

    def test_already_failed_by_fail_event_still_schedules_and_alerts(self, monkeypatch):
        """AC1 主失败路径：_fail_event 已先置 failed，恢复入口仍须挂链+告警。

        复现 QA 复审锚点 edd1c3cef8：_create_auto_advance_a2a 失败时 _fail_event
        先把 issue.status 置 failed，随后 handle_qa_dispatch_failure 的条件 UPDATE
        （仅 active/processing）rowcount=0 → 早退，不告警不挂链。
        """
        _seed_issue()
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        from src.domains.runtime.event_store import mark_issue_failed_after_event
        task = _task()
        # 模拟 _fail_event：派发事件失败后先把 issue.status 置 failed
        mark_issue_failed_after_event(RK, ISSUE_ID, int(task["event_seq"]))
        assert _issue_status()[0] == "failed"

        alerts, schedules = [], []
        monkeypatch.setattr(m, "_notify", lambda rk, iid, body: alerts.append(body) or True)
        monkeypatch.setattr(m, "_schedule",
                            lambda task, text, attempt, attempts, delay=None:
                            schedules.append(attempt))
        monkeypatch.setenv("GRAPE_QA_DISPATCH_RETRY_ATTEMPTS", "3")

        out = m.handle_qa_dispatch_failure(task, "dispatch_failed")

        assert out == {"failed": True, "scheduled": True, "alerted": True}
        assert schedules == [1]
        assert alerts and "自动重试" in alerts[0]
        assert _issue_status()[0] == "failed"

    def test_active_task_blocks_recovery_from_already_failed(self, monkeypatch):
        """已 failed 但仍有在跑节点时不得挂链/告警（避免误把在途单提前收口）。"""
        _seed_issue(status="failed")
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        from src.domains.runtime.event_store import append_event
        seq = append_event(RK, "a2a_event", title="inflight", issue_id=ISSUE_ID,
                           agent_type="coding", status="running", payload={})
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
                "skill_allow_user, repo_key, issue_id, agent_type, status, event_seq, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                ("t-inflight-5304", "", 0, "", 1, RK, ISSUE_ID, "coding", "running", seq))
            db.commit()
        alerts, schedules = [], []
        monkeypatch.setattr(m, "_notify", lambda rk, iid, body: alerts.append(body) or True)
        monkeypatch.setattr(m, "_schedule",
                            lambda *a, **k: schedules.append(a[2] if len(a) > 2 else 0))
        task = _task()

        out = m.handle_qa_dispatch_failure(task, "dispatch_failed")

        assert out["failed"] is False
        assert out["scheduled"] is False
        assert alerts == [] and schedules == []


class TestExceptionBranchNextRole:
    def _patch_transition(self, monkeypatch, next_role):
        import src.domains.runtime.engine.service as svc
        import src.domains.mgmt.pipeline_config as pc
        import src.api.session_store as ss
        monkeypatch.setattr(ss, "get_issue_stage",
                            lambda *a, **k: {"stage": "coding"})
        monkeypatch.setattr(ss, "get_issue_scene",
                            lambda *a, **k: ("scene-x", ""))
        monkeypatch.setattr(ss, "set_issue_stage", lambda *a, **k: True)
        monkeypatch.setattr(
            pc, "get_pipeline_transition",
            lambda *a, **k: {"node": {"id": "coding", "auto_advance": True},
                             "next_node": {"skill": next_role},
                             "next_role": next_role, "handoff": "a2a"})
        monkeypatch.setattr(
            svc, "_create_auto_advance_a2a",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dispatch boom")))

    def test_exception_uses_resolved_next_role_not_hardcoded_qa(self, monkeypatch):
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        import src.domains.runtime.engine.service as svc
        calls = []
        monkeypatch.setattr(
            m, "handle_qa_dispatch_failure",
            lambda task, reason, **kw: calls.append(kw.get("next_role")) or {})
        self._patch_transition(monkeypatch, "sre")

        out = svc._auto_advance_after_complete(
            {"repo_key": RK, "issue_id": ISSUE_ID, "agent_type": "coding"},
            result_text="done")

        assert out["reason"].startswith("error:")
        # coding→sre 的异常不得被误升级为「QA 派发失败」
        assert calls == []

    def test_exception_on_coding_to_qa_edge_still_recovers(self, monkeypatch):
        import src.domains.runtime.engine.qa_dispatch_recovery as m
        import src.domains.runtime.engine.service as svc
        calls = []
        monkeypatch.setattr(
            m, "handle_qa_dispatch_failure",
            lambda task, reason, **kw: calls.append(kw.get("next_role")) or {})
        self._patch_transition(monkeypatch, "qa")

        svc._auto_advance_after_complete(
            {"repo_key": RK, "issue_id": ISSUE_ID, "agent_type": "coding"},
            result_text="done")

        assert calls == ["qa"]


# ===== 场景 2：PR merged 自动回写需求单状态 =====

class TestPrMergedWriteback:
    def setup_method(self):
        _clean()
        from src.domains.runtime.issues_center import writeback_issue_on_pr_merged as f
        self.f = f

    def test_processing_issue_written_back_to_pending_review(self):
        _seed_issue(status="processing", stage="qa")
        res = self.f(RK, ISSUE_ID, 123, source="pull_request_merged")
        assert res == "pending_review"
        status, stage = _issue_status()
        assert status == "pending_review"
        # 不改 stage，保留 QA→SRE 部署派发链路
        assert stage == "qa"

    def test_awaiting_input_not_written_back(self):
        """awaiting_input 不回写：维持 #1573 契约（不恢复、stage 仍推进），
        合并事件不得替用户消化澄清点。"""
        _seed_issue(status="awaiting_input", stage="qa")
        res = self.f(RK, ISSUE_ID, 456, source="pull_request_merged")
        assert res == "noop:status:awaiting_input", res
        with db_lock:
            row = db.cursor().execute(
                "SELECT status, stage, completed_reason FROM issue "
                "WHERE repo_key=? AND issue_number=?", (RK, NUM)).fetchone()
        assert row[0] == "awaiting_input"
        assert row[1] == "qa"
        assert row[2] in (None, "")

    def test_idempotent_and_terminal_and_inflight_guards(self, monkeypatch):
        import src.domains.runtime.issues_center as ic
        scheduled = []
        monkeypatch.setattr(
            ic, "_schedule_pr_merged_recheck",
            lambda rk, num, pr=0, source="pr_merged": scheduled.append((rk, num, pr)))
        _seed_issue(status="processing")
        assert self.f(RK, ISSUE_ID, 1) == "pending_review"
        assert self.f(RK, ISSUE_ID, 1) == "noop:pending_review"

        _seed_issue(status="processing")
        from src.domains.runtime.event_store import append_event
        seq = append_event(RK, "a2a_event", title="run", issue_id=ISSUE_ID,
                           agent_type="qa", status="running", payload={})
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
                "skill_allow_user, repo_key, issue_id, agent_type, status, event_seq, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                ("t-inflight", "", 0, "", 1, RK, ISSUE_ID, "qa", "running", seq))
            db.commit()
        # 在途任务时 noop，但必须安排延迟复查（否则 PR merged 一次性事件永久丢失）
        assert self.f(RK, ISSUE_ID, 2) == "noop:active_task"
        assert scheduled == [(RK, NUM, 2)]
        assert _issue_status()[0] == "processing"

        _clean()
        _seed_issue(status="completed", stage="done")
        assert self.f(RK, ISSUE_ID, 3) == "noop:terminal"
        _seed_issue(status="cancelled")
        assert self.f(RK, ISSUE_ID, 4) == "noop:terminal"

    def test_pipeline_wires_writeback(self):
        import inspect
        from src.domains.runtime.pipeline import event_pipeline
        src = (inspect.getsource(event_pipeline.run_pipeline) + "".join(inspect.getsource(f) for f in event_pipeline.PIPELINE_STAGE_FUNCS))
        assert "writeback_issue_on_pr_merged" in src
        assert 'event_type == "pull_request_merged"' in src

    def test_recheck_give_up_sends_visible_alert(self, monkeypatch):
        """AC2：300s 复查窗口 give up 必须发可见告警，而非只记 warning。"""
        import src.domains.runtime.issues_center as ic
        monkeypatch.setattr(ic, "_pr_merged_recheck_attempts", {})
        monkeypatch.setattr(ic, "_pr_merged_recheck_scheduled", set())
        monkeypatch.setenv("GRAPE_PR_MERGED_RECHECK_MAX_ATTEMPTS", "2")
        key = (RK, NUM, 0)
        ic._pr_merged_recheck_attempts[key] = 2  # 已达上限，下次调用即 give up
        alerted = []
        monkeypatch.setattr(
            ic, "_notify_pr_merged_recheck_gave_up",
            lambda rk, num, pr=0, attempts=0: alerted.append((rk, num, pr, attempts)) or True)

        ic._schedule_pr_merged_recheck(RK, NUM, 0)

        assert alerted == [(RK, NUM, 0, 2)]
        assert key not in ic._pr_merged_recheck_attempts
        assert key not in ic._pr_merged_recheck_scheduled


# ===== 场景 3：终态 resume 追补消息按 seq 去重补投 =====

def _pending_comment(seq_note, cid):
    from src.domains.runtime.event_store import append_terminal_suppressed_event
    seq = append_terminal_suppressed_event(
        RK, event_type="issue_comment", title="note", issue_id=ISSUE_ID,
        source="gitcode", actor="realuser", summary="note",
        payload={"object_attributes": {"note": seq_note, "id": cid},
                 "issue": {"number": NUM}},
        entity_type="issue", comment_id=str(cid), reason="issue_terminal_pending")
    assert seq > 0
    return seq


class TestTerminalReplay:
    def setup_method(self):
        _clean()
        _seed_issue(status="cancelled", stage="coding", owner="coding")

    def test_pending_comments_replayed_once_by_seq(self, monkeypatch):
        _pending_comment("第一条追补", 5304001)
        _pending_comment("第二条追补", 5304002)
        import src.domains.runtime.engine.terminal_replay as m
        calls = []
        monkeypatch.setattr(
            "src.domains.runtime.a2a_dispatch.run_a2a_dispatch",
            lambda repo_key, seq, agent, evt, **kw:
            calls.append({"seq": seq, "agent": agent, "context": evt["payload"]["context"]})
            or {"status": "ok", "seq": seq})
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.resolve_skill_from_pipeline",
            lambda *a, **k: "coding-cli-1")

        out = m.replay_terminal_comments(RK, ISSUE_ID, "coding")

        assert out["replayed"] == 2
        assert len(calls) == 1
        assert "第一条追补" in calls[0]["context"]
        assert "第二条追补" in calls[0]["context"]
        assert m.list_pending_terminal_comments(RK, ISSUE_ID) == []

        # 再次 resume 不重复投递（按 seq 去重）
        out2 = m.replay_terminal_comments(RK, ISSUE_ID, "coding")
        assert out2["replayed"] == 0
        assert out2["reason"] == "no_pending"
        assert len(calls) == 1

    def test_batching_delivers_all_without_truncation(self, monkeypatch):
        notes = [f"第{i}条" + "x" * 1200 for i in range(1, 4)]
        for i, note in enumerate(notes):
            _pending_comment(note, 5304100 + i)
        import src.domains.runtime.engine.terminal_replay as m
        calls = []
        monkeypatch.setattr(
            "src.domains.runtime.a2a_dispatch.run_a2a_dispatch",
            lambda repo_key, seq, agent, evt, **kw:
            calls.append(evt["payload"]["context"]) or {"status": "ok", "seq": seq})
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.resolve_skill_from_pipeline",
            lambda *a, **k: "coding-cli-1")

        out = m.replay_terminal_comments(RK, ISSUE_ID, "coding")

        # 每条消息整条纳入分批、不做正文截断；三条合计 >1800，分批派发
        assert out["replayed"] == 3
        assert len(calls) == 3
        for note in notes:
            assert any(note in c for c in calls)
        assert m.list_pending_terminal_comments(RK, ISSUE_ID) == []

    def test_batch_failure_keeps_remaining_pending(self, monkeypatch):
        notes = [f"批{i}" + "x" * 1200 for i in range(1, 4)]
        for i, note in enumerate(notes):
            _pending_comment(note, 5304200 + i)
        import src.domains.runtime.engine.terminal_replay as m
        calls = []

        def _dispatch(repo_key, seq, agent, evt, **kw):
            calls.append(seq)
            if len(calls) == 1:
                return {"status": "ok", "seq": seq}
            return {"status": "failed", "seq": 0, "error": "no engine"}

        monkeypatch.setattr("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", _dispatch)
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.resolve_skill_from_pipeline",
            lambda *a, **k: "coding-cli-1")

        out = m.replay_terminal_comments(RK, ISSUE_ID, "coding")

        # 仅第一批成功标记；后续批次保持待补投，未成功绝不误标已补投
        assert out["replayed"] == 1
        pending = m.list_pending_terminal_comments(RK, ISSUE_ID)
        assert len(pending) == 2
        assert pending[0]["note"] in notes and pending[1]["note"] in notes

    def test_dispatch_failure_keeps_pending(self, monkeypatch):
        _pending_comment("失败重试", 5304003)
        import src.domains.runtime.engine.terminal_replay as m
        monkeypatch.setattr(
            "src.domains.runtime.a2a_dispatch.run_a2a_dispatch",
            lambda *a, **k: {"status": "failed", "seq": 0, "error": "no engine"})
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.resolve_skill_from_pipeline",
            lambda *a, **k: "coding-cli-1")

        out = m.replay_terminal_comments(RK, ISSUE_ID, "coding")
        assert out["replayed"] == 0
        assert len(m.list_pending_terminal_comments(RK, ISSUE_ID)) == 1

    def test_failed_dispatch_retried_on_next_resume(self, monkeypatch):
        _pending_comment("重派成功", 5304004)
        import src.domains.runtime.engine.terminal_replay as m
        attempts = []

        def _dispatch(repo_key, seq, agent, evt, **kw):
            attempts.append(seq)
            if len(attempts) == 1:
                return {"status": "failed", "seq": 0, "error": "no engine"}
            return {"status": "ok", "seq": seq}

        monkeypatch.setattr("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", _dispatch)
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.resolve_skill_from_pipeline",
            lambda *a, **k: "coding-cli-1")

        first = m.replay_terminal_comments(RK, ISSUE_ID, "coding")
        assert first["replayed"] == 0
        assert len(m.list_pending_terminal_comments(RK, ISSUE_ID)) == 1

        second = m.replay_terminal_comments(RK, ISSUE_ID, "coding")
        assert second["replayed"] == 1
        assert len(attempts) == 2
        assert attempts[0] == attempts[1]
        assert m.list_pending_terminal_comments(RK, ISSUE_ID) == []

        from src.domains.runtime.event_store import get_events
        evs = [e for e in get_events(RK, issue_id=ISSUE_ID, limit=20)
               if e.get("event_type") == "a2a_event"]
        assert any(e.get("status") == "running" for e in evs)
        assert not any(e.get("status") == "failed" for e in evs)

    def test_resume_route_wires_replay(self):
        import inspect
        from src.domains.runtime.routes import issues as iss
        from src.domains.runtime import issue_resume
        # 恢复主体在共用 core（评论 /resume 与卡片按钮同实现），端点只做归属校验与 to_thread。
        assert "issue_resume_core" in inspect.getsource(iss.resume_issue)
        assert "replay_terminal_comments" in inspect.getsource(issue_resume.issue_resume_core)
        # 派发入口对终态单评论落待补投事件
        from src.domains.runtime.pipeline import event_pipeline
        assert "issue_terminal_pending" in (inspect.getsource(event_pipeline.run_pipeline) + "".join(inspect.getsource(f) for f in event_pipeline.PIPELINE_STAGE_FUNCS))


# ===== 场景 4：终态待补投守卫优先于 #4170 交付终态守卫 =====

class _FakeVcsClient:
    def __init__(self, state):
        self._state = state

    def get_issue_state(self, issue_number):
        return self._state


def _seed_merged_event(issue_id=ISSUE_ID):
    from src.domains.runtime.event_store import append_event
    append_event(
        RK, "pull_request_merged", title="merge carrier PR", issue_id=issue_id,
        agent_type="sre", source="gitcode", status="completed",
        payload={"issue_number": NUM})


def _comment_payload(note="恢复后请补投这条", cid=53049001):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i5304"},
        "object_attributes": {"noteable_type": "Issue", "iid": NUM,
                              "note": note, "id": cid},
        "issue": {"iid": NUM, "number": NUM},
        "user": {"username": "realuser5304"},
    }


def _run_comment(payload=None):
    import json
    from src.domains.runtime.pipeline.event_pipeline import run_pipeline
    raw = json.dumps(payload or _comment_payload()).encode()
    headers = {"X-GitCode-Event": "Note Hook"}
    return run_pipeline(raw, headers, account="test/i5304",
                        repo_key_override="test/i5304")


class TestTerminalPendingOrdering:
    def _patch_closed(self, monkeypatch):
        import src.domains.runtime.issues_center as ic
        monkeypatch.setattr(ic, "_pr_vcs_client",
                            lambda repo_key: _FakeVcsClient("closed"))

    def test_failed_terminal_comment_queued_not_delivery_suppressed(self, monkeypatch):
        """已合 PR + 仓库 closed 的 failed 单：追补评论必须进待补投队列。

        旧实现 #4170 交付终态守卫在前，先短路成 terminal_delivery_suppressed，
        永不进入 #5304 待补投队列 → resume 后静默丢消息。
        """
        _clean()
        _seed_issue(status="failed", stage="coding", owner="coding")
        _seed_merged_event()
        self._patch_closed(monkeypatch)

        res = _run_comment()

        assert res.get("skipped") == "issue_terminal_pending"
        from src.domains.runtime.engine.terminal_replay import (
            list_pending_terminal_comments,
        )
        pending = list_pending_terminal_comments(RK, ISSUE_ID)
        assert len(pending) == 1
        assert "恢复后请补投这条" in pending[0]["note"]

    def test_cancelled_terminal_comment_queued_not_delivery_suppressed(self, monkeypatch):
        _clean()
        _seed_issue(status="cancelled", stage="coding", owner="coding")
        _seed_merged_event()
        self._patch_closed(monkeypatch)

        res = _run_comment(_comment_payload(note="cancelled 补投", cid=53049002))

        assert res.get("skipped") == "issue_terminal_pending"
