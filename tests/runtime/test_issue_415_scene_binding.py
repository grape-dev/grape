
import os

import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from unittest.mock import patch, MagicMock

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:o/r"

@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()

@pytest.fixture(autouse=True)
def _clean(data=None):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM issue WHERE repo_key LIKE 'gitcode:o/r%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:o/r%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:o/r%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:o/r%'")
        except Exception:
            pass
        db.commit()
    yield

def _add_issue(repo_key, number, title="t", scene_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (1, 'tester', ?, ?, ?, 'active', ?)",
            (repo_key, number, title, scene_id))
        db.commit()

def _set_repo_scene(repo_key, scene_id):
    from src.domains.mgmt.user.db import add_managed_repo, set_repo_scene
    add_managed_repo(repo_key, "o", "r")
    set_repo_scene(repo_key, scene_id)

class TestGetIssueSceneFallback:
    def test_falls_back_to_repo_default_scene(self):
        from src.api.session_store import get_issue_scene
        _add_issue(REPO, 901, scene_id="")
        with patch("src.domains.mgmt.user.db.get_repo_scene", return_value="cloud-native"):
            scene, uid = get_issue_scene(REPO, "#901")
        assert scene == "cloud-native"
        assert uid == 0

    def test_no_repo_default_keeps_empty(self):
        from src.api.session_store import get_issue_scene
        _add_issue(REPO, 902, scene_id="")
        with patch("src.domains.mgmt.user.db.get_repo_scene", return_value=""):
            scene, uid = get_issue_scene(REPO, "#902")
        assert scene == ""
        assert uid == 0

    def test_issue_scene_still_wins(self):
        from src.api.session_store import get_issue_scene
        _add_issue(REPO, 903, scene_id="issue-scene")
        with patch("src.domains.mgmt.user.db.get_repo_scene", return_value="cloud-native"):
            scene, uid = get_issue_scene(REPO, "#903")
        assert scene == "issue-scene"

class TestCreateTaskSceneFallback:
    def _create(self, scene_id):
        import asyncio
        from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
        _calls = []
        real_set = None
        from src.api import session_store as _ss
        with patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 911}), \
             patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
             patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline", return_value={"seq": 0, "ok": True}):
            def _fake_set_issue_scene(rk, iid, sid, scene_user_id=0):
                _calls.append((rk, iid, sid, scene_user_id))
            with patch.object(_ss, "set_issue_scene", side_effect=_fake_set_issue_scene):
                asyncio.run(create_task_via_issue(
                    TaskCreateBody(repo_key=REPO, title="T415", description="d", scene_id=scene_id),
                    {"id": 1, "username": "tester", "auth_type": "jwt"}))
        return _calls

    def test_empty_scene_writes_repo_default(self):
        _set_repo_scene(REPO, "cloud-native")
        calls = self._create("")
        assert calls, "set_issue_scene 应被调用"
        rk, iid, sid, uid = calls[-1]
        assert rk == REPO
        assert iid == "#911"
        assert sid == "cloud-native"

    def test_vod_auto_writes_repo_default(self):
        _set_repo_scene(REPO, "cloud-native")
        calls = self._create("vod-auto")
        assert calls and calls[-1][2] == "cloud-native"

    def test_explicit_scene_wins(self):
        _set_repo_scene(REPO, "cloud-native")
        calls = self._create("explicit-scene")
        assert calls and calls[-1][2] == "explicit-scene"

    def test_empty_scene_no_repo_default_no_write(self):
        calls = self._create("")
        assert calls == []

class TestQueryTasksRepoDefaultDisplay:
    def test_query_tasks_uses_repo_default_scene(self):
        _set_repo_scene(REPO, "cloud-native")
        _add_issue(REPO, 920, title="NoScene", scene_id="")
        from src.domains.runtime.issues_center import _query_tasks
        tasks = _query_tasks("repo_key=?", [REPO], "id DESC")
        it = next((t for t in tasks if t["issue_number"] == 920), None)
        assert it is not None, "query 应含 #920"
        assert it["scene_id"] == "cloud-native", f"scene_id 应回退仓库默认场景, got {it['scene_id']!r}"
        assert it["scene_source"] == "repo_default"

    def test_query_tasks_issue_scene_wins(self):
        _set_repo_scene(REPO, "cloud-native")
        _add_issue(REPO, 921, title="HasScene", scene_id="issue-scene")
        from src.domains.runtime.issues_center import _query_tasks
        tasks = _query_tasks("repo_key=?", [REPO], "id DESC")
        it = next((t for t in tasks if t["issue_number"] == 921), None)
        assert it is not None
        assert it["scene_id"] == "issue-scene"
        assert it["scene_source"] == "vod"

class TestBackfillScript:
    def test_dry_run_lists_candidates(self):
        _set_repo_scene(REPO, "cloud-native")
        _add_issue(REPO, 930, title="Legacy", scene_id="")
        from scripts.backfill_issue_scene import candidates
        rows = candidates()
        hit = next((r for r in rows if r["issue_number"] == 930), None)
        assert hit is not None, "dry-run 应列出 #930"
        assert hit["target_scene"] == "cloud-native"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT scene_id FROM issue WHERE repo_key=? AND issue_number=?", (REPO, 930))
            row = c.fetchone()
        assert (row[0] or "") == "", "dry-run 不应写库"

    def test_apply_binds_repo_default(self):
        _set_repo_scene(REPO, "cloud-native")
        _add_issue(REPO, 931, title="Legacy2", scene_id="")
        from scripts.backfill_issue_scene import apply
        n = apply()
        assert n >= 1
        from src.api.session_store import get_issue_scene
        scene, _ = get_issue_scene(REPO, "#931")
        assert scene == "cloud-native"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
