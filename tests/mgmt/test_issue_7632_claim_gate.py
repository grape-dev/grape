"""Issue #7632 越权收口：无主仓的「认领」必须有上游权限。

收口前三条路都只要求「存在感」而不要求权限：

- ``POST /repos/host`` 对未登记仓**没有任何成员校验**——任意登录用户点一次托管，
  就能把别处仓库注册进平台并写入 ``host_user_id``；
- ``PUT /repos/{o}/{r}/bot-token`` 在 ``host_user_id`` 为空时直接放行——该仓任意
  成员（含只读协作者）都能塞一个长期 bot 令牌进来；
- ``POST /repos/{o}/{r}/repair-host`` 对未注册仓只自证「能读到仓」——公有仓对任何
  人都可读。

三条统一到 ``_claim_allowed``：平台管理员直接通过；其余必须是该仓上游
maintainer/admin/owner（与解除托管、接管修复共用 ``_probe_vcs_maintainer``）；
探测拿不到结论一律拒绝（fail-closed）。
"""
from __future__ import annotations

from src.domains.mgmt.user import repo_ownership as O

import pytest
from fastapi import HTTPException

from tests.mgmt.test_issue_7632_takeover_by_vcs_role import (
    REPO_KEY, USER, _patch_override)


# --- _claim_allowed ---------------------------------------------------------

def test_plain_member_cannot_claim(monkeypatch):
    """上游只有 developer：无主仓不能被认领。"""
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": False, "role": "developer"})
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 1


def test_repo_admin_can_claim(monkeypatch):
    """上游仓库管理员/组织所有者（admin）：可以认领。"""
    R, _ = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._claim_allowed(USER, REPO_KEY) is True


def test_repo_owner_can_claim_without_permission_call(monkeypatch):
    """本人就是仓库所有者：直接通过，不需要再查协作者权限。"""
    R, calls = _patch_override(monkeypatch, login="example-org")
    assert R._claim_allowed(USER, REPO_KEY) is True
    assert calls["perm"] == 0


def test_unknown_probe_never_allows_claim(monkeypatch):
    """上游读不出来（非凭据类）：不得被当成「有权限」。"""
    R, _ = _patch_override(monkeypatch, probe_exc=RuntimeError("upstream down"))
    assert R._claim_allowed(USER, REPO_KEY) is False


def test_credential_error_propagates_instead_of_false_claim(monkeypatch):
    """凭据失效优先于「没权限」（复审 CS2-05）。

    这里若返回 False，``/host`` 会抛 403 ``REPO_CLAIM_FORBIDDEN``「去申请管理员」，
    把真正的 401 ``reauth_required`` 盖掉——用户按提示去要权限，而实际要做的是
    重新授权。所以凭据类异常必须上抛。
    """
    R, _ = _patch_override(
        monkeypatch, probe_exc=HTTPException(status_code=401, detail="no cred"))
    with pytest.raises(HTTPException) as ei:
        R._claim_allowed(USER, REPO_KEY)
    assert ei.value.status_code == 401


def test_platform_admin_skips_probe(monkeypatch):
    """平台管理员不需要上游探测。"""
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


# --- 写长期凭据闸门：host_user_id 为空不再直接放行 ----------------------------

def _patch_bot_token_owner(monkeypatch, *, host_uid: str, perm) -> "object":
    R, calls = _patch_override(monkeypatch, perm=perm)
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda u, rk: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_host_user_id",
                        lambda rk: host_uid)
    return R, calls


def test_bot_token_blocked_for_plain_member_on_orphan_repo(monkeypatch):
    """无托管人的仓 + 上游 developer：写长期 bot 令牌必须 403。"""
    R, calls = _patch_bot_token_owner(
        monkeypatch, host_uid="", perm={"is_maintainer": False, "role": "developer"})
    with pytest.raises(HTTPException) as ei:
        R._require_repo_bot_token_owner(USER, REPO_KEY, "配置")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_CLAIM_FORBIDDEN"
    assert calls["perm"] == 1


