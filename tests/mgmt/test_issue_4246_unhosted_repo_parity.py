"""Issue #4246：未托管仓库读接口权限口径统一。

验收矩阵（同一未托管仓库）：
- project-info / settings gitcode-repo / dashboard / pipeline 一律 403，
  且错误体 `code=="unhosted"`、`host_required is True`、`repo=="owner/repo"`；
- 已托管仓库上述接口回归 200；
- 会话令牌作用域不匹配仍 403，且 `code=="scope_mismatch"`（不得混淆为 unhosted）。
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi.testclient import TestClient

from src.api import db_setup
from src.api.deps import (get_current_user_or_api_key, require_no_session_token,
                          require_org_member)
from src.api.main import app
from src.kernel.session_manager import db, db_lock

HOSTED = "org/hosted4246"
UNHOSTED = "org/unhosted4246"
OTHER = "org/other4246"
# Issue #4246 复审 R1：登记写法与请求路径大小写不一致（#3397 语义）。
MIXED_LOWER = "songspace/mixedcase4246"
MIXED_NOJOIN_LOWER = "songspace/mixednojoin4246"
HOSTED_KEY = f"gitcode:{HOSTED}"
OTHER_KEY = f"gitcode:{OTHER}"
MIXED_KEY = "gitcode:SongSpace/MixedCase4246"
MIXED_NOJOIN_KEY = "gitcode:SongSpace/MixedNoJoin4246"
USER_ID = 424601
USER = {"id": USER_ID, "username": "u4246", "auth_type": "jwt"}


def _cleanup():
    keys = (HOSTED_KEY, OTHER_KEY, MIXED_KEY, MIXED_NOJOIN_KEY)
    with db_lock:
        c = db.cursor()
        c.execute(f"DELETE FROM managed_repos WHERE repo_key IN ({','.join('?' * len(keys))})", keys)
        c.execute(f"DELETE FROM user_repos WHERE repo_key IN ({','.join('?' * len(keys))})", keys)
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE '4246%'")
        db.commit()


def setup_module():
    db_setup.init_database()
    _cleanup()
    from src.domains.mgmt.user import db as user_db
    # 已托管仓库：全局登记 + 当前用户可见。
    user_db.add_managed_repo(HOSTED_KEY, "org", "hosted4246")
    user_db.mark_user_repo_join(USER_ID, HOSTED_KEY)
    # 作用域不匹配用例的目标仓库也必须已托管（否则会先命中 unhosted）。
    user_db.add_managed_repo(OTHER_KEY, "org", "other4246")
    # 混合大小写登记：请求走全小写路径仍须判已托管（#3397 读取侧口径）。
    user_db.add_managed_repo(MIXED_KEY, "SongSpace", "MixedCase4246")
    user_db.mark_user_repo_join(USER_ID, MIXED_KEY)
    # 已托管但未授予当前用户：dashboard 路径须回通用 403（不得判 unhosted）。
    user_db.add_managed_repo(MIXED_NOJOIN_KEY, "SongSpace", "MixedNoJoin4246")


def teardown_module():
    _cleanup()


@pytest.fixture()
def client():
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: USER
    app.dependency_overrides[require_no_session_token] = lambda: USER
    app.dependency_overrides[require_org_member] = lambda: USER
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def _assert_unhosted(resp):
    assert resp.status_code == 403, resp.text[:500]
    body = resp.json()["detail"]
    assert body["code"] == "unhosted", body
    assert body["host_required"] is True, body
    assert body["repo"] == UNHOSTED, body


def test_project_info_unhosted_403(client):
    _assert_unhosted(client.get(f"/api/repos/{UNHOSTED}/project-info"))


def test_settings_gitcode_repo_unhosted_403(client):
    _assert_unhosted(client.get(f"/api/settings/gitcode-repo/{UNHOSTED}"))


def test_dashboard_unhosted_403(client):
    _assert_unhosted(client.get("/api/dashboard/efficiency", params={"repo": UNHOSTED}))


def test_pipeline_unhosted_403(client):
    _assert_unhosted(client.get(f"/api/pipeline/{UNHOSTED}"))


def test_project_info_hosted_200(client):
    r = client.get(f"/api/repos/{HOSTED}/project-info")
    assert r.status_code == 200, r.text[:500]
    assert r.json()["repo_key"] == HOSTED_KEY


def test_settings_gitcode_repo_hosted_200(client):
    with patch("src.kernel.token_resolver.TokenResolver.resolve",
               return_value=SimpleNamespace(token="", level="")), \
            patch("src.domains.mgmt.user.repo_manager.resolve_bot_username",
                  return_value=""), \
            patch("src.domains.mgmt.vcs.create_provider_from_repo_key",
                  return_value=SimpleNamespace(provider_name="gitcode")):
        r = client.get(f"/api/settings/gitcode-repo/{HOSTED}")
    assert r.status_code == 200, r.text[:500]


def test_dashboard_hosted_200(client):
    r = client.get("/api/dashboard/efficiency", params={"repo": HOSTED})
    assert r.status_code == 200, r.text[:500]


def test_pipeline_hosted_200(client):
    r = client.get(f"/api/pipeline/{HOSTED}")
    assert r.status_code == 200, r.text[:500]


def test_scope_mismatch_still_403_with_distinct_code():
    from src.api.deps import get_current_user_or_api_key as dep
    session_user = {"id": USER_ID, "username": "u4246", "auth_type": "session_token",
                    "repo_key": OTHER_KEY}
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[dep] = lambda: session_user
    try:
        r = TestClient(app).get(f"/api/repos/{HOSTED}/project-info")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
    assert r.status_code == 403, r.text[:500]
    body = r.json()["detail"]
    assert body["code"] == "scope_mismatch", body
    assert body["code"] != "unhosted", body

def test_hosted_probe_resolves_non_default_provider_prefix():
    """托管行带非默认平台前缀（github:）时不得被误判未托管（Issue #4246）。"""
    from src.domains.mgmt.repo_hosting import is_repo_hosted
    from src.domains.mgmt.user import db as user_db
    key = "github:org/gh4246"
    user_db.add_managed_repo(key, "org", "gh4246")
    try:
        assert is_repo_hosted("org", "gh4246") is True
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (key,))
            db.commit()


