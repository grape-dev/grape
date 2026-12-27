import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import asyncio
import functools
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import require_no_session_token
from src.domains.runtime.routes.issues import require_org_member
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/issue3621-test"
USER = {"id": 1, "username": "tester", "auth_type": "api_key"}

PIPELINE_CALLS = []


def _pipeline_stub(raw, headers, account=None, repo_key_override=None):
    PIPELINE_CALLS.append((raw, headers))
    return {"seq": 100}


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key=?", (REPO,))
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


def _stage_row(issue_id: str):
    from src.api.session_store import get_issue_stage
    return get_issue_stage(REPO, issue_id) or {}


def _stage_of(issue_id: str) -> str:
    return str(_stage_row(issue_id).get("stage") or "")


def _event_count(issue_id: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=?", (REPO, issue_id))
        return int(c.fetchone()[0] or 0)


def _create(body_overrides: dict) -> dict:
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    body = TaskCreateBody(repo_key=REPO, title="Issue3621 Test Task",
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


@contextmanager
def _http_client():
    app.dependency_overrides[require_org_member] = lambda: dict(USER)
    app.dependency_overrides[require_no_session_token] = lambda: dict(USER)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


class TestDefaultCreateUnchanged:
    @_fresh
    def test_default_creates_event_and_vod_stage(self):
        result = _create({})
        assert result["created"] is True
        assert result["trigger_pipeline"] is True
        assert _stage_of("#200") == "vod"
        assert len(PIPELINE_CALLS) == 1
        _raw, _headers = PIPELINE_CALLS[0]
        assert b'"object_kind": "issue"' in _raw
        assert _headers.get("X-Gitcode-Event") == "issue_opened"

    @_fresh
    def test_explicit_true_same_as_default(self):
        result = _create({"trigger_pipeline": True})
        assert result["created"] is True
        assert result["trigger_pipeline"] is True
        assert _stage_of("#200") == "vod"
        assert len(PIPELINE_CALLS) == 1


class TestCreateWithoutTrigger:
    @_fresh
    def test_false_skips_pipeline_and_marks_created(self):
        result = _create({"trigger_pipeline": False})
        assert result["created"] is True
        assert result["trigger_pipeline"] is False
        assert "未触发流水线" in result["message"]
        assert len(PIPELINE_CALLS) == 0
        assert _event_count("#200") == 0
        _stage = _stage_row("#200")
        assert _stage.get("stage") == "created"
        assert _stage.get("owner_agent") == "pending_trigger"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, created_by FROM issue WHERE repo_key=? AND issue_number=?",
                      (REPO, "200"))
            row = c.fetchone()
        assert row is not None, "挂单后 issue 卡片应可列表可见"
        assert row[0] == "active"
        assert row[1] == "tester"


class TestLaterTriggerOfCreatedIssue:
    @_fresh
    def test_trigger_created_issue_enters_pipeline_once(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True
        assert _stage_of("#200") == "created"
        calls = []

        def _fake_run_pipeline(raw, headers, account=None, repo_key_override=None):
            calls.append((raw, headers))
            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                          "VALUES (?,?,?,?,?,?,datetime('now'))",
                          (REPO, "#200", "issue_opened", "vod", "completed", "Issue3621 Test Task"))
                db.commit()
            return {"seq": 101}

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_fake_run_pipeline):
            result = asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
            assert result["ok"] is True
            assert result["stage"] == "vod"
            assert result["seq"] == 101
            assert len(calls) == 1
            _raw, _headers = calls[0]
            assert b'"object_kind": "issue"' in _raw
            assert _headers.get("X-Gitcode-Event") == "issue_opened"
        assert _stage_of("#200") == "vod"
        assert _event_count("#200") == 1

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
        assert exc_info.value.status_code == 409
        assert _event_count("#200") == 1

    @_fresh
    def test_trigger_non_created_stage_rejected(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline
        from src.api.session_store import set_issue_stage

        set_issue_stage(REPO, "#300", "vod", "vod")
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(trigger_pending_issue_pipeline(REPO, 300, actor="tester"))
        assert exc_info.value.status_code == 409

    @_fresh
    def test_trigger_failure_rolls_back_to_created(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True
        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=RuntimeError("boom")):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
        assert exc_info.value.status_code == 502
        assert _stage_of("#200") == "created"
        assert _event_count("#200") == 0

    @_fresh
    def test_trigger_failure_after_event_landed_is_success(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True

        def _raise_after_event(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                          "VALUES (?,?,?,?,?,?,datetime('now'))",
                          (REPO, "#200", "issue_opened", "vod", "completed", "Issue3621 Test Task"))
                db.commit()
            raise RuntimeError("after event")

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_raise_after_event):
            result = asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
        assert result["ok"] is True
        assert result["stage"] == "vod"
        assert _stage_of("#200") == "vod"
        assert _event_count("#200") == 1

    @_fresh
    def test_trigger_without_event_rolls_back_and_retryable(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True

        def _no_event(raw, headers, account=None, repo_key_override=None):
            return {"seq": 0}

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_no_event):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
        assert exc_info.value.status_code == 502
        assert _stage_of("#200") == "created"

        def _with_event(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                          "VALUES (?,?,?,?,?,?,datetime('now'))",
                          (REPO, "#200", "issue_opened", "vod", "completed", "Issue3621 Test Task"))
                db.commit()
            return {"seq": 102}

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_with_event):
            result = asyncio.run(trigger_pending_issue_pipeline(REPO, 200, actor="tester"))
        assert result["stage"] == "vod"
        assert result["seq"] == 102
        assert _event_count("#200") == 1


