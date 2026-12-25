"""P1-4 2026-12-19：cloud sandboxes 租户隔离 + check_repo_access 收窄。

并入 p1_round1_b：用户模板列表 published/owner 白名单 + provider configs owner 过滤与掩码。"""
import pytest
from fastapi import HTTPException

from src.api import deps
from src.domains.runtime.routes import runtime as rr

# 合并导入（来自并入的同族测试文件）
import json

from datetime import datetime, timezone

from fastapi import FastAPI

from fastapi.testclient import TestClient

import src.api.deps as deps

import src.domains.mgmt.routes.settings as st

from src.kernel import db_registry



def _api_key_user():
    return {"id": "u-api", "username": "alice", "auth_type": "api_key",
            "token_type": "grape_", "is_admin": 0}


# ---------------------------------------------------------------------------
# check_repo_access：API Key 必须走 managed_repos
# ---------------------------------------------------------------------------

def test_api_key_cross_repo_denied(monkeypatch):
    monkeypatch.setattr(deps, "is_worker_session", lambda u: False)
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitcode:alice/mine"}])
    import src.domains.mgmt.repo_hosting as rh
    monkeypatch.setattr(rh, "is_repo_hosted", lambda key: True)
    with pytest.raises(HTTPException) as ei:
        deps.check_repo_access(_api_key_user(), "gitcode:bob/victim")
    assert ei.value.status_code == 403
    # 稳定错误码：客户端据此区分「API Key 未被托管到该仓」与能力/托管态问题。
    assert ei.value.detail.get("error_code") == "API_KEY_REPO_NOT_MANAGED"


def test_api_key_cross_repo_denied_in_shadow_mode(monkeypatch):
    """off/shadow 档位同样不放行：缺能力绑定不再是 fail-open 的理由。"""
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setattr(deps, "is_worker_session", lambda u: False)
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitcode:alice/mine"}])
    import src.domains.mgmt.repo_hosting as rh
    monkeypatch.setattr(rh, "is_repo_hosted", lambda key: True)
    with pytest.raises(HTTPException) as ei:
        deps.check_repo_access(_api_key_user(), "gitcode:bob/victim")
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "API_KEY_REPO_NOT_MANAGED"


def test_api_key_capability_does_not_bypass_managed_repos(monkeypatch):
    """有路由能力绑定也不能越过 managed_repos：归属是读闸门的第一层。"""
    from src.api.authz_context import set_current, reset_current
    monkeypatch.setattr(deps, "is_worker_session", lambda u: False)
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitcode:alice/mine"}])
    import src.domains.mgmt.repo_hosting as rh
    monkeypatch.setattr(rh, "is_repo_hosted", lambda key: True)
    token = set_current("repo:read")
    try:
        with pytest.raises(HTTPException) as ei:
            deps.check_repo_access(_api_key_user(), "gitcode:bob/victim")
    finally:
        reset_current(token)
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "API_KEY_REPO_NOT_MANAGED"


def test_login_user_cross_repo_keeps_generic_403(monkeypatch):
    """登录用户通道保持原口径：403 不带 API Key 的错误码。"""
    monkeypatch.setattr(deps, "is_worker_session", lambda u: False)
    monkeypatch.setattr(deps.user_db, "get_managed_repos", lambda uid: [])
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership",
                        lambda *a, **k: False)
    import src.domains.mgmt.repo_hosting as rh
    monkeypatch.setattr(rh, "is_repo_hosted", lambda key: True)
    with pytest.raises(HTTPException) as ei:
        deps.check_repo_access({"id": "u-jwt", "username": "alice"}, "gitcode:bob/victim")
    assert ei.value.status_code == 403
    assert "error_code" not in (ei.value.detail or {})


def test_api_key_own_repo_allowed(monkeypatch):
    monkeypatch.setattr(deps, "is_worker_session", lambda u: False)
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitcode:alice/mine"}])
    assert deps.check_repo_access(_api_key_user(), "gitcode:alice/mine") is None


def test_worker_session_still_exempt(monkeypatch):
    monkeypatch.setattr(deps, "is_worker_session", lambda u: True)
    assert deps.check_repo_access({"auth_type": "session_token"}, "gitcode:bob/x") is None


# ---------------------------------------------------------------------------
# 列表：无 repo_key 按 managed_repos 过滤
# ---------------------------------------------------------------------------

