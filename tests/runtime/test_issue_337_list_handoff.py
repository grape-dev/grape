import os
import sys
import json
import time
import asyncio

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
_DB_PATH = os.path.join(ROOT, "data", "test_issue_337_list_handoff.db")

import pytest
from fastapi import HTTPException


_DB_READY = {"done": False}


def _ensure_db():
    if os.environ.get("DEVOPS_DB_PATH") == _DB_PATH and _DB_READY["done"]:
        return
    os.environ["DEVOPS_DB_PATH"] = _DB_PATH
    os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
    for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
        os.environ.pop(_k, None)
    import importlib
    import src.kernel.session_manager as _sm
    import src.kernel.config as _cfg
    importlib.reload(_sm)
    _cfg.DB_PATH = _DB_PATH
    import src.api.db_setup as _dbs
    importlib.reload(_dbs)
    _dbs.init_database()
    _DB_READY["done"] = True


_ensure_db()

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.routes.issues import targets_issue, handoff_issue, IssueHandoffBody
from src.domains.runtime.issues_center import get_handoff_targets


@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    import importlib
    _shared = os.path.join(ROOT, "data", "test_sessions.db")
    _private_conn = db
    yield
    os.environ["DEVOPS_DB_PATH"] = _shared
    import src.kernel.config as _cfg
    _cfg.DB_PATH = _shared
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    importlib.reload(_sm)
    importlib.reload(_dbs)
    _shared_conn = _sm.db
    for _m in list(sys.modules.values()):
        try:
            if getattr(_m, "db", None) is _private_conn:
                _m.db = _shared_conn
        except Exception:
            pass

REPO = "gitcode:org/test-337"


@pytest.fixture(autouse=True)
def _clean():
    _ensure_db()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO,))
        db.commit()
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("issue-handoff:200", "")
    set_meta_value("issue-handoff:201", "")
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO,))
        db.commit()
    set_meta_value("issue-handoff:200", "")
    set_meta_value("issue-handoff:201", "")


def _set_issue(number, scene_id="source-scene", assignee=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (id, user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (?, 0, ?, ?, ?, ?, 'processing', ?)",
            (number, assignee, REPO, number, f"issue-{number}", scene_id))
        db.commit()
    return number


def _set_scene(scene_id, nodes, display_name=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, display_name) "
            "VALUES (?,?,?,?,1,?)",
            (scene_id, scene_id, REPO, json.dumps(nodes), display_name or scene_id))
        db.commit()


def _user(auth="jwt"):
    return {"id": 1, "username": "tester", "auth_type": auth}


def _seed_scenes():
    _set_scene("source-scene", [{"id": "vod"}, {"id": "issue"}, {"id": "coding"}])
    _set_scene("target-scene", [{"id": "vod"}, {"id": "coding"}], display_name="目标流水线A")
    _set_scene("no-vod-scene", [{"id": "qa"}, {"id": "sre"}])
    _set_scene("another-scene", [{"id": "vod"}])


def _run(coro):
    return asyncio.run(coro)



def test_targets_includes_current_scene():
    _seed_scenes()
    out = get_handoff_targets(REPO, 200, "source-scene")
    ids = [t["id"] for t in out["targets"]]
    assert "source-scene" in ids, "Issue #450: 当前流水线应在目标列表中"
    assert "target-scene" in ids
    assert "another-scene" in ids


def test_targets_only_vod_scenes():
    _seed_scenes()
    out = get_handoff_targets(REPO, 200, "source-scene")
    ids = [t["id"] for t in out["targets"]]
    assert "no-vod-scene" not in ids, "不含 vod 节点的场景不可作为目标"


def test_targets_fields():
    _seed_scenes()
    out = get_handoff_targets(REPO, 200, "source-scene")
    t = next(x for x in out["targets"] if x["id"] == "target-scene")
    assert t["display_name"] == "目标流水线A"
    assert "work_branch" in t
    assert out["current_scene_id"] == "source-scene"


def test_targets_includes_current_when_only_current():
    _set_scene("source-scene", [{"id": "vod"}])
    out = get_handoff_targets(REPO, 200, "source-scene")
    ids = [t["id"] for t in out["targets"]]
    assert "source-scene" in ids, "当前场景应在目标列表中"
    assert len(ids) == 1


def test_targets_current_scene_defaults_to_default():
    _set_scene("default", [{"id": "vod"}])
    _set_scene("target-scene", [{"id": "vod"}])
    out = get_handoff_targets(REPO, 200, "")
    ids = [t["id"] for t in out["targets"]]
    assert "default" in ids, "Issue #450: default 应在目标列表中"
    assert "target-scene" in ids



def test_get_targets_endpoint_ok():
    from unittest.mock import patch
    _set_issue(200, "source-scene")
    _seed_scenes()
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        res = _run(targets_issue(200, _user()))
    assert res["issue_number"] == 200
    assert res["current_scene_id"] == "source-scene"
    ids = [t["id"] for t in res["targets"]]
    assert "source-scene" in ids, "Issue #450: 当前场景应在目标列表中"
    assert "target-scene" in ids


