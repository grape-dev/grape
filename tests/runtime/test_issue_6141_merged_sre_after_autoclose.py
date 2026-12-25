# -*- coding: utf-8 -*-
"""Issue #6141：PR 合入自动关单后 sre 发布任务仍可推进。

覆盖：
- S1 `issue_pending_release` 判定「阶段未到 sre 且未发布」；已发布/已到 sre/done/
  cancelled 一律不放宽。
- S2 路由：stage=pending_review + owner_agent=issue_closed（自动关单收口）且未发布 →
  pull_request_merged 路由到 sre；普通 pending_review（owner=qa）维持原逻辑。
- S3 集成：PR merged + 自动关单 + 未发布 → 产生 sre 事件且 stage 推进到 sre。
- S4 幂等：已有已完成 sre 事件（已发布）→ 不重复派发 sre。
- S5 A2A 门禁：合入自动关单 + 未发布的 sre 交办不被 issue_closed 拦截。
"""
from __future__ import annotations

import json

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:XOcto/i6141-repo"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue_state", "issue", "devops_agent_session",
                  "devops_pipeline_scene", "managed_repos", "event_skipped",
                  "event_active_guard"):
            c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'gitcode:XOcto/i6141-repo%'")
        db.commit()
    try:
        from src.domains.runtime import pr_issue_auto_close as pac
        with pac.db_lock:
            c = pac.db.cursor()
            c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key IN (?, ?)",
                      (_REPO, "gitcode:owner/repo"))
            pac.db.commit()
    except Exception:
        pass


def _seed_issue(stage="pending_review", owner="issue_closed", status="completed",
                completed_reason="issue_closed", release_result="", repo_key=_REPO):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason, stage, owner_agent, release_result) "
            "VALUES (0, 'tester', ?, 6141, 'merged autoclose', ?, ?, ?, ?, ?)",
            (repo_key, status, completed_reason, stage, owner, release_result))
        db.commit()


def _seed_sre_completed_event():
    from src.domains.runtime.event_store import append_event
    seq = append_event(
        _REPO, "a2a_event", title="A2A: sre", issue_id="#6141",
        source="a2a", agent_type="sre", summary="A2A: → sre",
        payload={"issue_number": "6141"}, status="completed")
    assert seq > 0
    return seq


def _seed_sre_scene():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
            "VALUES (?, 'XOcto', 'i6141-repo', 'XOcto/i6141-repo', 0, 'scene-6141', '', 'wt-6141', 'grape_bot')",
            (_REPO,))
        nodes = [{"tag": "sre", "id": "sre", "skill": "sre-cli", "enabled": True,
                  "engine_runtime_ids": [77]}]
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled, advanced_options) "
            "VALUES (?,?,?,?,1,0,?)",
            ("scene-6141", "scene-6141", _REPO, json.dumps(nodes),
             json.dumps({"work_branch": "weekly-mys"})))
        db.commit()


def _merge_payload(pr_num=6141, issue_num=6141):
    attrs = {"action": "merge", "target_branch": "weekly-mys", "iid": pr_num,
             "title": f"fix: #{issue_num}", "source_branch": f"feat/issue-{issue_num}",
             "state": "merged"}
    return json.dumps({
        "object_attributes": attrs,
        "project": {"path_with_namespace": "XOcto/i6141-repo"},
        "user": {"username": "human_user"},
    }).encode()


def _sre_events():
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, status FROM events WHERE repo_key=? "
            "AND event_type='pull_request_merged' AND agent_type='sre'",
            (_REPO,)).fetchall()


def _stage():
    with db_lock:
        row = db.cursor().execute(
            "SELECT stage FROM issue WHERE repo_key=? AND issue_number=6141",
            (_REPO,)).fetchone()
    return (row[0] if row else "")