def test_visible_repo_keys_admin_vs_user(monkeypatch):
    assert rr._cloud_sandbox_visible_repo_keys(
        {"id": "a1", "username": "root", "token_type": "admin"}) is None
    # 认领路径经 src.domains.mgmt.public.get_managed_repos 转发三参到 user.db，
    # 只 patch 实现层会让 1 参 lambda 在转发处 TypeError 并被 fail-closed 成 []；
    # 这里 patch 转发入口本身（契约不变，断言不放宽）。
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "get_managed_repos",
                        lambda *a, **k: [{"repo_key": "gitcode:alice/a"},
                                         {"repo_key": "github:alice/b"}])
    keys = rr._cloud_sandbox_visible_repo_keys(_api_key_user())
    assert "gitcode:alice/a" in keys and "github:alice/b" in keys
    monkeypatch.setattr(mgmt_public, "get_managed_repos", lambda *a, **k: [])
    assert rr._cloud_sandbox_visible_repo_keys(_api_key_user()) == []


def test_list_without_repo_key_filters_by_owner(monkeypatch):
    seen = []

    def _fetch(sql, params=(), domains=()):
        seen.append((sql, params))
        return [(0,)] if "COUNT(*)" in sql else []

    monkeypatch.setattr(rr, "_fetch_across_domains", _fetch)
    monkeypatch.setattr(rr, "_cloud_sandbox_visible_repo_keys",
                        lambda user: ["gitcode:alice/a"])
    out = rr.runtime_list_cloud_sandboxes(user=_api_key_user())
    assert out["total"] == 0
    where = [s for s, _ in seen if "COUNT(*)" in s][0]
    assert "s.repo_key IN (?)" in where


def test_list_admin_not_filtered(monkeypatch):
    seen = []

    def _fetch(sql, params=(), domains=()):
        seen.append((sql, params))
        return [(0,)] if "COUNT(*)" in sql else []

    monkeypatch.setattr(rr, "_fetch_across_domains", _fetch)
    monkeypatch.setattr(rr, "_cloud_sandbox_visible_repo_keys", lambda user: None)
    rr.runtime_list_cloud_sandboxes(user={"id": "a1", "token_type": "admin"})
    where = [s for s, _ in seen if "COUNT(*)" in s][0]
    assert "s.repo_key IN" not in where


# ---------------------------------------------------------------------------
# kill：空 repo_key 非 admin 403；非 provider owner 403；admin 放行
# ---------------------------------------------------------------------------

def _patch_kill_row(monkeypatch, repo_key="", provider_id="prov-a", state="running"):
    monkeypatch.setattr(
        rr, "_fetch_across_domains_with_hit",
        lambda sql, params=(), domains=(): ([("cubesandbox", state, repo_key, provider_id)], "runtime"))


def test_kill_empty_repo_key_non_admin_denied(monkeypatch):
    _patch_kill_row(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        rr.runtime_kill_cloud_sandbox("s1", user=_api_key_user())
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "SANDBOX_KILL_FORBIDDEN"


def test_kill_non_provider_owner_denied(monkeypatch):
    _patch_kill_row(monkeypatch, repo_key="gitcode:alice/a")
    # kill 是写操作：handler 内 import 的闸门是 check_repo_write_access。
    # mock 打错成读版本时，真实实现会先抛 403 REPO_* 掩盖 provider 归属判定。
    monkeypatch.setattr(deps, "check_repo_write_access",
                        lambda u, r, *a, **k: None)
    monkeypatch.setattr(rr, "_user_may_manage_provider", lambda user, pid: False)
    with pytest.raises(HTTPException) as ei:
        rr.runtime_kill_cloud_sandbox("s1", user=_api_key_user())
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "SANDBOX_PROVIDER_NOT_OWNED"


def test_kill_admin_empty_repo_key_allowed(monkeypatch):
    _patch_kill_row(monkeypatch, repo_key="", state="killed")
    out = rr.runtime_kill_cloud_sandbox(
        "s1", user={"id": "a1", "username": "root", "token_type": "admin"})
    assert out["status"] == "already_killed"

def test_cloud_sandbox_routes_registered_on_handlers():
    """回归：helper 不得插在装饰器与 handler 之间（会把 handler 变成 query/body 参数）。"""
    routes = {getattr(r, "path", ""): getattr(getattr(r, "endpoint", None), "__name__", "")
              for r in rr.router.routes}
    assert routes.get("/api/runtime/cloud-sandboxes") == "runtime_list_cloud_sandboxes"
    assert routes.get("/api/runtime/cloud-sandboxes/{sandbox_id}") == "runtime_kill_cloud_sandbox"


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_p1_round1_b.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

NOW = datetime.now(timezone.utc).isoformat()


PID_OWN = "p1b-own"


PID_OTHER = "p1b-other"


PID_GLOBAL = "p1b-global"


CRED_OWN = 9201


CRED_OTHER = 9202


USER_OWN = {"id": "u-p1b-own", "username": "p1b-own", "role": "user"}


USER_ADMIN = {"id": "u-p1b-admin", "username": "admin", "role": "admin",
              "token_type": "admin"}


def _seed():
    with db_registry.cursor_for("runtime", write=True) as c:
        for cid, name in ((CRED_OWN, "p1b-own"), (CRED_OTHER, "p1b-other")):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            c.execute("INSERT INTO runtime_credentials "
                      "(id, token_hash, name, scope, owner_name, status) "
                      "VALUES (?,?,?,?,?,?)", (cid, "h" + str(cid), name, "user", name, "active"))
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id LIKE 'p1b-%'")
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id LIKE 'p1b-%'")
        for pid, rid, ep in ((PID_OWN, CRED_OWN, "https://own"),
                             (PID_OTHER, CRED_OTHER, "https://other"),
                             (PID_GLOBAL, 0, "https://global")):
            c.execute("INSERT INTO grape_t_sandbox_provider_config "
                      "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                      "max_sandboxes, updated_by, runtime_credential_id) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (pid, pid, "devbox", ep, "enc-key", json.dumps({"secret": "x"}),
                       1, 10, "p1b-own", rid))
        _tpl(c, "p1b-own-pub", PID_OWN, "p1b-own-pub", "published", "ready", "ok")
        _tpl(c, "p1b-own-draft", PID_OWN, "p1b-own-draft", "draft", "ready", "ok")
        _tpl(c, "p1b-other-pub", PID_OTHER, "p1b-other-pub", "published", "ready", "ok")
        _tpl(c, "p1b-global-pub", PID_GLOBAL, "p1b-global-pub", "published", "ready", "ok")