def test_get_targets_endpoint_403_no_permission():
    from unittest.mock import patch
    _set_issue(200, "source-scene")
    _seed_scenes()
    with patch("src.api.deps.user_db.get_managed_repos", return_value=[]):
        with pytest.raises(HTTPException) as ei:
            _run(targets_issue(200, _user()))
    assert ei.value.status_code == 403


def test_get_targets_endpoint_404_missing_issue():
    with pytest.raises(HTTPException) as ei:
        _run(targets_issue(9999, _user()))
    assert ei.value.status_code == 404



def test_handoff_success_creates_events_and_updates_issue():
    from unittest.mock import patch
    _set_issue(200, "source-scene", assignee="old_user")
    _seed_scenes()
    body = IssueHandoffBody(target_scene_id="target-scene")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        res = _run(handoff_issue(200, body, _user()))
    assert res.get("status") == "ok", res
    assert res.get("seq", 0) > 0
    assert res.get("cross_pipeline") is True
    with db_lock:
        c = db.cursor()
        c.execute("SELECT event_type FROM events WHERE repo_key=? AND issue_id='#200'", (REPO,))
        types = [r[0] for r in c.fetchall()]
    assert "cross_scene_handoff" in types
    assert "a2a_event" in types
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scene_id, stage FROM issue WHERE repo_key=? AND issue_number=200", (REPO,))
        row = c.fetchone()
    assert row[0] == "target-scene"
    assert row[1] == "vod"


def test_handoff_to_current_scene_success():
    from unittest.mock import patch
    _set_issue(200, "source-scene", assignee="old_user")
    _seed_scenes()
    body = IssueHandoffBody(target_scene_id="source-scene")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        res = _run(handoff_issue(200, body, _user()))
    assert res.get("status") == "ok", res
    assert res.get("seq", 0) > 0
    assert res.get("cross_pipeline") is True
    with db_lock:
        c = db.cursor()
        c.execute("SELECT event_type FROM events WHERE repo_key=? AND issue_id='#200'", (REPO,))
        types = [r[0] for r in c.fetchall()]
    assert "cross_scene_handoff" in types
    assert "a2a_event" in types
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scene_id, stage FROM issue WHERE repo_key=? AND issue_number=200", (REPO,))
        row = c.fetchone()
    assert row[0] == "source-scene"
    assert row[1] == "vod"


def test_handoff_rejects_scene_not_in_targets():
    from unittest.mock import patch
    _set_issue(200, "source-scene")
    _seed_scenes()
    body = IssueHandoffBody(target_scene_id="no-vod-scene")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        with pytest.raises(HTTPException) as ei:
            _run(handoff_issue(200, body, _user()))
    assert ei.value.status_code == 404


def test_handoff_rejects_unknown_scene():
    from unittest.mock import patch
    _set_issue(200, "source-scene")
    _seed_scenes()
    body = IssueHandoffBody(target_scene_id="ghost-scene")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        with pytest.raises(HTTPException) as ei:
            _run(handoff_issue(200, body, _user()))
    assert ei.value.status_code == 404


def test_handoff_30s_idempotent_guard():
    from unittest.mock import patch
    from src.domains.mgmt.user.db import set_meta_value
    _set_issue(200, "source-scene")
    _seed_scenes()
    set_meta_value("issue-handoff:200", str(time.time() - 5))
    body = IssueHandoffBody(target_scene_id="target-scene")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        with pytest.raises(HTTPException) as ei:
            _run(handoff_issue(200, body, _user()))
    assert ei.value.status_code == 409


def test_handoff_404_missing_issue():
    body = IssueHandoffBody(target_scene_id="target-scene")
    with pytest.raises(HTTPException) as ei:
        _run(handoff_issue(9999, body, _user()))
    assert ei.value.status_code == 404


def test_handoff_403_no_permission():
    from unittest.mock import patch
    _set_issue(200, "source-scene")
    _seed_scenes()
    body = IssueHandoffBody(target_scene_id="target-scene")
    with patch("src.api.deps.user_db.get_managed_repos", return_value=[]):
        with pytest.raises(HTTPException) as ei:
            _run(handoff_issue(200, body, _user()))
    assert ei.value.status_code == 403


def test_handoff_requires_target_scene_id():
    from unittest.mock import patch
    _set_issue(200, "source-scene")
    _seed_scenes()
    body = IssueHandoffBody(target_scene_id="")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        with pytest.raises(HTTPException) as ei:
            _run(handoff_issue(200, body, _user()))
    assert ei.value.status_code == 400


def test_handoff_skipped_duplicate_transparent():
    from unittest.mock import patch
    from src.domains.runtime.event_store import append_event
    _set_issue(200, "source-scene")
    _seed_scenes()
    append_event(
        repo_key=REPO, event_type="a2a_event", title="existing",
        issue_id="#200", agent_type="vod", source="a2a",
        status="running", scene_id="target-scene",
    )
    body = IssueHandoffBody(target_scene_id="target-scene")
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        res = _run(handoff_issue(200, body, _user()))
    assert res.get("skipped") == "duplicate_handoff", res
