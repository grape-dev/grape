from __future__ import annotations

from src.domains.mgmt.user import hosting_repair as HR

from src.domains.mgmt.user import repo_ownership as O

import pytest


REPO_KEY = "gitcode:example-org/example-repo"
USER = {"id": "u-1", "username": "user-a"}


def _patch_override(monkeypatch, *, login="user-a", perm=None, probe_exc=None,
                    row_org="", org_ids=(), role="member", audit=None):
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
        lambda rk: {"org_id": row_org, "host_user_id": "u-2"})
    monkeypatch.setattr(
        "src.domains.mgmt.user.org_db.get_org_ids_by_repo_key",
        lambda rk: list(org_ids))
    monkeypatch.setattr(
        "src.domains.mgmt.user.org_db.get_member_role",
        lambda uid, oid: role)
    monkeypatch.setattr(
        "src.kernel.repo_key.parse_repo_key",
        lambda rk: ("gitcode", "example-org", "example-repo"))
    monkeypatch.setattr(
        "src.domains.runtime.public.get_platform_card", lambda provider: None)

    calls = {"login": 0, "perm": 0}

    def _with_token(user, provider, fn):
        if probe_exc is not None:
            raise probe_exc
        return fn("tok")

    monkeypatch.setattr(O, "with_oauth_token", _with_token)

    def _login(provider, token):
        calls["login"] += 1
        return login

    def _perm(provider, token, owner, repo, who):
        calls["perm"] += 1
        return perm

    from src.domains.mgmt.user import repo_manager as RM

    monkeypatch.setattr(RM, "vcs_user_login", _login)
    monkeypatch.setattr(RM, "vcs_user_permission", _perm)
    if audit is not None:
        monkeypatch.setattr(O, "log_audit", lambda *a, **k: audit.append((a, k)))
    return R, calls


def test_takeover_propagates_credential_error(monkeypatch):
    from fastapi import HTTPException

    R, _ = _patch_override(
        monkeypatch, probe_exc=HTTPException(status_code=401, detail="no cred"))
    with pytest.raises(HTTPException) as ei:
        R._repo_takeover_override(USER, REPO_KEY)
    assert ei.value.status_code == 401


def test_vcs_admin_can_take_over(monkeypatch):
    audit: list = []
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40}, audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 1
    assert audit and audit[0][0][0] == "repos_host_takeover"


def test_vcs_member_still_blocked(monkeypatch):
    R, _ = _patch_override(monkeypatch, perm={"is_maintainer": False, "role": "developer"})
    assert R._repo_takeover_override(USER, REPO_KEY) is False


def test_repo_owner_passes_without_permission_call(monkeypatch):
    R, calls = _patch_override(monkeypatch, login="example-org", perm=None)
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 0


def test_probe_failure_keeps_guard(monkeypatch):
    R, _ = _patch_override(monkeypatch, probe_exc=RuntimeError("upstream down"))
    assert R._repo_takeover_override(USER, REPO_KEY) is False


def test_no_cross_request_cache(monkeypatch):
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 2


def test_registered_org_admin_still_wins_first(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, row_org="org-1", role="admin", perm={"is_maintainer": False})
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["login"] == 0


def test_probe_separates_deny_from_unknown(monkeypatch):
    R, _ = _patch_override(monkeypatch, perm={"is_maintainer": False, "role": "developer"})
    deny = R._probe_vcs_maintainer(USER, "gitcode", "example-org", "example-repo")
    assert deny["state"] == R._VCS_DENY and deny["role"] == "developer"

    R2, _ = _patch_override(monkeypatch, perm=None)
    unknown = R2._probe_vcs_maintainer(USER, "gitcode", "example-org", "example-repo")
    assert unknown["state"] == R2._VCS_UNKNOWN

    R3, _ = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    passed = R3._probe_vcs_maintainer(USER, "gitcode", "example-org", "example-repo")
    assert passed["state"] == R3._VCS_PASS

def test_vcs_tier_is_scoped_out_of_credential_endpoints(monkeypatch):
    audit: list = []
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40}, audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY, allow_vcs_tier=False) is False
    assert calls["perm"] == 0
    assert audit == []


