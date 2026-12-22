"""Issue #4393：会话任务绑定场景的 linked_repos 解析。

换券作用域 = 本仓 ∪ 场景关联仓库。本组用例锁「会话 → 任务 → issue → 场景 →
linked_repos」解析链，以及解析异常一律降级为空集合（保持原单仓作用域，不放宽）。
"""
from __future__ import annotations

import json

import pytest

from src.domains.mgmt.routes.repos import _session_scene_linked_repo_keys

REPO_KEY = "gitcode:owner/main"


def _wire(monkeypatch, *, task_row=("123", REPO_KEY), scene_id="scene-1",
          scene_row=None, resolve_error=None):
    import src.domains.runtime as rt
    import src.api.session_store as session_store
    import src.domains.mgmt as mgmt
    import src.domains.runtime.engine.target_repo_dispatch as trd

    monkeypatch.setattr(rt.public, "task_issue_repo", lambda task_id: task_row)

    def _resolve(repo_key, issue_id=""):
        if resolve_error:
            raise resolve_error
        assert repo_key == REPO_KEY
        assert issue_id == "123"
        return scene_id

    monkeypatch.setattr(session_store, "resolve_scene_id", _resolve)
    monkeypatch.setattr(mgmt.public, "scene_linked_repos_any",
                        lambda sid, rk: scene_row)
    # 目标仓解析不应真的打网络读正文/读场景选项：本组只锁「会话→任务→场景」链路。
    monkeypatch.setattr(session_store, "get_scene_advanced_options",
                        lambda repo_key, scene_id: {})
    monkeypatch.setattr(trd, "fetch_issue_body", lambda *a, **k: "")


def _session(session_key="task-1"):
    return {"auth_type": "session_token", "repo_key": REPO_KEY,
            "session_key": session_key}


def test_parses_linked_repos_column(monkeypatch):
    _wire(monkeypatch, scene_row=(json.dumps(
        [{"repo_key": "gitcode:owner/admin", "branch": "main"},
         {"repo_key": "owner/shared"}]), ""))
    keys = _session_scene_linked_repo_keys(_session())
    assert set(keys) == {"gitcode:owner/admin", "gitcode:owner/shared", REPO_KEY}


def test_falls_back_to_advanced_options(monkeypatch):
    _wire(monkeypatch, scene_row=("", json.dumps(
        {"linked_repos": [{"repo_key": "github:owner/fe"}]})))
    keys = _session_scene_linked_repo_keys(_session())
    assert set(keys) == {"github:owner/fe", REPO_KEY}


def test_no_scene_returns_only_task_repo(monkeypatch):
    _wire(monkeypatch, scene_id="")
    assert set(_session_scene_linked_repo_keys(_session())) == {REPO_KEY}


def test_no_linked_repo_row_returns_empty(monkeypatch):
    _wire(monkeypatch, scene_row=None)
    assert set(_session_scene_linked_repo_keys(_session())) == {REPO_KEY}


def test_resolve_error_degrades_to_empty(monkeypatch):
    _wire(monkeypatch, resolve_error=RuntimeError("db down"))
    assert _session_scene_linked_repo_keys(_session()) == {}


def test_takeover_session_key_prefix_is_stripped(monkeypatch):
    seen = {}

    def _task(task_id):
        seen["id"] = task_id
        return ("123", REPO_KEY)

    import src.domains.runtime as rt
    import src.api.session_store as session_store
    import src.domains.mgmt as mgmt

    monkeypatch.setattr(rt.public, "task_issue_repo", _task)
    monkeypatch.setattr(session_store, "resolve_scene_id", lambda rk, iid: "scene-1")
    monkeypatch.setattr(mgmt.public, "scene_linked_repos_any",
                        lambda sid, rk: ('[{"repo_key": "owner/admin"}]', ""))
    keys = _session_scene_linked_repo_keys(_session("takeover:task-9"))
    assert seen["id"] == "task-9"
    assert set(keys) == {"gitcode:owner/admin", REPO_KEY}


def test_numeric_task_id_is_accepted(monkeypatch):
    """agent_tasks.id 可能是整数，session_key 由 str() 传入也必须能查。"""
    captured = {}

    def _task(task_id):
        captured["id"] = task_id
        return (123, REPO_KEY)

    import src.domains.runtime as rt
    import src.api.session_store as session_store
    import src.domains.mgmt as mgmt

    monkeypatch.setattr(rt.public, "task_issue_repo", _task)
    monkeypatch.setattr(session_store, "resolve_scene_id", lambda rk, iid: "scene-1")
    monkeypatch.setattr(mgmt.public, "scene_linked_repos_any",
                        lambda sid, rk: ('[{"repo_key": "owner/admin"}]', ""))
    keys = _session_scene_linked_repo_keys(_session("42"))
    assert captured["id"] == "42"
    assert set(keys) == {"gitcode:owner/admin", REPO_KEY}
