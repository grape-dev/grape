import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import asyncio
import functools
import sqlite3
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pymysql.err import IntegrityError as MySQLIntegrityError

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/issue6645-test"
USER = {"id": 1, "username": "tester", "auth_type": "api_key"}
ISSUE = 7457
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


def _seed_issue(issue_number=ISSUE, title="existing", stage="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, "
            "conversation_id, status, stage, is_subtask_mode, parent_issue_number, parent_issue_id, "
            "org_id, created_by, no_dispatch) VALUES (?,?,?,?,?,?,?,'active',?,?,?,?,?,?,?)",
            (USER["id"], "owner", REPO, issue_number, title, "existing desc", "conv-6645",
             stage, 0, 0, "", "", "tester", 0))
        db.commit()
        return c.lastrowid


def _issue_rows(issue_number=ISSUE):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, stage, title FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, issue_number))
        return c.fetchall()


class _DupCursor:
    def __init__(self, cur, real_db, state):
        self._cur = cur
        self._real_db = real_db
        self._state = state
        self._hidden = False

    def execute(self, sql, params=None):
        norm = " ".join(str(sql or "").split()).upper()
        lookup = norm.startswith(
            "SELECT ID, CONVERSATION_ID, STATUS FROM ISSUE WHERE REPO_KEY=? AND ISSUE_NUMBER=?")
        if lookup:
            self._state["lookups"] += 1
            if self._state["hide"] and self._state["lookups"] == 1:
                self._state["hide"] = False
                self._hidden = True
                return None
            if self._state["drop_after_first"] and self._state["lookups"] >= 2:
                self._cur.execute(
                    "DELETE FROM issue WHERE repo_key=? AND issue_number=?", params)
                self._real_db.commit()
        return self._cur.execute(sql, params) if params is not None else self._cur.execute(sql)

    def fetchone(self):
        if self._hidden:
            self._hidden = False
            return None
        return self._cur.fetchone()

    def __getattr__(self, item):
        return getattr(self._cur, item)


class _DupDB:
    def __init__(self, real, state):
        self._real = real
        self._state = state

    def cursor(self, *a, **kw):
        return _DupCursor(self._real.cursor(*a, **kw), self._real, self._state)

    def __getattr__(self, item):
        return getattr(self._real, item)


def _state(drop_after_first=False):
    return {"hide": True, "drop_after_first": drop_after_first, "lookups": 0}


def _create_with_duplicate(state):
    import src.domains.runtime.issues_center as ics
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    body = TaskCreateBody(repo_key=REPO, title="Issue6645 Test Task",
                          description="Test description")
    real = ics._rt_db
    with patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               return_value={"number": ISSUE}), \
         patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.domains.runtime.issues_center._get_issue_title", return_value=""), \
         patch("src.domains.mgmt.pipeline_config.get_scenes",
               return_value=[{"id": "scene-6645", "name": "Scene"}]), \
         patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
               side_effect=_pipeline_stub), \
         patch("src.domains.runtime.engine.service.warm_knowledge_cache", lambda *a, **k: None), \
         patch.object(ics, "_rt_db", _DupDB(real, state)):
        return asyncio.run(create_task_via_issue(body, USER))


class TestCreateIssueDuplicateKey:
    @_fresh
    def test_ensure_issue_task_reuses_committed_row(self):
        import src.domains.runtime.issues_center as ics
        existing = _seed_issue()
        state = _state()
        real = ics._rt_db
        with patch.object(ics, "_rt_db", _DupDB(real, state)), \
             patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1):
            task_id = ics.ensure_issue_task(
                REPO, ISSUE, title="concurrent", description="desc", assignee="owner",
                owner_user_id="1", creator="tester")
        assert task_id == existing
        assert state["lookups"] == 2
        assert len(_issue_rows()) == 1

    @_fresh
    def test_create_reuses_row_on_duplicate_key_without_pipeline(self):
        existing = _seed_issue()
        result = _create_with_duplicate(_state())
        assert result["ok"] is True
        assert result["created"] is False
        assert result["task_id"] == existing
        assert result["issue_id"] == existing
        assert str(result["issue_number"]) == str(ISSUE)
        assert result["trigger_pipeline"] is True
        assert PIPELINE_CALLS == []
        rows = _issue_rows()
        assert len(rows) == 1
        assert rows[0][0] == existing
        assert rows[0][1] == "coding"

    @_fresh
    def test_create_duplicate_without_readable_row_returns_409(self):
        _seed_issue()
        with pytest.raises(HTTPException) as exc:
            _create_with_duplicate(_state(drop_after_first=True))
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert detail["error_code"] == "issue_already_exists"
        assert str(detail["issue_number"]) == str(ISSUE)
        assert PIPELINE_CALLS == []


def test_duplicate_key_recognizes_mysql_and_sqlite_errors():
    from src.kernel.db_errors import duplicate_key
    assert duplicate_key(MySQLIntegrityError(
        1062, "Duplicate entry 'gitcode:grape-dev/grape-7457' "
              "for key 'issue.idx_tasks_repo_issue'"))
    assert duplicate_key(sqlite3.IntegrityError(
        "UNIQUE constraint failed: issue.repo_key, issue.issue_number"))
    assert not duplicate_key(RuntimeError("connection lost"))
