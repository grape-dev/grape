"""Issue #7088: the unified create path verifies priority/issue_type by readback.

A created issue whose requested fields did not persist must still be recorded
before the 422 is raised (at minimum the issue card row, plus the no-dispatch
flag when the pipeline is suppressed), so a retry can reconcile by number
instead of creating a duplicate.
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import asyncio
import functools
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/issue7088-test"
USER = {"id": 1, "username": "tester", "auth_type": "api_key"}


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


def _fresh(test_func):
    @functools.wraps(test_func)
    def wrapper(self):
        _cleanup()
        try:
            return test_func(self)
        finally:
            _cleanup()
    return wrapper


def _create(readback, body_overrides):
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    body = TaskCreateBody(repo_key=REPO, title="Issue7088 Test Task",
                          description="Test description", **body_overrides)
    with patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               return_value={"number": 500}), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue",
               return_value=readback), \
         patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.domains.runtime.issues_center._get_issue_title", return_value=""):
        return asyncio.run(create_task_via_issue(body, USER))


def _marker(issue_number="500"):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT no_dispatch FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, issue_number))
        row = c.fetchone()
    return int(row[0] or 0) if row else None


class TestUnifiedCreateReadback:
    @_fresh
    def test_unified_readback_mismatch_returns_422_after_persisting(self):
        readback = {"number": 500, "priority": 1, "issue_type": "Feature-功能需求"}
        with pytest.raises(HTTPException) as exc:
            _create(readback, {"priority": 3, "issue_type": "Task-任务",
                               "trigger_pipeline": False})
        assert exc.value.status_code == 422
        assert exc.value.detail["error_code"] == "issue_field_not_applied"
        assert exc.value.detail["issue_number"] == 500
        assert exc.value.detail["created"] is True
        assert _marker() == 1

    @_fresh
    def test_unified_readback_mismatch_default_path_persists_card(self):
        readback = {"number": 500, "priority": 1, "issue_type": "Feature-功能需求"}
        with pytest.raises(HTTPException) as exc:
            _create(readback, {"priority": 3, "issue_type": "Task-任务"})
        assert exc.value.status_code == 422
        assert exc.value.detail["error_code"] == "issue_field_not_applied"
        assert exc.value.detail["issue_number"] == 500
        assert exc.value.detail["created"] is True
        assert _marker() == 0