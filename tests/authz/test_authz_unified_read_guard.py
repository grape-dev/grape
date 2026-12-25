# -*- coding: utf-8 -*-
"""统一读守卫：关系 ∪ 组织成员 ∪ authz 绑定 + shadow 观察。

覆盖：
- resolve_scope：团队组织、空 org_id → 个人空间、解析失败空串；
- guard_repo_read：session_token / api_key / 关系 / 成员 / authz / shadow；
- shadow 观察失败不影响现有放行，且按 subject+cap+repo 去重；
- 解析失败、未托管、PDP 不可用的错误语义。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.api import authz_pep, authz_pep_guard, deps
from src.domains.mgmt import repo_hosting
from src.kernel.session_manager import db, db_lock

PERSONAL_ORG = "rg_personal_org"
TEAM_ORG = "rg_team_org"
UID = "rg_user"
EMPTY_KEY = "gitcode:rg_owner/empty-repo"
TEAM_KEY = "gitcode:rg_owner/team-repo"
ALL_KEYS = (EMPTY_KEY, TEAM_KEY)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


def _wipe():
    with db_lock:
        c = db.cursor()
        for rk in ALL_KEYS:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (PERSONAL_ORG, TEAM_ORG))
        db.commit()


@pytest.fixture(autouse=True)
def _seed(monkeypatch):
    # 去重缓存无默认值（生产未显式配置即不启用）；测试里显式打开以验证去重行为。
    monkeypatch.setattr(deps, "_READ_SHADOW_TTL_S", 60)
    monkeypatch.setattr(deps, "_READ_SHADOW_CACHE_MAX", 1024)
    _wipe()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO organization (id, name, slug, owner_id, is_personal)"
            " VALUES (?,?,?,?,1)",
            (PERSONAL_ORG, PERSONAL_ORG, PERSONAL_ORG, UID),
        )
        c.execute(
            "INSERT OR REPLACE INTO organization (id, name, slug, owner_id, is_personal)"
            " VALUES (?,?,?,?,0)",
            (TEAM_ORG, TEAM_ORG, TEAM_ORG, "rg_team_owner"),
        )
        c.execute(
            "INSERT OR REPLACE INTO managed_repos"
            " (repo_key, repo_owner, repo_name, full_name, org_id, host_user_id) VALUES (?,?,?,?,?,?)",
            (EMPTY_KEY, "rg_owner", "empty-repo", "rg_owner/empty-repo", "", UID),
        )
        c.execute(
            "INSERT OR REPLACE INTO managed_repos"
            " (repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,?)",
            (TEAM_KEY, "rg_owner", "team-repo", "rg_owner/team-repo", TEAM_ORG),
        )
        c.execute(
            "INSERT OR REPLACE INTO user_repos"
            " (user_id, repo_key, owner, name, is_admin, is_join) VALUES (?,?,?,?,1,1)",
            (UID, EMPTY_KEY, "rg_owner", "empty-repo"),
        )
        db.commit()
    deps._READ_SHADOW_CACHE.clear()
    yield
    _wipe()
    deps._READ_SHADOW_CACHE.clear()


def _patch_relations(monkeypatch, *, relation=False, member=False):
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation", lambda uid, rk: relation)
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership", lambda uid, rk: member)


def _patch_scope(monkeypatch, scope="org:scope-id/repo:empty-repo"):
    monkeypatch.setattr(authz_pep_guard, "resolve_repo_scope", lambda rk: scope)


def _assert_http(exc_info, status, code=None):
    assert exc_info.value.status_code == status
    if code is not None:
        assert exc_info.value.detail.get("error_code") == code


def test_resolve_scope_team_personal_and_unresolved():
    assert authz_pep_guard.resolve_scope("rg_owner", "team-repo") == f"org:{TEAM_ORG}/repo:team-repo"
    assert authz_pep_guard.resolve_scope("rg_owner", "empty-repo") == f"org:{PERSONAL_ORG}/repo:empty-repo"
    assert authz_pep_guard.resolve_scope("rg_owner", "not-hosted") == ""
    # is_admin 仍为 1 也不能代替托管归属：host_user_id 为空即解析失败，不回退 owner 名
    with db_lock:
        db.execute("UPDATE managed_repos SET host_user_id='' WHERE repo_key=?", (EMPTY_KEY,))
        db.commit()
    assert authz_pep_guard.resolve_scope("rg_owner", "empty-repo") == ""


def test_relation_hit_allows_and_shadow_observes_once(monkeypatch):
    _patch_relations(monkeypatch, relation=True)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "shadow")
    calls = []

    def fake_check(**kw):
        calls.append(kw)
        return {"allow": False, "reason": "NOT_MEMBER"}

    monkeypatch.setattr(authz_pep, "check", fake_check)
    user = {"id": UID, "auth_type": "jwt"}
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    assert len(calls) == 1
    assert calls[0]["subject"] == f"grape:{UID}"
    assert calls[0]["scope"] == "org:scope-id/repo:empty-repo"


def test_relation_hit_shadow_observe_without_cache_config(monkeypatch):
    """未显式配置去重窗口/容量时不启用缓存（无来源默认值），每次观察。"""
    monkeypatch.setattr(deps, "_READ_SHADOW_TTL_S", None)
    monkeypatch.setattr(deps, "_READ_SHADOW_CACHE_MAX", None)
    deps._READ_SHADOW_CACHE.clear()
    _patch_relations(monkeypatch, relation=True)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "shadow")
    calls = []

    def fake_check(**kw):
        calls.append(kw)
        return {"allow": False, "reason": "NOT_MEMBER"}

    monkeypatch.setattr(authz_pep, "check", fake_check)
    user = {"id": UID, "auth_type": "jwt"}
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    assert len(calls) == 2


def test_relation_hit_shadow_unavailable_does_not_block(monkeypatch):
    _patch_relations(monkeypatch, relation=True)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "shadow")

    def down(**kw):
        raise authz_pep.AuthzUnavailable("down")

    monkeypatch.setattr(authz_pep, "check", down)
    deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", EMPTY_KEY)


def test_member_hit_allows_without_pdp(monkeypatch):
    _patch_relations(monkeypatch, member=True)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "off")

    def boom(**kw):
        raise AssertionError("成员命中不应调用 PDP")

    monkeypatch.setattr(authz_pep, "check", boom)
    deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)


def test_non_relation_authz_allow_and_deny(monkeypatch):
    _patch_relations(monkeypatch)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "enforce")
    seen = {}

    def allow(**kw):
        seen.update(kw)
        return {"allow": True, "reason": "ALLOW"}

    monkeypatch.setattr(authz_pep, "check", allow)
    deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    assert seen["capability"] == "repo.issue.read"

    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "NOT_MEMBER"})
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    _assert_http(exc, 403, "PERMISSION_DENIED")


def test_non_relation_shadow_deny_is_403_and_allow_is_200(monkeypatch):
    _patch_relations(monkeypatch)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "shadow")

    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "NOT_MEMBER"})
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    _assert_http(exc, 403, "PERMISSION_DENIED")

    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": True, "reason": "BINDING_ALLOW"})
    deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)


def test_non_relation_pdp_unavailable_is_503(monkeypatch):
    _patch_relations(monkeypatch)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "enforce")

    def down(**kw):
        raise authz_pep.AuthzUnavailable("down")

    monkeypatch.setattr(authz_pep, "check", down)
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    _assert_http(exc, 503, "AUTHZ_UNAVAILABLE")


def test_unresolved_scope_and_unhosted(monkeypatch):
    _patch_relations(monkeypatch)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "enforce")
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    _patch_scope(monkeypatch, scope="")
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    _assert_http(exc, 403, "REPO_SCOPE_UNRESOLVED")

    _patch_scope(monkeypatch)
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: False)
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    assert exc.value.status_code == 403
    assert exc.value.detail.get("code") == "unhosted"


def test_off_non_relation_is_403_without_pdp(monkeypatch):
    _patch_relations(monkeypatch)
    _patch_scope(monkeypatch)
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "off")

    def boom(**kw):
        raise AssertionError("off 模式不得调 PDP")

    monkeypatch.setattr(authz_pep, "check", boom)
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": UID, "auth_type": "jwt"}, "repo.issue.read", TEAM_KEY)
    _assert_http(exc, 403, "PERMISSION_DENIED")


def test_session_token_delegated_to_business_scope(monkeypatch):
    # 会话 token 的仓作用域属于业务层 session_repo_scope（会话仓 ∪ 关联仓 +
    # 历史空绑定兼容），auth 读守卫直接放行，不查关系/成员/PDP，也不跨仓拦截。
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("session_token 不应查关系")))
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("session_token 不应查成员")))
    user = {"id": UID, "auth_type": "session_token", "repo_key": EMPTY_KEY}
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    deps.guard_repo_read(user, "repo.issue.read", TEAM_KEY)
    deps.guard_repo_read({"id": UID, "auth_type": "session_token"}, "repo.issue.read", TEAM_KEY)


def test_takeover_delegated_to_business_scope(monkeypatch):
    # 接管 token（tko_）与 session_token 同等处理：auth 读守卫直接放行，
    # 不查关系/成员/PDP，也不在 auth 层跨仓拦截；同仓校验由业务层负责。
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("takeover 不应查关系")))
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("takeover 不应查成员")))
    monkeypatch.setattr(authz_pep, "mode", lambda: "enforce")
    monkeypatch.setattr(authz_pep, "authorize",
                        lambda **kw: (_ for _ in ()).throw(AssertionError("takeover 不应调 PDP")))
    user = {"id": UID, "auth_type": "takeover", "repo_key": EMPTY_KEY}
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    deps.guard_repo_read(user, "repo.issue.read", TEAM_KEY)
    deps.guard_repo_read({"id": UID, "auth_type": "takeover"}, "repo.issue.read", TEAM_KEY)


def test_takeover_token_allows_bound_repo_without_relation_lookup(monkeypatch):
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("takeover 不应查关系")))
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("takeover 不应查成员")))
    user = {"id": UID, "auth_type": "takeover", "repo_key": EMPTY_KEY}
    deps.guard_repo_read(user, "repo.issue.read", EMPTY_KEY)
    deps.guard_repo_read(user, "repo.issue.read", "rg_owner/empty-repo")
    deps.guard_repo_read(user, "repo.issue.read", "GITCODE:RG_OWNER/EMPTY-REPO")


def test_takeover_token_event_read_allows_only_bound_repo():
    from fastapi.testclient import TestClient
    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app

    def _override(user):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user

    try:
        _override({"id": UID, "auth_type": "takeover", "repo_key": EMPTY_KEY})
        client = TestClient(app)
        assert client.get("/api/events/rg_owner/empty-repo").status_code == 200
        assert client.get("/api/events/rg_owner/team-repo").status_code == 403
        _override({"id": UID, "auth_type": "takeover", "repo_key": ""})
        assert client.get("/api/events/rg_owner/empty-repo").status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user_or_api_key, None)


def test_api_key_only_authz_no_relation_lookup(monkeypatch):
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation",
                        lambda uid, rk: (_ for _ in ()).throw(AssertionError("api_key 不应查关系")))
    _patch_scope(monkeypatch)
    monkeypatch.setattr(authz_pep, "mode", lambda: "enforce")
    monkeypatch.setattr(authz_pep, "authorize", lambda **kw: (True, {"reason": "ALLOW"}))
    deps.guard_repo_read({"id": "7", "auth_type": "api_key", "api_token_id": "3"},
                         "repo.code.read", TEAM_KEY)

    monkeypatch.setattr(authz_pep, "authorize", lambda **kw: (False, {"reason": "DENY"}))
    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": "7", "auth_type": "api_key", "api_token_id": "3"},
                             "repo.code.read", TEAM_KEY)
    _assert_http(exc, 403, "PERMISSION_DENIED")

    with pytest.raises(HTTPException) as exc:
        deps.guard_repo_read({"id": "7", "auth_type": "api_key", "api_token_id": "3"},
                             "", TEAM_KEY)
    _assert_http(exc, 403, "API_KEY_CAPABILITY_REQUIRED")
