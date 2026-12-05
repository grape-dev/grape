# -*- coding: utf-8 -*-
"""Issue #6092 B4：scene-market 场景引擎全离线可见标记。

已应用仓库场景（scope=repo）返回 health.all_offline；官方模板无引擎绑定不探测。
"""

from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database

init_database()

from src.domains.mgmt.routes import scenes as scenes_route
from src.domains.mgmt.user import db as mgmt_db

NODES = [
    {"id": "coding", "tag": "coding", "skill": "coding"},
    {"id": "qa", "tag": "qa", "skill": "qa"},
]


def _scene_row(scope="repo"):
    return {
        "id": "scene-6092h", "name": "s", "display_name": "S", "version": "1.0.0",
        "market_description": "", "icon": "", "obs_icon_key": "",
        "category_id": 0, "is_featured": 0, "like_count": 0,
        "source": "repo", "recommended_template": "",
        "nodes_json": json.dumps(NODES, ensure_ascii=False),
        "onboarding": "repo-onboarding", "created_at": "2026-12-05",
        "scope": scope, "cat_l1_id": 0, "cat_l2_id": 0, "tags": [],
    }


def _patch_common(monkeypatch, scope="repo"):
    monkeypatch.setattr(scenes_route, "_resolve_scene_repo_key",
                        lambda repo, user: "gitcode:o/r")
    monkeypatch.setattr(mgmt_db, "list_scene_market",
                        lambda **kw: ([_scene_row(scope)], 1))
    monkeypatch.setattr(mgmt_db, "batch_scene_liked", lambda *a, **k: {})
    monkeypatch.setattr(mgmt_db, "batch_scene_repo_count", lambda *a, **k: {})
    monkeypatch.setattr(mgmt_db, "list_category_dict", lambda *a, **k: [])
    monkeypatch.setattr(mgmt_db, "list_scene_categories", lambda *a, **k: [])
    monkeypatch.setattr(scenes_route, "_scene_engine_status",
                        lambda *a, **k: {
                            "all_offline": True, "offline_nodes": ["coding"],
                            "selector_dead_nodes": [], "health_unavailable": False})


def test_repo_scene_carries_all_offline_marker(monkeypatch):
    _patch_common(monkeypatch, scope="repo")
    out = scenes_route.list_scenes_market(
        user={"id": 1}, scope="repo", repo="o/r", page=1, page_size=20, limit=0)
    assert out["scenes"]
    assert out["scenes"][0]["health"]["all_offline"] is True
    assert out["scenes"][0]["health"]["offline_nodes"] == ["coding"]


def test_official_scene_has_no_health_probe(monkeypatch):
    _patch_common(monkeypatch, scope="official")
    out = scenes_route.list_scenes_market(
        user={"id": 1}, scope="official", page=1, page_size=20, limit=0)
    assert out["scenes"][0]["health"] is None


def test_repo_scope_without_repo_key_fails_closed(monkeypatch):
    """scope=repo 但解析不出仓库上下文时返回空，禁止返回跨仓仓库场景。"""
    monkeypatch.setattr(scenes_route, "_resolve_scene_repo_key",
                        lambda repo, user: "")
    called = {"n": 0}

    def _boom(**kw):
        called["n"] += 1
        return ([], 0)

    monkeypatch.setattr(mgmt_db, "list_scene_market", _boom)
    out = scenes_route.list_scenes_market(
        user={"id": 1}, scope="repo", repo="", page=1, page_size=20, limit=0)
    assert out == {"scenes": [], "total": 0, "page": 1, "page_size": 20}
    assert called["n"] == 0


def test_repo_scope_passes_repo_key_to_market_query(monkeypatch):
    """scope=repo 时显式仓库上下文应透传给 list_scene_market。"""
    monkeypatch.setattr(scenes_route, "_resolve_scene_repo_key",
                        lambda repo, user: "gitcode:o/r")
    seen = {}

    def _capture(**kw):
        seen.update(kw)
        return ([_scene_row("repo")], 1)

    monkeypatch.setattr(mgmt_db, "list_scene_market", _capture)
    monkeypatch.setattr(scenes_route, "_scene_engine_status",
                        lambda *a, **k: {
                            "all_offline": False, "offline_nodes": [],
                            "selector_dead_nodes": [], "health_unavailable": False})
    monkeypatch.setattr(mgmt_db, "batch_scene_liked", lambda *a, **k: {})
    monkeypatch.setattr(mgmt_db, "batch_scene_repo_count", lambda *a, **k: {})
    monkeypatch.setattr(mgmt_db, "list_category_dict", lambda *a, **k: [])
    monkeypatch.setattr(mgmt_db, "list_scene_categories", lambda *a, **k: [])
    scenes_route.list_scenes_market(
        user={"id": 1}, scope="repo", repo="o/r", page=1, page_size=20, limit=0)
    assert seen["scope"] == "repo"
    assert seen["repo_key"] == "gitcode:o/r"