class TestTriggerAuditTrail:

    @staticmethod
    def _pipeline_landing_event(seq):
        def _fake(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                          "VALUES (?,?,?,?,?,?,datetime('now'))",
                          (REPO, "#200", "issue_opened", "vod", "completed", "Issue3621 Test Task"))
                db.commit()
            return {"seq": seq}
        return _fake

    @_fresh
    def test_trigger_success_writes_audit_with_required_detail(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True
        audits = []

        with patch("src.domains.mgmt.public.log_audit",
                   side_effect=lambda *a, **k: audits.append((a, k))), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=self._pipeline_landing_event(103)):
            result = asyncio.run(trigger_pending_issue_pipeline(
                REPO, 200, actor="tester", operator_id=42, route_issue_id=77))
        assert result["ok"] is True
        assert result["stage"] == "vod"
        assert len(audits) == 1, "成功触发应写一条审计"
        args, kwargs = audits[0]
        assert args[0] == "issue_pipeline_triggered_from_created"
        assert kwargs.get("operator_id") == 42
        detail = kwargs.get("detail") or {}
        assert detail.get("repo_key") == REPO
        assert detail.get("issue_id") == 77
        assert detail.get("issue_number") == 200
        assert detail.get("from_stage") == "created"
        assert detail.get("to_stage") == "vod"
        assert detail.get("actor") == "tester"
        assert detail.get("seq") == 103

    @_fresh
    def test_audit_failure_warns_but_never_blocks_trigger(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        assert _create({"trigger_pipeline": False})["created"] is True
        with patch("src.domains.mgmt.public.log_audit",
                   side_effect=RuntimeError("audit sink down")), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=self._pipeline_landing_event(104)):
            result = asyncio.run(trigger_pending_issue_pipeline(
                REPO, 200, actor="tester", operator_id=42, route_issue_id=77))
        assert result["ok"] is True
        assert result["stage"] == "vod"
        assert _stage_of("#200") == "vod"
        assert _event_count("#200") == 1