def test_repair_host_rejects_plain_member_takeover(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(mdb, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mdb, "get_managed_repo_owner_row_strict",
                        lambda rk: {"host_user_id": "999", "host_login": "other-user"})
    monkeypatch.setattr(R, "_repo_takeover_override", lambda *a, **k: False)

    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=USER)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_api_key_channel_is_not_platform_admin(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.is_worker_or_api_key", lambda u: True)
    monkeypatch.setattr(mdb, "get_host_user_id", lambda rk: "999")
    monkeypatch.setattr(mdb, "get_host_vcs_username", lambda rk: "other-user")
    monkeypatch.setattr(R, "_repo_takeover_override", lambda *a, **k: False)

    _tk_user = {"id": "1", "username": "agent-a", "auth_type": "tk"}
    with pytest.raises(HTTPException) as ei:
        R._require_repo_bot_token_owner(_tk_user, "gitcode:o/r", "配置")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "NOT_REPO_OWNER"


def test_platform_admin_flag_still_bypasses(monkeypatch):
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(mdb, "get_host_user_id", lambda rk: "999")
    monkeypatch.setattr(R, "_repo_takeover_override",
                        lambda *a, **k: pytest.fail("admin 不应触发归属探测"))
    assert R._require_repo_bot_token_owner(
        {"id": "1", "is_platform_admin": True}, "gitcode:o/r", "配置") is None


def test_registered_org_rows_block_the_vcs_tier(monkeypatch):
    audit: list = []
    R, calls = _patch_override(monkeypatch, row_org="org-a", role="member",
                               perm={"is_maintainer": True, "role": "admin", "access_level": 40},
                               audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["login"] == 0 and calls["perm"] == 0
    assert audit == []


def test_org_repo_key_row_alone_also_blocks(monkeypatch):
    audit: list = []
    R, calls = _patch_override(monkeypatch, row_org="", org_ids=["org-b"],
                               role="member",
                               perm={"is_maintainer": True, "role": "admin", "access_level": 40},
                               audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["perm"] == 0


def test_vcs_tier_can_be_switched_off(monkeypatch):
    audit: list = []
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40},
                               audit=audit)
    monkeypatch.setenv("GRAPE_REPO_TAKEOVER_VCS_TIER", "0")
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["perm"] == 0, "开关关闭后不应再打上游探测"
    assert audit == []


def test_vcs_tier_default_on(monkeypatch):
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    monkeypatch.delenv("GRAPE_REPO_TAKEOVER_VCS_TIER", raising=False)
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 1


def test_repair_host_allows_vcs_admin(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(mdb, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mdb, "get_managed_repo_owner_row_strict",
                        lambda rk: {"host_user_id": "999", "host_login": "other-user"})
    monkeypatch.setattr(R, "_repo_takeover_override", lambda *a, **k: True)
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda p: (_ for _ in ()).throw(RuntimeError("reached-upstream")))

    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=USER)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_repair_host_fails_closed_when_ownership_lookup_errors(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(mdb, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mdb, "get_managed_repo_owner_row_strict",
                        lambda rk: (_ for _ in ()).throw(RuntimeError("db locked")))
    monkeypatch.setattr(HR, "can_repair_hosting", lambda *a, **k: {
        "allowed": False, "allowed_actions": [], "retryable": True,
        "reason_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
        "required_action": "retry"})

    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=USER)
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"


@pytest.mark.parametrize("host_uid", ["0", "None", ""])
def test_repair_host_gates_registered_orphan_row(monkeypatch, host_uid):
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(mdb, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mdb, "get_managed_repo_owner_row_strict",
                        lambda rk: {"host_user_id": host_uid, "host_login": ""})
    monkeypatch.setattr(R, "_claim_allowed", lambda *a, **k: False)

    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=USER)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_CLAIM_FORBIDDEN"


def test_upstream_maintainer_cannot_take_over(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "maintain"})
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["perm"] == 1


@pytest.mark.parametrize("lvl,role,expect", [
    (40, "maintainer", False),
    (50, "", True),
    (60, "", True),
])
def test_access_level_threshold_is_admin_only(monkeypatch, lvl, role, expect):
    R, _ = _patch_override(monkeypatch, perm={
        "is_maintainer": True, "role": role, "access_level": lvl})
    assert R._repo_takeover_override(USER, REPO_KEY) is expect


@pytest.mark.parametrize("lvl,expect", [(40, False), (50, True)])
def test_claim_gate_access_level_threshold(monkeypatch, lvl, expect):
    R, _ = _patch_override(monkeypatch, perm={
        "is_maintainer": True, "role": "", "access_level": lvl})
    assert R._claim_allowed(USER, REPO_KEY) is expect