class TestIssuePendingRelease:
    """S1：待发布判定口径。"""

    def setup_method(self, method):
        _clean()

    def teardown_method(self):
        _clean()

    def test_autoclosed_pending_review_is_pending_release(self):
        from src.domains.runtime.issues_center import issue_pending_release
        _seed_issue()
        assert issue_pending_release(_REPO, 6141) is True

    def test_completed_sre_event_marks_released(self):
        from src.domains.runtime.issues_center import issue_pending_release
        _seed_issue()
        _seed_sre_completed_event()
        assert issue_pending_release(_REPO, 6141) is False

    def test_stage_sre_or_done_not_pending(self):
        from src.domains.runtime.issues_center import issue_pending_release
        _seed_issue(stage="sre", owner="sre", status="processing", completed_reason="")
        assert issue_pending_release(_REPO, 6141) is False
        _seed_issue(stage="done", owner="user", status="completed", completed_reason="manual")
        assert issue_pending_release(_REPO, 6141) is False

    def test_cancelled_and_release_result_not_pending(self):
        from src.domains.runtime.issues_center import issue_pending_release
        _seed_issue(status="cancelled", completed_reason="user_cancelled")
        assert issue_pending_release(_REPO, 6141) is False
        _seed_issue(release_result="deployed_success")
        assert issue_pending_release(_REPO, 6141) is False


class TestMergedRouting:
    """S2：路由放宽只针对自动关单形态。"""

    def setup_method(self, method):
        _clean()

    def teardown_method(self):
        _clean()

    def _route(self, stage, owner):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_issue_stage_agent
        payload = {"object_attributes": {"iid": 6141, "title": "fix: #6141",
                                         "state": "merged", "action": "merge"}}
        return _resolve_issue_stage_agent(_REPO, "pull_request_merged", payload, "issue")

    def test_autoclose_pending_review_routes_sre(self):
        _seed_issue(stage="pending_review", owner="issue_closed")
        assert self._route("pending_review", "issue_closed") == "sre"

    def test_normal_pending_review_keeps_original(self):
        _seed_issue(stage="pending_review", owner="qa", status="processing",
                    completed_reason="")
        assert self._route("pending_review", "qa") == ""

    def test_qa_stage_routes_sre_regression(self):
        _seed_issue(stage="qa", owner="qa", status="processing", completed_reason="")
        assert self._route("qa", "qa") == "sre"

    def test_coding_stage_unreleased_routes_sre(self):
        _seed_issue(stage="coding", owner="coding", status="processing", completed_reason="")
        assert self._route("coding", "coding") == "sre"

    def test_coding_stage_released_keeps_coding(self):
        _seed_issue(stage="coding", owner="coding", status="processing", completed_reason="")
        _seed_sre_completed_event()
        assert self._route("coding", "coding") == "coding"


def _run(monkeypatch):
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.runtime.engine.engine_select as es
    import src.domains.runtime.pr_merged_sre_retry as retry_mod
    monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 0)
    monkeypatch.setattr(es, "get_scene_pool_engine_ids", lambda *a, **kw: None)
    monkeypatch.setattr(retry_mod, "schedule_pr_merged_sre_retry", lambda *a, **kw: True)
    from unittest.mock import patch as _patch
    with _patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""), \
         _patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        ep.run_pipeline(_merge_payload(), {"X-GitCode-Event": "Merge Request Hook"},
                        account="XOcto/i6141-repo")