class TestHttpEntryLayer:
    @_fresh
    def test_trigger_route_wires_pending_trigger(self):
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                      "task_description, status, org_id, created_by, stage, owner_agent) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (USER["id"], "tester", REPO, 200, "Issue3621 Test Task", "desc",
                       "active", "", "tester", "created", "pending_trigger"))
            db.commit()
            issue_id = c.lastrowid
        with _http_client() as client, \
                patch("src.domains.runtime.issues_center.trigger_pending_issue_pipeline",
                      new=AsyncMock(return_value={"ok": True, "issue_number": 200,
                                                  "stage": "vod", "seq": 7})) as m:
            resp = client.post(f"/api/issues/{issue_id}/pipeline/trigger")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"ok": True, "issue_number": 200, "stage": "vod",
                               "seq": 7, "issue_id": issue_id}
        m.assert_awaited_once()
        assert m.await_args.args[0] == REPO
        assert int(m.await_args.args[1]) == 200
        assert m.await_args.kwargs["actor"] == "tester"

    @_fresh
    def test_trigger_route_missing_issue_404(self):
        with _http_client() as client:
            resp = client.post("/api/issues/999999/pipeline/trigger")
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == 404

    @_fresh
    def test_create_route_parses_string_false(self):
        with _http_client() as client, \
                patch("src.domains.runtime.issues_center.create_task_via_issue",
                      new=AsyncMock(return_value={"ok": True})) as m:
            resp = client.post("/api/issues/owner/issue3621-test",
                               json={"repo_key": REPO, "title": "T", "description": "D",
                                     "trigger_pipeline": "false"})
        assert resp.status_code == 200, resp.text
        body = m.await_args.args[0]
        assert body.trigger_pipeline is False

    @_fresh
    def test_create_route_parses_string_true(self):
        with _http_client() as client, \
                patch("src.domains.runtime.issues_center.create_task_via_issue",
                      new=AsyncMock(return_value={"ok": True})) as m:
            resp = client.post("/api/issues/owner/issue3621-test",
                               json={"repo_key": REPO, "title": "T", "description": "D",
                                     "trigger_pipeline": "true"})
        assert resp.status_code == 200, resp.text
        body = m.await_args.args[0]
        assert body.trigger_pipeline is True

    @_fresh
    def test_create_route_rejects_invalid_bool(self):
        with _http_client() as client:
            resp = client.post("/api/issues/owner/issue3621-test",
                               json={"repo_key": REPO, "title": "T", "description": "D",
                                     "trigger_pipeline": "maybe"})
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == 400

class TestReviewFixStatusGuardInClaim:

    def _insert_created_issue(self, status: str) -> int:
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                      "task_description, status, org_id, created_by, stage, owner_agent) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (USER["id"], "tester", REPO, 400, "Guard Test", "desc",
                       status, "", "tester", "created", "pending_trigger"))
            db.commit()
            return c.lastrowid

    def _issue_status(self, issue_number) -> str:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                      (REPO, str(issue_number)))
            return str(c.fetchone()[0] or "")

    @_fresh
    def test_cancelled_created_issue_rejected_400(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        self._insert_created_issue("cancelled")
        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline") as m:
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 400, actor="tester"))
        assert exc_info.value.status_code == 400
        m.assert_not_called()
        assert self._issue_status(400) == "cancelled"

    @_fresh
    def test_completed_created_issue_rejected_400(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        self._insert_created_issue("completed")
        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline") as m:
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 400, actor="tester"))
        assert exc_info.value.status_code == 400
        m.assert_not_called()

    @_fresh
    def test_cancel_race_window_blocked_by_cas(self):
        import src.domains.runtime.issues_center as ic
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        self._insert_created_issue("active")

        class _RaceCursor:

            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                cur = self._inner.execute(sql, params)
                if str(sql).startswith("SELECT stage, title"):
                    with db_lock:
                        _c2 = db.cursor()
                        _c2.execute(
                            "UPDATE issue SET status='cancelled' WHERE repo_key=? AND issue_number=?",
                            (REPO, "400"))
                        db.commit()
                return cur

            def __getattr__(self, item):
                return getattr(self._inner, item)

        class _RaceDb:
            def cursor(self):
                return _RaceCursor(db.cursor())

            def __getattr__(self, item):
                return getattr(db, item)

            def commit(self):
                db.commit()

        with patch.object(ic, "_rt_db", _RaceDb()), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline") as m:
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 400, actor="tester"))
        assert exc_info.value.status_code == 400
        m.assert_not_called()
        assert self._issue_status(400) == "cancelled"

    @_fresh
    def test_http_route_cancelled_issue_400_from_core(self):
        issue_id = self._insert_created_issue("cancelled")
        with _http_client() as client:
            resp = client.post(f"/api/issues/{issue_id}/pipeline/trigger")
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == 400


