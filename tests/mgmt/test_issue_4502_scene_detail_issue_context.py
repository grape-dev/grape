# -*- coding: utf-8 -*-
"""Issue #4502：scenes detail 与 a2a handoff 场景解析口径统一。

验收覆盖：
  T1 正例：会话 token / Issue 上下文按 Issue 绑定场景解析 → 200，nodes 与
     a2a handoff（_scene_node_check）同源一致；
  T2 无场景绑定 → 409 scene_no_binding（非裸 404，带替代途径）；
  T3 场景不存在 → 404 scene_not_found（可区分 + 替代途径）；
  T4 无权访问（跨仓库）→ 403 scene_forbidden（可区分 + 替代途径）；
  T5 既有 scene_id 直查语义保留（直查命中优先，不被 Issue 上下文改写）；
  T6 409 行为保持不变：valid_targets / nodes 与 scenes detail 同源。
"""
import json
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_4502_scene_detail.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.routes.webhook import _scene_node_check  # noqa: E402
from src.domains.mgmt.pipeline_config import invalidate_scene_cache  # noqa: E402

init_database()

REPO = "gitcode:org/issue4502"
OTHER_REPO = "gitcode:org/other4502"


def _clean():
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key IN (?,?)", (REPO, OTHER_REPO))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key IN (?,?)",
                  (REPO, OTHER_REPO))
        c.execute("DELETE FROM session_api_tokens WHERE repo_key IN (?,?)",
                  (REPO, OTHER_REPO))
        c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?)",
                  (REPO, OTHER_REPO))
        db.commit()


@pytest.fixture(autouse=True)
def _fixture_clean():
    _clean()
    yield
    _clean()


@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")


def _set_issue(number, scene_id, repo_key=REPO):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
            "VALUES (0,'',?,?,?)", (repo_key, number, scene_id))
        db.commit()


def _set_scene(scene_id, nodes, repo_key=REPO):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, "
            "is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, repo_key, json.dumps(nodes)))
        db.commit()


