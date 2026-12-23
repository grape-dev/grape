"""Issue #6715：trigger_pipeline=false 建单的 no-dispatch 标记全链生效回归测试。

覆盖：
1. false 建单：标记持久化、stage=created、无同步派发；
2. VCS 回投 issue_opened 回声：派发入口读标记跳过、不落 events、写 event_skipped 审计；
3. true 建单：不写标记、保持既有一路派发；
4. 挂单显式触发：清除标记后正常入链。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import asyncio
import functools
import json
from unittest.mock import patch

from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/issue6715-test"
USER = {"id": 1, "username": "tester", "auth_type": "api_key"}

PIPELINE_CALLS = []


def _pipeline_stub(raw, headers, account=None, repo_key_override=None):
    PIPELINE_CALLS.append((raw, headers))
    return {"seq": 100}


def _cleanup():
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key=?",
            "DELETE FROM event_skipped WHERE repo_key=?",
            "DELETE FROM issue WHERE repo_key=?",
            "DELETE FROM agent_tasks WHERE repo_key=?",
            "DELETE FROM issue_state WHERE repo_key=?",
            "DELETE FROM grape_t_issue_external_sync WHERE repo_key=?",
        ):
            try:
                c.execute(sql, (REPO,))
            except Exception:
                pass
        db.commit()
    del PIPELINE_CALLS[:]


def _fresh(test_func):
    @functools.wraps(test_func)
    def wrapper(self):
        _cleanup()
        try:
            return test_func(self)
        finally:
            _cleanup()
    return wrapper


def _create(body_overrides: dict) -> dict:
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    body = TaskCreateBody(repo_key=REPO, title="Issue6715 Test Task",
                          description="Test description", **body_overrides)
    with patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               return_value={"number": 200}), \
         patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.domains.runtime.issues_center._get_issue_title", return_value=""), \
         patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
               side_effect=_pipeline_stub):
        return asyncio.run(create_task_via_issue(body, USER))


def _marker(issue_number="200"):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT no_dispatch FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, issue_number))
        row = c.fetchone()
    return int(row[0] or 0) if row else None


def _stage():
    from src.api.session_store import get_issue_stage
    return str((get_issue_stage(REPO, "#200") or {}).get("stage") or "")


def _events_count() -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=?", (REPO, "#200"))
        return int(c.fetchone()[0] or 0)


def _agent_task_count() -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM agent_tasks WHERE repo_key=?", (REPO,))
        return int(c.fetchone()[0] or 0)


def _skipped_reasons():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY rowid DESC", (REPO,))
        return [r[0] for r in c.fetchall()]


def _issue_opened_payload():
    return {
        "object_kind": "issue",
        "project": {"path_with_namespace": "owner/issue6715-test"},
        "object_attributes": {"iid": 200, "number": 200, "title": "Issue6715 Test Task",
                              "description": "Test description", "action": "open", "id": 200},
        "user": {"username": "grape_bot"},
    }


def _run_issue_opened():
    from src.domains.runtime.pipeline.event_pipeline import run_pipeline
    raw = json.dumps(_issue_opened_payload()).encode()
    return run_pipeline(raw, {"X-GitCode-Event": "Issue Hook"},
                        account="owner/issue6715-test", repo_key_override=REPO)


class TestCreateWithoutDispatch:
    @_fresh
    def test_false_persists_marker_and_skips_sync(self):
        result = _create({"trigger_pipeline": False})
        assert result["created"] is True
        assert result["trigger_pipeline"] is False
        assert _marker() == 1
        assert _stage() == "created"
        assert len(PIPELINE_CALLS) == 0
        assert _events_count() == 0

    @_fresh
    def test_true_keeps_dispatch_and_clears_marker(self):
        result = _create({"trigger_pipeline": True})
        assert result["trigger_pipeline"] is True
        assert _marker() == 0
        assert _stage() == "vod"
        assert len(PIPELINE_CALLS) == 1

    @_fresh
    def test_false_card_keeps_description_and_creator(self):
        _create({"trigger_pipeline": False})
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT title, task_description, created_by FROM issue "
                "WHERE repo_key=? AND issue_number=?", (REPO, 200)).fetchone()
        assert row[0] == "Issue6715 Test Task"
        assert row[1] == "Test description"
        assert row[2] == "tester"

    @_fresh
    def test_false_card_creator_not_overwritten_by_assignee(self):
        _create({"trigger_pipeline": False, "assignee": "alice"})
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT created_by, assignee FROM issue "
                "WHERE repo_key=? AND issue_number=?", (REPO, 200)).fetchone()
        assert row[0] == "tester"
        assert row[1] == "alice"


class TestIssueOpenedEchoSuppressed:
    @_fresh
    def test_webhook_echo_skipped_when_marker_set(self):
        assert _create({"trigger_pipeline": False})["created"] is True
        res = _run_issue_opened()
        assert res.get("skipped") == "trigger_pipeline_false"
        assert _events_count() == 0
        assert _agent_task_count() == 0
        assert _stage() == "created"
        assert "trigger_pipeline_false" in _skipped_reasons()

    @_fresh
    def test_webhook_echo_not_skipped_when_no_marker(self):
        assert _create({"trigger_pipeline": True})["created"] is True
        # 标记为 0，守卫不命中；后续真实路由分支不在本用例断言范围（可能因无场景/引擎提前返回）。
        from src.domains.runtime.issues_center import is_issue_dispatch_suppressed
        assert is_issue_dispatch_suppressed(REPO, "#200") is False


class TestWebhookIngressGuard:
    @_fresh
    def test_ingress_skips_marker_issue_opened(self):
        from src.domains.runtime.routes.webhook import _skip_no_dispatch_issue_opened
        assert _create({"trigger_pipeline": False})["created"] is True
        raw = json.dumps(_issue_opened_payload()).encode()
        assert _skip_no_dispatch_issue_opened(REPO, "gitcode", "Issue Hook", raw) is True
        assert "trigger_pipeline_false" in _skipped_reasons()

    @_fresh
    def test_ingress_allows_issue_opened_without_marker(self):
        from src.domains.runtime.routes.webhook import _skip_no_dispatch_issue_opened
        assert _create({"trigger_pipeline": True})["created"] is True
        raw = json.dumps(_issue_opened_payload()).encode()
        assert _skip_no_dispatch_issue_opened(REPO, "gitcode", "Issue Hook", raw) is False


class TestExplicitTriggerClearsMarker:
    @_fresh
    def test_trigger_created_issue_enters_pipeline_and_clears_marker(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True
        assert _marker() == 1

        def _fake_run_pipeline(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                    "VALUES (?,?,?,?,?,?,datetime('now'))",
                    (REPO, "#200", "issue_opened", "vod", "completed", "Issue6715 Test Task"))
                db.commit()
            return {"seq": 101}

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_fake_run_pipeline):
            result = asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))

        assert result["ok"] is True
        assert result["stage"] == "vod"
        assert _marker() == 0
        assert _stage() == "vod"
        assert _events_count() == 1

        # 触发成功后再来的回声不再被标记拦截（标记已清）。
        from src.domains.runtime.issues_center import is_issue_dispatch_suppressed
        assert is_issue_dispatch_suppressed(REPO, "#200") is False

    @_fresh
    def test_trigger_failure_restores_marker(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True
        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=RuntimeError("boom")):
            try:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
            except HTTPException:
                pass
        assert _marker() == 1
        assert _stage() == "created"

class TestTimeoutDegradeNoDispatch:
    @_fresh
    def test_degrade_false_persists_intent_and_holds_created(self):
        from src.domains.runtime import issues_center as rt_ics

        with patch.object(rt_ics, "_schedule_external_sync_tick", lambda *a, **k: None):
            resp = rt_ics._begin_external_sync_degrade(
                repo_key=REPO, provider="gitcode", owner="owner",
                repo="issue6715-test", title="Issue6715 Test Task",
                body_text="Test description", assignee="", creator="tester",
                scene_id="", scene_name="", idempotency_key="k", trace_id="t",
                trigger_pipeline=False)

        assert resp["external_sync"]["status"] == "pending"

        cols = ("id", "repo_key", "owner", "repo", "provider", "preassigned_number",
                "issue_number", "title", "body", "assignee", "creator", "scene_id",
                "scene_name", "trigger_pipeline", "status", "attempts",
                "next_retry_at", "last_error", "created_at", "updated_at")
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT " + ", ".join(cols) +
                " FROM grape_t_issue_external_sync WHERE repo_key=?", (REPO,)).fetchone()
        rowdict = dict(zip(cols, row))
        assert rowdict["trigger_pipeline"] == 0

        with patch("src.domains.runtime.vcs.api_client.remember_open_issue_title",
                   lambda *a, **k: None), \
             patch("src.api.session_store.set_issue_scene", lambda *a, **k: None), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_pipeline_stub), \
             patch.object(rt_ics, "_internal_issue_trigger_contract",
                          lambda *a, **k: ({}, {})):
            rt_ics._finish_external_sync_row(rowdict, 200)

        assert _marker() == 1
        assert _stage() == "created"
        assert len(PIPELINE_CALLS) == 0
