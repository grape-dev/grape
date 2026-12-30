from __future__ import annotations

from src.domains.mgmt.user import repo_ownership as O

import pytest
from fastapi import HTTPException

from tests.mgmt.test_issue_7632_takeover_by_vcs_role import (
    REPO_KEY, USER, _patch_override)



def test_plain_member_cannot_claim(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": False, "role": "developer"})
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 1


def test_repo_admin_can_claim(monkeypatch):
    R, _ = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._claim_allowed(USER, REPO_KEY) is True


def test_repo_owner_can_claim_without_permission_call(monkeypatch):
    R, calls = _patch_override(monkeypatch, login="example-org")
    assert R._claim_allowed(USER, REPO_KEY) is True
    assert calls["perm"] == 0


def test_unknown_probe_never_allows_claim(monkeypatch):
    R, _ = _patch_override(monkeypatch, probe_exc=RuntimeError("upstream down"))
    assert R._claim_allowed(USER, REPO_KEY) is False


def test_credential_error_propagates_instead_of_false_claim(monkeypatch):
    R, _ = _patch_override(
        monkeypatch, probe_exc=HTTPException(status_code=401, detail="no cred"))
    with pytest.raises(HTTPException) as ei:
        R._claim_allowed(USER, REPO_KEY)
    assert ei.value.status_code == 401


def test_platform_admin_skips_probe(monkeypatch):
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": False, "role": "guest"})
    assert R._claim_allowed({**USER, "role": "admin"}, REPO_KEY) is True
    assert calls["login"] == 0 and calls["perm"] == 0


def test_claim_forbidden_is_actionable_403(monkeypatch):
    R, _ = _patch_override(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        R._raise_claim_forbidden(USER, REPO_KEY)
    assert ei.value.status_code == 403
    detail = ei.value.detail
    assert detail["error_code"] == "REPO_CLAIM_FORBIDDEN"
    assert "maintainer" in detail["message"] or "管理员" in detail["message"]



def _patch_bot_token_owner(monkeypatch, *, host_uid: str, perm) -> "object":
    R, calls = _patch_override(monkeypatch, perm=perm)
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda u, rk: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_host_user_id",
                        lambda rk: host_uid)
    return R, calls


def test_bot_token_blocked_for_plain_member_on_orphan_repo(monkeypatch):
    R, calls = _patch_bot_token_owner(
        monkeypatch, host_uid="", perm={"is_maintainer": False, "role": "developer"})
    with pytest.raises(HTTPException) as ei:
        R._require_repo_bot_token_owner(USER, REPO_KEY, "配置")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_CLAIM_FORBIDDEN"
    assert calls["perm"] == 1


def test_bot_token_allowed_for_repo_admin_on_orphan_repo(monkeypatch):
    R, _ = _patch_bot_token_owner(
        monkeypatch, host_uid="0", perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    R._require_repo_bot_token_owner(USER, REPO_KEY, "配置")


def test_bot_token_gate_untouched_when_host_is_someone_else(monkeypatch):
    R, calls = _patch_bot_token_owner(
        monkeypatch, host_uid="u-9", perm={"is_maintainer": False, "role": "developer"})
    with pytest.raises(HTTPException) as ei:
        R._require_repo_bot_token_owner(USER, REPO_KEY, "配置")
    assert ei.value.detail["error_code"] == "NOT_REPO_OWNER"
    assert calls["perm"] == 0

def test_org_admin_can_claim_orphan_repo(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, row_org="org-1", org_ids=["org-1"], role="admin")
    assert R._claim_allowed(USER, REPO_KEY) is True
    assert calls["login"] == 0, "组织归属成立时不应再打上游探测"


def test_org_member_cannot_claim_orphan_repo(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, row_org="org-1", org_ids=["org-1"], role="member",
        perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 0, "有登记归属即拒绝，不得回退上游探测"



def _break_ownership_read(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
        lambda rk: (_ for _ in ()).throw(RuntimeError("db down")))


def test_claim_denied_when_ownership_read_fails(monkeypatch):
    R, _ = _patch_override(monkeypatch)
    _break_ownership_read(monkeypatch)
    assert R._claim_allowed(USER, REPO_KEY) is False


def test_host_owner_conflict_read_failure_is_503(monkeypatch):
    R, _ = _patch_override(monkeypatch)
    _break_ownership_read(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        R._host_owner_conflict(REPO_KEY, USER, "")
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"


def test_takeover_override_read_failure_denies(monkeypatch):
    R, _ = _patch_override(monkeypatch,
                           perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    _break_ownership_read(monkeypatch)
    assert R._repo_takeover_override(USER, REPO_KEY) is False


def test_claim_respects_the_tier_switch(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    monkeypatch.setenv("GRAPE_REPO_TAKEOVER_VCS_TIER", "0")
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 0, "开关关闭时不应再打上游探测"
    monkeypatch.delenv("GRAPE_REPO_TAKEOVER_VCS_TIER", raising=False)
    assert R._claim_allowed(USER, REPO_KEY) is True


def test_pat_only_user_can_be_judged(monkeypatch):
    R, _ = _patch_override(monkeypatch,
                           perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    monkeypatch.setattr(
        O, "with_oauth_token",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no oauth")))
    monkeypatch.setattr(O, "get_user_token_for", lambda *a, **k: "pat-tok")
    from src.domains.mgmt.user import repo_manager as RM

    used = []

    def _login(provider, token):
        used.append(token)
        return "user-a"

    monkeypatch.setattr(RM, "vcs_user_login", _login)
    monkeypatch.setattr(RM, "vcs_user_permission",
                        lambda p, t, o, r, w: {"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._claim_allowed(USER, REPO_KEY) is True
    assert "pat-tok" in used, "OAuth 不可用时应回落到用户 PAT"


def test_upstream_maintainer_is_not_enough(monkeypatch):
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "maintain"})
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 1