def _set_managed_repo(repo_key):
    with db_lock:
        _owner, _name = repo_key.split(":", 1)[1].split("/", 1)
        db.cursor().execute(
            "INSERT OR IGNORE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (repo_key, _owner, _name, f"{_owner}/{_name}"))
        db.commit()


def _make_session_token(repo_key=REPO):
    import hashlib
    import secrets
    import time
    tok = "tk_" + secrets.token_urlsafe(24)
    with db_lock:
        db.cursor().execute(
            "INSERT INTO session_api_tokens "
            "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at) "
            "VALUES (?,?,?,?,?,?)",
            ("k-4502", repo_key, "coding", 1,
             hashlib.sha256(tok.encode()).hexdigest(), int(time.time()) + 600))
        db.commit()
    return tok


def _jwt_client(monkeypatch, repo_key=REPO):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_user_or_none, get_current_user_or_api_key
    import src.api.session_store as store
    import src.domains.mgmt.user.db as user_db
    user = {"id": 1, "username": "alice", "auth_type": "jwt"}
    app.dependency_overrides[get_user_or_none] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    monkeypatch.setattr(user_db, "get_managed_repos",
                        lambda *a, **k: [{"repo_key": repo_key}])
    monkeypatch.setattr(store, "is_agent_enabled", lambda *a, **k: True)
    _set_managed_repo(repo_key)
    return TestClient(app), app


def _assert_error(resp, status, error_code):
    assert resp.status_code == status, resp.text
    detail = resp.json()["detail"]
    # code 保留整数信封（兼容原裸 404 消费方），分类放 error_code
    assert detail["code"] == status, detail
    assert detail["error_code"] == error_code, detail
    alternative = detail.get("alternative") or ""
    assert "pipeline.segments" in alternative, detail


def test_t1_session_token_issue_context_resolves_bound_scene():
    """AC1：会话 token + Issue 上下文按绑定场景解析，nodes 与 handoff 同源。"""
    nodes = [{"id": "vod"}, {"id": "issue"}, {"id": "coding"}, {"id": "qa"}]
    _set_issue(1, "scene-4502")
    _set_scene("scene-4502", nodes)
    _set_managed_repo(REPO)
    from fastapi.testclient import TestClient
    from src.api.main import app
    tk = _make_session_token()
    client = TestClient(app)
    r = client.get("/api/scenes/auto?issue_number=1",
                   headers={"Authorization": f"Bearer {tk}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == "scene-4502"
    assert [n["id"] for n in body["nodes"]] == ["vod", "issue", "coding", "qa"]
    # 与 a2a handoff 判定集合同源一致
    ck = _scene_node_check(REPO, 1, "coding")
    assert body["valid_targets"] == ck["valid_targets"]
    assert [n["id"] for n in body["nodes"]] == [n["id"] for n in ck["nodes"]]


def test_t1b_explicit_issue_number_equals_bound_scene(monkeypatch):
    """AC1：显式 issue_number + 真实 scene_id 也走同一口径 → 200。"""
    _set_issue(11, "scene-4502")
    _set_scene("scene-4502", [{"id": "coding"}, {"id": "qa"}])
    client, app = _jwt_client(monkeypatch)
    try:
        r = client.get("/api/scenes/scene-4502?repo=org/issue4502&issue_number=%2311")
        assert r.status_code == 200, r.text
        assert r.json()["valid_targets"] == ["coding", "qa"]
    finally:
        app.dependency_overrides.clear()


def test_t2_no_scene_binding_is_distinguishable(monkeypatch):
    """AC2：Issue 无绑定场景、仓库无默认场景 → 409 scene_no_binding + 替代途径。"""
    _set_issue(2, "")
    client, app = _jwt_client(monkeypatch)
    try:
        r = client.get("/api/scenes/auto?repo=org/issue4502&issue_number=2")
        _assert_error(r, 409, "scene_no_binding")
        assert "2" in r.json()["detail"]["issue"]
    finally:
        app.dependency_overrides.clear()


def test_t3_scene_not_found_is_distinguishable(monkeypatch):
    """AC3：Issue 绑定场景已不存在 → 404 scene_not_found（非裸 404）+ 替代途径。"""
    _set_issue(3, "ghost-scene-4502")
    client, app = _jwt_client(monkeypatch)
    try:
        r = client.get("/api/scenes/auto?repo=org/issue4502&issue_number=3")
        _assert_error(r, 404, "scene_not_found")
        # 直查不存在场景同样返回可区分 404（既有 404 状态码保留）
        r2 = client.get("/api/scenes/ghost-scene-4502?repo=org/issue4502")
        _assert_error(r2, 404, "scene_not_found")
    finally:
        app.dependency_overrides.clear()


def test_t4_cross_repo_scene_is_forbidden(monkeypatch):
    """AC2：Issue 属于同 provider 其它仓库 → 403 scene_forbidden（与不存在可区分）。"""
    _set_issue(4, "scene-other", repo_key=OTHER_REPO)
    _set_scene("scene-other", [{"id": "coding"}], repo_key=OTHER_REPO)
    _set_managed_repo(REPO)
    from fastapi.testclient import TestClient
    from src.api.main import app
    tk = _make_session_token()
    client = TestClient(app)
    r = client.get("/api/scenes/auto?issue_number=4",
                   headers={"Authorization": f"Bearer {tk}"})
    _assert_error(r, 403, "scene_forbidden")


def test_t4b_cross_repo_scene_id_is_forbidden(monkeypatch):
    """AC2：会话 token 下按 Issue 上下文查跨仓库场景 → 403 scene_forbidden。"""
    _set_issue(40, "scene-other", repo_key=OTHER_REPO)
    _set_scene("scene-other", [{"id": "coding"}], repo_key=OTHER_REPO)
    _set_managed_repo(REPO)
    from fastapi.testclient import TestClient
    from src.api.main import app
    tk = _make_session_token()
    client = TestClient(app)
    r = client.get("/api/scenes/scene-other?issue_number=40",
                   headers={"Authorization": f"Bearer {tk}"})
    _assert_error(r, 403, "scene_forbidden")


def test_t4c_lookup_unavailable_fails_closed(monkeypatch):
    """Issue #7399：归属反查不可用 → 403 scene_forbidden + degraded，不得 fail-open 放行。"""
    _set_issue(41, "scene-4502")
    _set_scene("scene-4502", [{"id": "coding"}])
    _set_managed_repo(REPO)
    import src.domains.runtime.public as rt

    def _fail(name, params=()):
        raise RuntimeError("(1146, \"Table 'grape_prod_mgmt.issue' doesn't exist\")")

    monkeypatch.setattr(rt, "read_one_any", _fail)
    from fastapi.testclient import TestClient
    from src.api.main import app
    tk = _make_session_token()
    client = TestClient(app)
    r = client.get("/api/scenes/auto?issue_number=41",
                   headers={"Authorization": f"Bearer {tk}"})
    _assert_error(r, 403, "scene_forbidden")
    assert r.json()["detail"]["degraded"] == "issue_repo_lookup_failed", r.text


def test_t5_direct_scene_lookup_semantics_preserved(monkeypatch):
    """AC4：既有 scene_id 直查语义保留——直查命中优先，不被 Issue 绑定改写。"""
    _set_issue(5, "scene-bound-4502")
    _set_scene("scene-bound-4502", [{"id": "coding"}])
    _set_scene("scene-direct-4502", [{"id": "qa"}])
    client, app = _jwt_client(monkeypatch)
    try:
        # 直查另一已应用场景：即使带 Issue 上下文也返回直查场景
        r = client.get("/api/scenes/scene-direct-4502?repo=org/issue4502&issue_number=5")
        assert r.status_code == 200, r.text
        assert r.json()["id"] == "scene-direct-4502"
        # 不带 Issue 上下文的直查行为不变
        r2 = client.get("/api/scenes/scene-bound-4502?repo=org/issue4502")
        assert r2.status_code == 200, r2.text
        assert r2.json()["valid_targets"] == ["coding"]
    finally:
        app.dependency_overrides.clear()


def test_t6_409_unchanged_and_same_source_as_detail(monkeypatch):
    """AC3：a2a handoff 409 行为保持不变，valid_targets / nodes 与 detail 同源。"""
    _set_issue(6, "scene-4502")
    _set_scene("scene-4502", [
        {"id": "coding", "tag": "coding-agent"},
        {"id": "qa", "tag": "qa", "enabled": False},
    ])
    client, app = _jwt_client(monkeypatch)
    import src.api.a2a_terminal_guard as _tg
    monkeypatch.setattr(_tg, "guard_terminal_dispatch", lambda *a, **k: None)
    try:
        detail = client.get("/api/scenes/scene-4502?repo=org/issue4502&issue_number=6")
        assert detail.status_code == 200, detail.text
        dbody = detail.json()
        r409 = client.post("/api/a2a", json={"agent": "sre", "payload": {
            "repository": "org/issue4502", "issue_number": "6",
            "context": "issue4502 t6 409"}})
        assert r409.status_code == 409, r409.text
        body = r409.json()
        # 既有 409 契约字段/行为保持不变
        assert body["skipped"] == "not_in_scene"
        assert body["ok"] is False
        assert body["handoff_result"] == "rejected"
        assert body["conflict_reason"] == "not_in_scene"
        # 与 scenes detail 同源
        assert body["valid_targets"] == dbody["valid_targets"] == ["coding"]
        assert [n["id"] for n in dbody["nodes"] if n.get("enabled", True)] == ["coding"]
    finally:
        app.dependency_overrides.clear()