def _tpl(c, row_id, pid, template_id, review, source, probe):
    c.execute(
        "INSERT INTO grape_t_sandbox_templates "
        "(id, name, provider_id, template_id, alias, description, engines, preinstalled, "
        "disk_size_mb, enabled, created_at, updated_at, created_by, updated_by, "
        "review_status, source_status, probe_status) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row_id, template_id, pid, template_id, "secret-alias", "desc", "[]", "secret-pre",
         12345, 1, NOW, NOW, "p1b-own", "p1b-own", review, source, probe))


@pytest.fixture()
def _setup(monkeypatch):
    _seed()
    monkeypatch.setattr(deps, "get_current_user_or_api_key", lambda request: USER_OWN)
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id LIKE 'p1b-%'")
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id LIKE 'p1b-%'")
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id IN (?,?)", (CRED_OWN, CRED_OTHER))


def _client(user):
    app = FastAPI()
    app.include_router(st.router)
    app.dependency_overrides[st.require_no_session_token] = lambda: user
    return TestClient(app)


def _headers():
    return {"Authorization": "Bearer fake-session"}


def test_user_template_list_only_published_visible(_setup):
    r = _client(USER_OWN).get("/api/settings/sandbox-templates",
                              params={"page_size": 0}, headers=_headers())
    assert r.status_code == 200, r.text
    ids = {t["template_id"] for t in r.json()["templates"]}
    assert "p1b-own-pub" in ids
    assert "p1b-global-pub" in ids
    assert "p1b-own-draft" not in ids and "p1b-other-pub" not in ids
    row = next(t for t in r.json()["templates"] if t["template_id"] == "p1b-own-pub")
    for internal in ("alias", "preinstalled", "disk_size_mb"):
        assert internal not in row


def test_user_template_provider_id_foreign_403(_setup):
    r = _client(USER_OWN).get("/api/settings/sandbox-templates",
                              params={"provider_id": PID_OTHER}, headers=_headers())
    assert r.status_code == 403, r.text
    r = _client(USER_OWN).get("/api/settings/sandbox-templates",
                              params={"provider_id": PID_OWN}, headers=_headers())
    assert r.status_code == 200
    assert {t["template_id"] for t in r.json()["templates"]} == {"p1b-own-pub"}


def test_provider_configs_owner_only_and_masked(_setup):
    r = _client(USER_OWN).get("/api/settings/sandbox-provider-configs")
    assert r.status_code == 200, r.text
    cfgs = r.json()["configs"]
    assert [c["id"] for c in cfgs] == [PID_OWN]
    own = cfgs[0]
    assert own["endpoint"] == "" and own["extra_config"] == {}
    assert own["api_key"] == "***"

    admin = _client(USER_ADMIN).get("/api/settings/sandbox-provider-configs")
    assert admin.status_code == 200
    ids = {c["id"] for c in admin.json()["configs"]}
    assert {PID_OWN, PID_OTHER, PID_GLOBAL} <= ids
    a_own = next(c for c in admin.json()["configs"] if c["id"] == PID_OWN)
    assert a_own["endpoint"] == "https://own"
    assert a_own["extra_config"].get("secret") == "x"