class TestMergedAfterAutoclose:
    """S3/S4：自动关单后 sre 推进 + 幂等。"""

    def setup_method(self, method):
        _clean()
        import src.domains.runtime.pr_merged_sre_retry as mod
        mod._reset_registry()
        self._mod = mod

    def teardown_method(self):
        _clean()
        self._mod._reset_registry()

    def test_merged_autoclose_still_dispatches_sre(self, monkeypatch):
        _seed_sre_scene()
        _seed_issue(stage="pending_review", owner="issue_closed")
        _run(monkeypatch)
        assert _sre_events(), "自动关单后应仍派发 sre 发布任务"
        assert _stage() == "sre", f"阶段应推进到 sre，实际 {_stage()}"

    def test_already_released_does_not_redispatch(self, monkeypatch):
        _seed_sre_scene()
        _seed_issue(stage="pending_review", owner="issue_closed")
        _seed_sre_completed_event()
        before = len(_sre_events())
        _run(monkeypatch)
        after = len(_sre_events())
        assert after == before, "已完成发布的 Issue 不得重复派发 sre"
        assert _stage() == "pending_review", "已发布时不应改写阶段"

    def test_qa_stage_regression_still_dispatches(self, monkeypatch):
        _seed_sre_scene()
        _seed_issue(stage="qa", owner="qa", status="processing", completed_reason="")
        _run(monkeypatch)
        assert _sre_events(), "qa 阶段合入仍应派发 sre（回归）"
        assert _stage() == "sre"

    def test_merged_at_coding_dispatches_sre(self, monkeypatch):
        _seed_sre_scene()
        _seed_issue(stage="coding", owner="coding", status="processing", completed_reason="")
        _run(monkeypatch)
        assert _sre_events(), "coding 阶段合入且未发布应派发 sre"
        assert _stage() == "sre", f"阶段应推进到 sre，实际 {_stage()}"

    def test_merged_at_coding_released_does_not_redispatch(self, monkeypatch):
        _seed_sre_scene()
        _seed_issue(stage="coding", owner="coding", status="processing", completed_reason="")
        _seed_sre_completed_event()
        before = len(_sre_events())
        _run(monkeypatch)
        after = len(_sre_events())
        assert after == before, "已完成发布的 coding 阶段不得重复派发 sre"
        assert _stage() == "coding", "已发布时不应改写阶段"


class TestA2AGate:
    """S5：合入自动关单 + 未发布的 sre 交办不被 issue_closed 拦截。"""

    def _clean_gate(self):
        from src.kernel.session_manager import db as kdb, db_lock as klock
        from src.domains.runtime import pr_issue_auto_close as pac
        with klock:
            c = kdb.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=6141", (_REPO,))
            kdb.commit()
        with pac.db_lock:
            c = pac.db.cursor()
            c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key IN (?, ?)",
                      (_REPO, "gitcode:owner/repo"))
            pac.db.commit()

    def setup_method(self, method):
        self._clean_gate()

    def teardown_method(self):
        self._clean_gate()

    def _mark_merged_closed(self, repo_key="gitcode:owner/repo"):
        from src.domains.runtime import pr_issue_auto_close as pac
        with pac.db_lock:
            c = pac.db.cursor()
            c.execute(
                "INSERT INTO grape_t_pr_issue_auto_close "
                "(repo_key, pr_number, issue_number, status, reason, created_at, updated_at) "
                "VALUES (?, 6141, '6141', ?, 'merged', datetime('now'), datetime('now'))",
                (repo_key, pac._CLOSED))
            pac.db.commit()

    def test_merged_autoclosed_sre_not_blocked(self):
        from tests.runtime._a2a_guard_support import A2AGuardTestBase
        base = A2AGuardTestBase()
        client = base._setup()
        try:
            _seed_issue(stage="pending_review", owner="issue_closed",
                        repo_key="gitcode:owner/repo")
            self._mark_merged_closed()
            resp = client.post("/api/a2a", json={
                "agent": "sre",
                "payload": {
                    "repository": "owner/repo", "account": "owner/repo",
                    "issue_number": "6141", "context": "release pending",
                },
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data.get("skipped") != "issue_closed", data
            assert data.get("reason_code") != "issue_closed", data
        finally:
            base._clean()

    def test_human_closed_sre_still_blocked(self):
        from tests.runtime._a2a_guard_support import A2AGuardTestBase
        base = A2AGuardTestBase()
        client = base._setup()
        try:
            # 无「合入自动关单」登记 → 人工关闭，sre 仍应被 issue_closed 拦截
            _seed_issue(stage="pending_review", owner="issue_closed",
                        repo_key="gitcode:owner/repo")
            resp = client.post("/api/a2a", json={
                "agent": "sre",
                "payload": {
                    "repository": "owner/repo", "account": "owner/repo",
                    "issue_number": "6141", "context": "closed manually",
                },
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data.get("skipped") == "issue_closed", data
        finally:
            base._clean()