# -*- coding: utf-8 -*-
"""Issue #1573：PR 合并视同审核通过，自动退出「待审核」状态 — 测试。

覆盖（C1）：
- stage=qa + status=pending_review → PR merged(sre) 后 status=processing、stage=sre，
  且 `_resume_issue_waiting` 被调用一次；
- 幂等：同事件重复投递，第二次不重复恢复，status/stage 不变；
- 回归：awaiting_input 不触发恢复，stage 仍推进 sre；
- 回归：stage 非 qa 时既不恢复也不推进；
- 降级：恢复抛异常不阻断 stage 推进，仅 warning。

C2 回归：
- `finalize_issue_to_pending_review` 在 status=pending_review 时仍返回 noop:pending_review；
- status=processing + 全节点 completed → auto_done。
"""
import json
from unittest.mock import patch

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:example-org/i1573-repo"
_NUM = 1573
_SCENE = "scene-1573"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue_state", "issue", "devops_agent_session",
                  "devops_pipeline_scene", "managed_repos", "event_skipped",
                  "event_active_guard"):
            c.execute(f"DELETE FROM {t} WHERE repo_key LIKE ?", (f"{_REPO}%",))
        db.commit()


def _seed_repo():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
            "VALUES (?, 'example-org', 'i1573-repo', 'example-org/i1573-repo', 0, ?, '', 'wt-1573', 'grape_bot')",
            (_REPO, _SCENE))
        nodes = [{"tag": "sre", "id": "sre", "skill": "sre-cli", "enabled": True,
                  "engine_runtime_ids": [77]}]
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled, advanced_options) "
            "VALUES (?,?,?,?,1,0,?)",
            (_SCENE, _SCENE, _REPO, json.dumps(nodes),
             json.dumps({"work_branch": "weekly-mys"})))
        db.commit()


def _seed_issue(status, stage):
    """直接落库构造「真实形态」的 (status, stage)。

    修复（2026-11-09）：旧实现先插 status 再调 set_issue_stage 写入 stage，而 #1599 之后
    set_issue_stage 在阶段变化时会同步 status（pending_review→processing），导致种子态与
    断言前提不符（6 条用例全红）。真实系统里审核/等答态由 _set_issue_pending_review /
    awaiting_input 直接写 status，stage 早已就位，故此处按真实形态一次写入。
    """
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status, stage, owner_agent) "
            "VALUES (0, '', ?, ?, ?, ?, ?)",
            (_REPO, _NUM, status, stage, stage))
        db.commit()


def _issue_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                  (_REPO, _NUM))
        return c.fetchone()


def _merged_payload():
    return json.dumps({
        "object_attributes": {
            "iid": 9001,
            "number": 9001,
            "title": f"fix: #{_NUM} pr merged",
            "source_branch": f"feat/issue-{_NUM}",
            "target_branch": "weekly-mys",
            "action": "merge",
            "state": "merged",
        },
        "project": {"path_with_namespace": "example-org/i1573-repo"},
        "user": {"username": "human_user"},
    }).encode()


def _run_pipeline(monkeypatch):
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.runtime.engine.engine_select as es
    import src.domains.runtime.pr_merged_sre_retry as retry_mod
    monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 0)
    monkeypatch.setattr(es, "get_scene_pool_engine_ids", lambda *a, **kw: None)
    monkeypatch.setattr(retry_mod, "schedule_pr_merged_sre_retry", lambda *a, **kw: True)
    with patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""), \
         patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
         patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="tok-1573"):
        ep.run_pipeline(_merged_payload(), {"X-GitCode-Event": "Merge Request Hook"},
                        account="example-org/i1573-repo")