def test_mixed_case_registered_repo_reads_200(client):
    """复审 R1：登记 `SongSpace/MixedCase4246`、请求全小写路径仍须 200（#3397 口径）。"""
    r = client.get(f"/api/repos/{MIXED_LOWER}/project-info")
    assert r.status_code == 200, r.text[:500]
    with patch("src.kernel.token_resolver.TokenResolver.resolve",
               return_value=SimpleNamespace(token="", level="")), \
            patch("src.domains.mgmt.user.repo_manager.resolve_bot_username",
                  return_value=""), \
            patch("src.domains.mgmt.vcs.create_provider_from_repo_key",
                  return_value=SimpleNamespace(provider_name="gitcode")):
        s = client.get(f"/api/settings/gitcode-repo/{MIXED_LOWER}")
    assert s.status_code == 200, s.text[:500]


def test_mixed_case_hosted_without_access_stays_generic_403(client):
    """复审 R1：已托管但用户无权 → 通用 403，不得反向告知「请先托管」（dashboard 路径）。"""
    r = client.get("/api/dashboard/efficiency", params={"repo": MIXED_NOJOIN_LOWER})
    assert r.status_code == 403, r.text[:500]
    assert r.json()["detail"]["code"] != "unhosted", r.text[:500]


def test_empty_candidate_set_is_not_hosted():
    """空候选集恒假（不得因空集把仓库判成已托管而绕开 403 unhosted）。"""
    from src.domains.mgmt.user.db import managed_repo_exists_any_ci
    assert managed_repo_exists_any_ci([]) is False
    assert managed_repo_exists_any_ci([""]) is False


def test_lock_timeout_probe_returns_503_not_unhosted(client, monkeypatch):
    """复审 R3：等锁超预算 → 503 + Retry-After（#4295），不得降级成 403 unhosted。"""
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    def _timeout(_keys):
        raise LockAcquireTimeout(0.2, 0.3, "holder", "-")

    monkeypatch.setattr("src.domains.mgmt.user.db.managed_repo_exists_any_ci", _timeout)
    monkeypatch.setenv("DB_LOCK_RETRY_AFTER_S", "3")
    # ensure_repo_hosted 路径（project-info / settings）
    r = client.get(f"/api/repos/{UNHOSTED}/project-info")
    assert r.status_code == 503, r.text[:500]
    assert r.headers.get("Retry-After") == "3", dict(r.headers)
    body = r.json()
    assert body["code"] == 503, body
    assert body["reason"] == "db_lock_acquire_timeout", body
    # check_repo_access 路径（dashboard / pipeline）同一口径
    d = client.get("/api/dashboard/efficiency", params={"repo": UNHOSTED})
    assert d.status_code == 503, d.text[:500]


def test_probe_error_fails_open_not_unhosted(client, monkeypatch):
    """复审 R3：非锁查询异常按「已托管」失败开放，不得静默判未托管。"""

    def _boom(_keys):
        raise RuntimeError("managed_repos query down")

    monkeypatch.setattr("src.domains.mgmt.user.db.managed_repo_exists_any_ci", _boom)
    r = client.get(f"/api/repos/{UNHOSTED}/project-info")
    assert r.status_code == 200, r.text[:500]
    assert "host_required" not in r.text, r.text[:500]