class TestReviewFixRollbackRestoresStatus:

    def _create_pending(self, number=500):
        assert _create({"trigger_pipeline": False})["created"] is True
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE issue SET issue_number=? WHERE repo_key=? AND issue_number=?",
                      (str(number), REPO, "200"))
            db.commit()

    def _issue_row(self, number=500):
        with db_lock:
            c = db.cursor()
            c.execute("SELECT stage, status FROM issue WHERE repo_key=? AND issue_number=?",
                      (REPO, str(number)))
            return c.fetchone()

    @_fresh
    def test_no_event_rollback_restores_active_status(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        self._create_pending()

        def _sync_status_no_event(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE issue SET status='processing' WHERE repo_key=? AND issue_number=?",
                          (REPO, "500"))
                db.commit()
            return {"seq": 0}

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_sync_status_no_event):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 500, actor="tester"))
        assert exc_info.value.status_code == 502
        assert self._issue_row() == ("created", "active")

    @_fresh
    def test_rollback_preserves_cancelled_status(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        self._create_pending()

        def _cancel_during_pipeline(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE issue SET status='cancelled' WHERE repo_key=? AND issue_number=?",
                          (REPO, "500"))
                db.commit()
            raise RuntimeError("pipeline failed after cancel")

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_cancel_during_pipeline):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(trigger_pending_issue_pipeline(REPO, 500, actor="tester"))
        assert exc_info.value.status_code == 502
        stage, status = self._issue_row()
        assert stage == "created"
        assert status == "cancelled"


class TestReviewFixTriggerEventCount:

    def _insert_bypass_event(self, issue_id="#600", event_type="repo_watched"):
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                      "VALUES (?,?,?,?,?,?,datetime('now'))",
                      (REPO, issue_id, event_type, "", "completed", "bypass"))
            db.commit()

    @_fresh
    def test_bypass_event_does_not_block_trigger(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                      "task_description, status, org_id, created_by, stage, owner_agent) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (USER["id"], "tester", REPO, 600, "Bypass Test", "desc",
                       "active", "", "tester", "created", "pending_trigger"))
            db.commit()
        self._insert_bypass_event()

        def _with_event(raw, headers, account=None, repo_key_override=None):
            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, title, created_at) "
                          "VALUES (?,?,?,?,?,?,datetime('now'))",
                          (REPO, "#600", "issue_opened", "vod", "completed", "Bypass Test"))
                db.commit()
            return {"seq": 103}

        with patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                   side_effect=_with_event):
            result = asyncio.run(trigger_pending_issue_pipeline(REPO, 600, actor="tester"))
        assert result["ok"] is True
        assert result["stage"] == "vod"

    @_fresh
    def test_pipeline_event_still_blocks_retrigger(self):
        from src.domains.runtime.issues_center import trigger_pending_issue_pipeline

        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                      "task_description, status, org_id, created_by, stage, owner_agent) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (USER["id"], "tester", REPO, 600, "Block Test", "desc",
                       "active", "", "tester", "created", "pending_trigger"))
            db.commit()
        self._insert_bypass_event(event_type="issue_opened")
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(trigger_pending_issue_pipeline(REPO, 600, actor="tester"))
        assert exc_info.value.status_code == 409
