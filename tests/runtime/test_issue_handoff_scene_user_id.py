import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

from src.api.session_store import set_issue_scene
from src.domains.runtime.routes.webhook import _refresh_issue_scene_after_handoff
from src.domains.mgmt.pipeline_config import invalidate_scene_cache

REPO = "gitcode:handoff-uid/repo"
SCENE_OLD = "handoff-uid-old-scene"
SCENE_NEW = "handoff-uid-new-scene"
ISSUE_NO = 9910
OWNER_NAME = "handoff_uid_owner"
OWNER_ID = 991077
TASKS_NODES = [
    {"id": "qa", "tag": "qa", "skill": "qa-cli", "mode": "emit", "next": "done",
     "handoff": "a2a", "skip": [], "enabled": True},
]


def _purge():
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM grape_accounts WHERE id=? OR LOWER(username)=LOWER(?)",
                  (OWNER_ID, OWNER_NAME))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _seed_scene(scene_id, created_by, repo_key=REPO):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, created_by) "
            "VALUES (?,?,?,?,1,?)",
            (scene_id, scene_id, repo_key, json.dumps(TASKS_NODES), created_by))
        db.commit()


def _seed_account(uid, username):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO grape_accounts (id, username, nickname, status) VALUES (?,?,?,1)",
            (uid, username, username))
        db.commit()


def _seed_issue(scene_id, scene_user_id):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id, scene_user_id) "
            "VALUES (?,?,?,?,?,?)",
            (OWNER_ID, OWNER_NAME, REPO, ISSUE_NO, scene_id, str(scene_user_id)))
        db.commit()


def _issue_scene_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scene_id, scene_user_id FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, ISSUE_NO))
        return c.fetchone()


def test_handoff_refresh_backfills_owner_from_scene_created_by():
    _seed_account(OWNER_ID, OWNER_NAME)
    _seed_scene(SCENE_NEW, OWNER_NAME)
    _seed_issue(SCENE_OLD, OWNER_ID)

    effective = _refresh_issue_scene_after_handoff(REPO, str(ISSUE_NO), SCENE_NEW)

    assert effective == SCENE_NEW
    scene_id, scene_uid = _issue_scene_row()
    assert scene_id == SCENE_NEW
    assert int(str(scene_uid).strip() or 0) == OWNER_ID


def test_handoff_refresh_preserves_uid_when_scene_owner_unresolvable():
    _seed_scene(SCENE_NEW, "not-a-registered-account")
    _seed_issue(SCENE_OLD, OWNER_ID)

    effective = _refresh_issue_scene_after_handoff(REPO, str(ISSUE_NO), SCENE_NEW)

    assert effective == SCENE_NEW
    scene_id, scene_uid = _issue_scene_row()
    assert scene_id == SCENE_NEW
    assert int(str(scene_uid).strip() or 0) == OWNER_ID


def test_handoff_refresh_preserves_uid_when_created_by_empty():
    _seed_scene(SCENE_NEW, "")
    _seed_issue(SCENE_OLD, OWNER_ID)

    _refresh_issue_scene_after_handoff(REPO, str(ISSUE_NO), SCENE_NEW)

    _, scene_uid = _issue_scene_row()
    assert int(str(scene_uid).strip() or 0) == OWNER_ID


def test_set_issue_scene_without_uid_keeps_previous_value():
    _seed_issue(SCENE_OLD, OWNER_ID)

    set_issue_scene(REPO, f"#{ISSUE_NO}", SCENE_NEW)

    scene_id, scene_uid = _issue_scene_row()
    assert scene_id == SCENE_NEW
    assert int(str(scene_uid).strip() or 0) == OWNER_ID


def test_set_issue_scene_explicit_zero_still_writes_zero():
    _seed_issue(SCENE_OLD, OWNER_ID)

    set_issue_scene(REPO, f"#{ISSUE_NO}", SCENE_NEW, scene_user_id=0)

    _, scene_uid = _issue_scene_row()
    assert int(str(scene_uid).strip() or 0) == 0
