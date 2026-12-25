"""Issue #5455: task-card scene_name registry backfill regression tests.

Covers the three spec paths:
1. registry hit -> card/detail/create expose the registry name with source=registry
2. opener-supplied name -> wins over the registry, source=operator
3. registry miss -> name stays empty, source=none (never a placeholder/default)
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from unittest.mock import patch  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:o/r5455"
SCENE_ID = "scene-reg-5455"
SCENE_NAME = "注册表场景名"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM issue WHERE repo_key=?", (REPO,)),
            ("DELETE FROM issue_state WHERE repo_key=?", (REPO,)),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache(SCENE_ID, REPO)
    invalidate_scene_cache("scene-missing-5455", REPO)
    yield


def _create_scene():
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(
        scene_id=SCENE_ID, name="internal", description="", repo_key=REPO,
        nodes=[{"id": "vod", "skill": "vod-cli"}], display_name=SCENE_NAME)


def _add_issue(number, scene_id="", carried=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id, carried_context) "
            "VALUES (1, 'tester', ?, ?, 't5455', 'active', ?, ?)",
            (REPO, number, scene_id, json.dumps(carried) if carried else ""))
        db.commit()


def _task(number):
    from src.domains.runtime.issues_center import _query_tasks
    tasks = _query_tasks("repo_key=?", [REPO], "id DESC")
    return next((t for t in tasks if t["issue_number"] == number), None)


class TestResolver:
    def test_registry_hit(self):
        _create_scene()
        from src.domains.runtime.scene_name_resolve import resolve_scene_name
        assert resolve_scene_name(SCENE_ID, REPO) == (SCENE_NAME, "registry")

    def test_operator_wins_over_registry(self):
        _create_scene()
        from src.domains.runtime.scene_name_resolve import resolve_scene_name
        assert resolve_scene_name(SCENE_ID, REPO, operator_name="开单人名字") == (
            "开单人名字", "operator")

    def test_missing_registry_stays_empty(self):
        from src.domains.runtime.scene_name_resolve import resolve_scene_name
        assert resolve_scene_name("scene-missing-5455", REPO) == ("", "none")

    def test_fallback_default_is_not_registry(self):
        from src.domains.runtime.scene_name_resolve import resolve_scene_name
        with patch("src.domains.mgmt.pipeline_config.get_pipeline_config",
                   return_value={"name": "默认场景", "display_name": "默认场景",
                                 "fallback": True, "fallback_source": {"scene_id": "default"}}):
            assert resolve_scene_name("scene-missing-5455", REPO) == ("", "none")


class TestTaskCardList:
    def test_registry_backfill(self):
        _create_scene()
        _add_issue(54550, scene_id=SCENE_ID)
        card = _task(54550)
        assert card["scene_name"] == SCENE_NAME
        assert card["scene_name_source"] == "registry"

    def test_operator_conflict_keeps_operator(self):
        _create_scene()
        _add_issue(54551, scene_id=SCENE_ID,
                   carried={"operator_scene_name": "开单人名字"})
        card = _task(54551)
        assert card["scene_name"] == "开单人名字"
        assert card["scene_name_source"] == "operator"

    def test_missing_registry_empty_with_source(self):
        _add_issue(54552, scene_id="scene-missing-5455")
        card = _task(54552)
        assert card["scene_name"] == ""
        assert card["scene_name_source"] == "none"


def _event(issue_id):
    return {"issue_id": issue_id, "title": "t5455", "event_type": "issue_opened",
            "status": "completed", "created_at": "2026-12-03T00:00:00"}


class TestPipelineDetail:
    def test_detail_uses_same_resolver(self):
        _create_scene()
        from src.domains.runtime.routes.pipeline import _get_issue_pipeline
        out = _get_issue_pipeline(
            REPO, "#54553", [_event("#54553")],
            stage_map={"#54553": {"scene_id": SCENE_ID, "stage": "vod"}})
        assert out["scene_name"] == SCENE_NAME
        assert out["scene_name_source"] == "registry"

    def test_detail_operator_override(self):
        _create_scene()
        _add_issue(54554, scene_id=SCENE_ID,
                   carried={"operator_scene_name": "开单人名字"})
        from src.domains.runtime.routes.pipeline import _get_issue_pipeline
        out = _get_issue_pipeline(
            REPO, "#54554", [_event("#54554")],
            stage_map={"#54554": {"scene_id": SCENE_ID, "stage": "vod"}})
        assert out["scene_name"] == "开单人名字"
        assert out["scene_name_source"] == "operator"


class TestCreateResponse:
    def test_create_returns_registry_name(self):
        _create_scene()
        from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
        with patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 54555}), \
             patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
             patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
             patch("src.domains.runtime.issues_center._patch_issue_body", return_value=None), \
             patch("src.domains.runtime.scene_precheck.precheck_scene", return_value={"ok": True}), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline", return_value={"seq": 0, "ok": True}):
            resp = asyncio.run(create_task_via_issue(
                TaskCreateBody(repo_key=REPO, title="t5455", description="d",
                               scene_id=SCENE_ID),
                {"id": 1, "username": "tester", "auth_type": "jwt"}))
        assert resp["scene_name"] == SCENE_NAME
        assert resp["scene_name_source"] == "registry"

    def test_create_persists_operator_name(self):
        _create_scene()
        from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
        with patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 54556}), \
             patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
             patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
             patch("src.domains.runtime.issues_center._patch_issue_body", return_value=None), \
             patch("src.domains.runtime.scene_precheck.precheck_scene", return_value={"ok": True}), \
             patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline", return_value={"seq": 0, "ok": True}):
            resp = asyncio.run(create_task_via_issue(
                TaskCreateBody(repo_key=REPO, title="t5455", description="d",
                               scene_id=SCENE_ID, scene_name="开单人名字"),
                {"id": 1, "username": "tester", "auth_type": "jwt"}))
        assert resp["scene_name"] == "开单人名字"
        assert resp["scene_name_source"] == "operator"
        card = _task(54556)
        assert card["scene_name"] == "开单人名字"
        assert card["scene_name_source"] == "operator"