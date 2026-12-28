from __future__ import annotations

import ast
import os

import src.api.deps as deps
from src.domains.mgmt.auth import grape_account_db


def test_deps_defines_lock_and_status_cache_once():
    root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
    path = os.path.join(root, "src", "api", "deps.py")
    with open(path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = []
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        elif isinstance(node, ast.Assign):
            names.extend(t.id for t in node.targets if isinstance(t, ast.Name))
    for name in ("_gitcode_refresh_locks", "_user_status_cache"):
        assert names.count(name) == 1, f"{name} 顶层定义出现 {names.count(name)} 次"


def test_refresh_lock_registry_is_bounded(monkeypatch):
    monkeypatch.setattr("src.kernel.lock.acquire_lock", lambda *a, **kw: True)
    monkeypatch.setattr("src.kernel.lock.release_lock", lambda *a, **kw: None)
    monkeypatch.setattr(deps.user_db, "refresh_gitcode_oauth_token",
                        lambda user_id: f"tok-{user_id}")
    for i in range(200):
        assert deps.try_refresh_gitcode_token(f"user-{i}") == f"tok-user-{i}"
    assert len(deps._gitcode_refresh_locks) == 0


def test_user_status_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(grape_account_db, "get_status_and_token_version",
                        lambda uid: (1, 3, f"name-{uid}"))
    limit = deps._USER_STATUS_CACHE_MAX_ENTRIES
    for i in range(limit + 500):
        uid = f"uid-7982-{i}"
        assert deps.get_user_status_cached(uid) == (3, 1, f"name-{uid}")
    assert len(deps._user_status_cache) <= limit


def test_user_status_cache_hits_and_invalidates(monkeypatch):
    calls = []

    def _status(uid):
        calls.append(uid)
        return (1, 3, "name")

    monkeypatch.setattr(grape_account_db, "get_status_and_token_version", _status)
    uid = "uid-7982-hit"
    deps.invalidate_user_cache(uid)
    assert deps.get_user_status_cached(uid) == (3, 1, "name")
    assert deps.get_user_status_cached(uid) == (3, 1, "name")
    assert calls == [uid]
    deps.invalidate_user_cache(uid)
    assert deps.get_user_status_cached(uid) == (3, 1, "name")
    assert calls == [uid, uid]