def test_bot_token_allowed_for_repo_admin_on_orphan_repo(monkeypatch):
    """上游仓库管理员认领无主仓后可以写凭据（首次绑定的正常路径）。"""
    R, _ = _patch_bot_token_owner(
        monkeypatch, host_uid="0", perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    R._require_repo_bot_token_owner(USER, REPO_KEY, "配置")  # 不抛即通过


def test_bot_token_gate_untouched_when_host_is_someone_else(monkeypatch):
    """已有他人托管：仍走原 NOT_REPO_OWNER（认领闸门不参与）。"""
    R, calls = _patch_bot_token_owner(
        monkeypatch, host_uid="u-9", perm={"is_maintainer": False, "role": "developer"})
    with pytest.raises(HTTPException) as ei:
        R._require_repo_bot_token_owner(USER, REPO_KEY, "配置")
    assert ei.value.detail["error_code"] == "NOT_REPO_OWNER"
    assert calls["perm"] == 0

def test_org_admin_can_claim_orphan_repo(monkeypatch):
    """已登记归属的组织 owner/admin：无主仓可认领（不误伤组织代管路径）。"""
    R, calls = _patch_override(
        monkeypatch, row_org="org-1", org_ids=["org-1"], role="admin")
    assert R._claim_allowed(USER, REPO_KEY) is True
    assert calls["login"] == 0, "组织归属成立时不应再打上游探测"


def test_org_member_cannot_claim_orphan_repo(monkeypatch):
    """组织里的普通成员不算组织管理员；**有登记归属即拒绝，不回落上游探测**（CS5-16）。

    原实现只要 `_recorded_org_admin` 为假就掉到 `_probe_vcs_maintainer`，于是
    「org_id 指向某组织 + 调用者是该仓上游 maintainer」可以绕过组织边界——与接管的
    「①②有记录即 403、不探测」相反。现在两处共用 `_recorded_ownership`。
    """
    R, calls = _patch_override(
        monkeypatch, row_org="org-1", org_ids=["org-1"], role="member",
        perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 0, "有登记归属即拒绝，不得回退上游探测"


# --- P2：归属读失败必须与「没有这一行」区分 -----------------------------------

def _break_ownership_read(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
        lambda rk: (_ for _ in ()).throw(RuntimeError("db down")))


def test_claim_denied_when_ownership_read_fails(monkeypatch):
    """DB 读失败不得被当成「无托管人」放行认领。"""
    R, _ = _patch_override(monkeypatch)
    _break_ownership_read(monkeypatch)
    assert R._claim_allowed(USER, REPO_KEY) is False


def test_host_owner_conflict_read_failure_is_503(monkeypatch):
    """/host 的前置归属校验：读失败 → 503（retryable），不是放行。"""
    R, _ = _patch_override(monkeypatch)
    _break_ownership_read(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        R._host_owner_conflict(REPO_KEY, USER, "")
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"


def test_takeover_override_read_failure_denies(monkeypatch):
    """接管判定读失败 → 不接管（外层 except 已按不放行处理）。"""
    R, _ = _patch_override(monkeypatch,
                           perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    _break_ownership_read(monkeypatch)
    assert R._repo_takeover_override(USER, REPO_KEY) is False


def test_claim_respects_the_tier_switch(monkeypatch):
    """CS8-05：无主仓认领的第三档同样受 GRAPE_REPO_TAKEOVER_VCS_TIER 控制。

    开关文档承诺「关闭即只保留平台组织归属两档」，认领不能是例外——否则事故时
    按文档收权会留下一条未关闭的放行面。
    """
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    monkeypatch.setenv("GRAPE_REPO_TAKEOVER_VCS_TIER", "0")
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 0, "开关关闭时不应再打上游探测"
    monkeypatch.delenv("GRAPE_REPO_TAKEOVER_VCS_TIER", raising=False)
    assert R._claim_allowed(USER, REPO_KEY) is True


def test_pat_only_user_can_be_judged(monkeypatch):
    """只有 PAT（没有 OAuth 凭据）的合法仓主也要能被判定。

    复审可用性：探测只认 OAuth 时，这类账号一律 unknown → 403，等于把修复入口
    关在门外。`_probe_vcs_maintainer` 现在 OAuth 优先、PAT 兜底。
    """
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
    """拍板口径：接管/认领只认**仓库管理员或组织所有者**，普通 maintainer 不够。

    `maintain` 在上游本来无权管理 webhook，凭它拿走别人的托管行是越权。
    """
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "maintain"})
    assert R._claim_allowed(USER, REPO_KEY) is False
    assert calls["perm"] == 1