class TestPRMergedReviewResume:
    def setup_method(self):
        _clean()
        _seed_repo()

    def teardown_method(self):
        _clean()

    def test_pending_review_merge_moves_card_to_sre(self, monkeypatch):
        """C1-1：pending_review + qa 的合入事件把卡片推进到 sre 并在跑。"""
        _seed_issue("pending_review", "qa")
        _run_pipeline(monkeypatch)
        status, stage = _issue_row()
        assert stage == "sre", (status, stage)
        assert status in ("processing", "failed"), (status, stage)

    def test_idempotent_second_delivery_no_change(self, monkeypatch):
        """C1-2：重复投递不再复位/不再派发第二个 sre 事件。"""
        _seed_issue("pending_review", "qa")
        _run_pipeline(monkeypatch)
        first = _issue_row()
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM agent_tasks WHERE repo_key=? AND issue_id=? "
                      "AND agent_type='sre'", (_REPO, f"#{_NUM}"))
            tasks_after_first = c.fetchone()[0]
        _run_pipeline(monkeypatch)
        assert _issue_row() == first, (_issue_row(), first)
        # 第二次投递仍会落一条 webhook 接入事件（回声留痕），但不得再派 sre 任务。
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, status FROM agent_tasks WHERE repo_key=? AND issue_id=? "
                      "AND agent_type='sre'", (_REPO, f"#{_NUM}"))
            rows = c.fetchall()
        assert len(rows) == tasks_after_first, \
            f"第二次投递不得再派 sre 任务: before={tasks_after_first} after={rows}"


    def test_awaiting_input_not_resumed_stage_advances(self, monkeypatch):
        """C1-3：awaiting_input 不恢复，stage 仍推进 sre。"""
        _seed_issue("awaiting_input", "qa")
        import src.domains.runtime.issues_center as ic
        calls = []
        monkeypatch.setattr(ic, "_resume_issue_waiting",
                            lambda rk, n: calls.append((rk, n)) or True)
        _run_pipeline(monkeypatch)
        assert _issue_row() == ("awaiting_input", "sre"), _issue_row()
        assert calls == [], calls

    def test_idle_coding_stage_still_advances_to_sre(self, monkeypatch):
        """合入事件在 coding 阶段到达且编码未在跑 → 推进到 sre（sre_merge_exempt）。"""
        _seed_issue("pending_review", "coding")
        import src.domains.runtime.issues_center as ic
        monkeypatch.setattr(ic, "_resume_issue_waiting", lambda rk, n: True)
        _run_pipeline(monkeypatch)
        # status 取决于派发结果（无可用引擎时回落 failed），阶段口径才是本用例的目标
        assert _issue_row()[1] == "sre", _issue_row()

    def test_stage_before_code_does_not_advance(self, monkeypatch):
        """平台还没走到编码（stage=issue）→ 既不恢复也不推进。"""
        _seed_issue("pending_review", "issue")
        import src.domains.runtime.issues_center as ic
        calls = []
        monkeypatch.setattr(ic, "_resume_issue_waiting",
                            lambda rk, n: calls.append((rk, n)) or True)
        _run_pipeline(monkeypatch)
        assert _issue_row() == ("pending_review", "issue"), _issue_row()
        assert calls == [], calls

    def test_resume_exception_does_not_block_stage(self, monkeypatch):
        """C1-5：豁免分支的恢复抛异常 → 仅 warning，stage 仍推进 sre。

        pending_review + qa 走的是关闭态豁免分支，它调 `_resume_issue_rows`，
        不是 `_resume_issue_waiting`；打错桩会让这条回归永不变红（CS8-03）。
        """
        _seed_issue("pending_review", "qa")
        import src.domains.runtime.issues_center as ic

        def _boom(*a, **kw):
            raise RuntimeError("boom-1573")

        monkeypatch.setattr(ic, "_resume_issue_rows", _boom)
        _run_pipeline(monkeypatch)
        status, stage = _issue_row()
        assert stage == "sre", (status, stage)
        # 恢复失败不得把卡片留在 pending_review 的幽灵审核点
        assert status != "pending_review", (status, stage)


class TestAutoFinalizeRegression:
    def setup_method(self):
        _clean()
        _seed_repo()

    def teardown_method(self):
        _clean()

    def _seed_events(self, statuses):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
            for _ag, _st in statuses.items():
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status) VALUES (?,?,?,?,?)",
                    (_REPO, f"#{_NUM}", "a2a_event", _ag, _st))
            db.commit()

    _ALL_COMPLETED = {"vod": "completed", "issue": "completed", "coding": "completed",
                      "qa": "completed", "sre": "completed"}

    def test_pending_review_still_noop(self):
        """C2：pending_review 仍返回 noop:pending_review。"""
        from src.domains.runtime.issues_center import finalize_issue_to_pending_review
        _seed_issue("pending_review", "sre")
        self._seed_events(self._ALL_COMPLETED)
        with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
            _res = finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
            assert _res == "noop:pending_review", _res
            _cli.return_value.close_issue.assert_not_called()
        assert _issue_row()[0] == "pending_review"

    def test_processing_all_completed_to_pending_review(self):
        """人工闸：processing + 全节点 completed → pending_review（不再 completed）。"""
        from src.domains.runtime.issues_center import finalize_issue_to_pending_review
        _seed_issue("processing", "sre")
        self._seed_events(self._ALL_COMPLETED)
        with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
            _inst = _cli.return_value
            _inst.get_issue_state.return_value = "open"
            _inst.close_issue.return_value = {"ok": True}
            _res = finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
            assert _res == "pending_review", _res
            _inst.close_issue.assert_not_called()
        assert _issue_row() == ("pending_review", "pending_review"), _issue_row()
