"""Issue #7864 scene/branch governance regressions (mgmt domain)."""

import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")


def test_scene_scope_counts_single_query_semantics():
    from src.domains.mgmt.pipeline_config import count_scene_scopes
    from src.kernel.session_manager import db, db_lock

    repo = "gitcode:7864/scene-counts"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo,))
        for i, owner in enumerate(("alice", "alice", "bob")):
            c.execute(
                "INSERT INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active, created_by) "
                "VALUES (?,?,?,?,1,?)",
                (f"s7864-{i}", f"scene-{i}", repo, "[]", owner))
        db.commit()
    try:
        all_scope = count_scene_scopes(repo, mine="alice")
        assert all_scope == {"total": 3, "mine_total": 2}
        mine_scope = count_scene_scopes(repo, created_by="alice", mine="alice")
        assert mine_scope == {"total": 2, "all_total": 3}
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo,))
            db.commit()


def test_branches_rolling_pages_preserve_order_and_stop_at_short_page(monkeypatch):
    from src.domains.mgmt.routes import scenes as scenes_mod

    owner, repo = "7864owner", "branches"
    repo_key = f"gitcode:{owner}/{repo}"
    calls = []

    def _page(name):
        return {"name": name, "protected": False}

    def _fake_get(path):
        page = int(path.rsplit("&page=", 1)[-1])
        calls.append(page)
        if page == 1:
            return [_page(f"p1-{i}") for i in range(100)]
        if page == 2:
            return [_page(f"p2-{i}") for i in range(100)]
        if page == 3:
            return [_page(f"p3-{i}") for i in range(5)]
        return {"error": "HTTP 500", "status_code": 500}

    with scenes_mod._branches_cache_lock:
        scenes_mod._branches_cache.clear()
    monkeypatch.setattr(scenes_mod, "_BRANCHES_MAX_PAGES", 6)
    monkeypatch.setattr(scenes_mod, "_BRANCHES_FETCH_WORKERS", 3)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_token_with_refresh",
                        lambda *a, **k: "tok")
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setattr(VcsApiClient, "_card_or_legacy_get",
                        lambda self, path: _fake_get(path))
    user = {"auth_type": "session_token", "repo_key": repo_key}
    out = scenes_mod.list_repo_branches(
        owner, repo, provider="gitcode", repo_key=repo_key, refresh=1, user=user)
    assert out["truncated"] is False
    assert len(out["branches"]) == 205
    assert out["branches"][0]["name"] == "p1-0"
    assert out["branches"][100]["name"] == "p2-0"
    assert out["branches"][204]["name"] == "p3-4"
    assert calls[:2] == [1, 2]
    assert sorted(calls[2:]) == [3, 4, 5]
    with scenes_mod._branches_cache_lock:
        scenes_mod._branches_cache.clear()

def test_branches_rolling_pages_stop_on_error_without_next_batch(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import scenes as scenes_mod

    owner, repo = "7864owner", "branches-error"
    repo_key = f"gitcode:{owner}/{repo}"
    calls = []

    def _page(name):
        return {"name": name, "protected": False}

    def _fake_get(path):
        page = int(path.rsplit("&page=", 1)[-1])
        calls.append(page)
        if page == 1:
            return [_page(f"p1-{i}") for i in range(100)]
        if page == 2:
            return [_page(f"p2-{i}") for i in range(100)]
        if page == 3:
            return {"error": "HTTP 500", "status_code": 500}
        return [_page(f"p{page}-{i}") for i in range(100)]

    with scenes_mod._branches_cache_lock:
        scenes_mod._branches_cache.clear()
    monkeypatch.setattr(scenes_mod, "_BRANCHES_MAX_PAGES", 9)
    monkeypatch.setattr(scenes_mod, "_BRANCHES_FETCH_WORKERS", 3)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_token_with_refresh",
                        lambda *a, **k: "tok")
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setattr(VcsApiClient, "_card_or_legacy_get",
                        lambda self, path: _fake_get(path))
    user = {"auth_type": "session_token", "repo_key": repo_key}
    with pytest.raises(HTTPException) as exc_info:
        scenes_mod.list_repo_branches(
            owner, repo, provider="gitcode", repo_key=repo_key, refresh=1, user=user)
    assert exc_info.value.status_code == 502
    assert calls[:2] == [1, 2]
    assert max(calls) <= 5
    with scenes_mod._branches_cache_lock:
        scenes_mod._branches_cache.clear()
