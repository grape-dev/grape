"""Issue #8228: POST /api/issues with scene_id pre-created the issue row via
set_issue_scene(ensure_row=True) BEFORE ensure_issue_task, so ensure_issue_task
returned _task_created=False and `created` flipped to False -> pipeline was never
triggered (no issue_opened event, no agent_tasks row).

Regression:
1. scene_id path creates the task row via ensure_issue_task first (no pre-created
   row when it runs), reports created=True and triggers the pipeline once.
2. scene_id is persisted on the issue row.
3. duplicate pre-existing issue row still yields created=False and no pipeline
   (#6645 semantics preserved).
"""

import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import asyncio
import functools
from unittest.mock import patch

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/issue8228-test"
USER = {"id": 1, "username": "tester", "auth_type": "api_key"}
ISSUE = 8228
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


def _issue_rows():
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, scene_id, stage FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO, str(ISSUE)),
        )
        return c.fetchall()


def _seed_issue():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, "
            "status, stage, is_subtask_mode, parent_issue_number, parent_issue_id, org_id, "
            "created_by, no_dispatch) VALUES (?,?,?,?,?,?,'active','coding',0,0,'','','tester',0)",
            (USER["id"], "owner", REPO, str(ISSUE), "existing", "existing desc"),
        )
        db.commit()
        return c.lastrowid


def _create(scene_id="scene-8228"):
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue

    body = TaskCreateBody(repo_key=REPO, title="Issue8228 Test Task",
                          description="Test description", scene_id=scene_id)
    with patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               return_value={"number": ISSUE}), \
         patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.domains.runtime.issues_center._get_issue_title", return_value=""), \
         patch("src.domains.mgmt.pipeline_config.get_scenes",
               return_value=[{"id": scene_id, "name": "Scene"}]), \
         patch("src.domains.runtime.scene_owner_uid.resolve_scene_owner_uid", return_value=1), \
         patch("src.domains.mgmt.public._query_scene_by_id", return_value=None), \
         patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
               side_effect=_pipeline_stub):
        return asyncio.run(create_task_via_issue(body, USER))


class TestScenePreCreateFixesPipeline:

    @_fresh
    def test_scene_id_create_triggers_pipeline_and_persists_scene(self):
        result = _create("scene-8228")
        assert result["created"] is True, (
            "带 scene_id 的新建 issue 应报告 created=True（Issue #8228）"
        )
        assert result["trigger_pipeline"] is True
        assert len(PIPELINE_CALLS) == 1, "应触发一次 pipeline（未被 created=False 短路）"
        _raw, _headers = PIPELINE_CALLS[0]
        assert b'"object_kind": "issue"' in _raw
        assert "issue_opened" in (_headers or {}).values()
        rows = _issue_rows()
        assert len(rows) == 1
        assert rows[0][1] == "scene-8228", f"scene_id 应写入 issue 行: {rows}"

    @_fresh
    def test_issue_row_not_precreated_before_ensure_issue_task(self):
        import src.domains.runtime.issues_center as ics

        real_ensure = ics.ensure_issue_task
        seen_rows_before = []

        def _spy(*args, **kwargs):
            seen_rows_before.append(len(_issue_rows()))
            return real_ensure(*args, **kwargs)

        with patch.object(ics, "ensure_issue_task", side_effect=_spy):
            result = _create("scene-8228")
        assert seen_rows_before == [0], (
            f"ensure_issue_task 调用时 issue 行应尚未存在（否则 _task_created 恒 False）: {seen_rows_before}"
        )
        assert result["created"] is True
        assert len(PIPELINE_CALLS) == 1

    @_fresh
    def test_preexisting_row_still_skips_pipeline(self):
        existing = _seed_issue()
        result = _create("scene-8228")
        assert result["created"] is False, "预存 issue 行复用语义不应被破坏（#6645）"
        assert result["task_id"] == existing
        assert PIPELINE_CALLS == []
        rows = _issue_rows()
        assert len(rows) == 1
        assert rows[0][0] == existing