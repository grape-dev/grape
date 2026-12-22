"""Issue #7632：接管死锁 —— VCS 权限即归属事实（三态探测）。

事故形态：VCS 组织命名空间下的仓在平台 ``organization`` 表里没有对应行，托管行
``org_id`` 也为空。于是「原托管账号只有 Developer 级权限、上游要求 Maintainer 才能管
hooks 所以修不了」+「同仓其他管理员点托管/修复被当外人挡成 403」形成死锁。

本组用例锁定 override 的第三档：前两档归属记录都不存在时，调用者在该仓 VCS 侧是
**仓库管理员或组织所有者**（GitHub ``role in (admin, owner)``；GitCode/Gitee/GitLab
``access_level >= 50``——40 的维护者不算；共用 ``_probe_vcs_maintainer`` 实现）即可接管；探测无法判定（无令牌 / 上游不可达 / 限流）一律保持 403，
且刻意不缓存任何权限结论（避免权限收回后仍放行）。
"""
from __future__ import annotations

from src.domains.mgmt.user import repo_ownership as O

import pytest


REPO_KEY = "gitcode:example-org/example-repo"
USER = {"id": "u-1", "username": "user-a"}


def _patch_override(monkeypatch, *, login="user-a", perm=None, probe_exc=None,
                    row_org="", org_ids=(), role="member", audit=None):
    """把 override 的三档依赖压到最小：DB 归属查询 + VCS 三态探测。"""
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
    """接管路径的令牌失效必须是 401 reauth，不是 403「先解除托管」（复审第 31 轮）。

    ``_repo_takeover_override`` 原来只看 ``state != pass`` 就 return False，于是 OAuth
    过期被翻成 ``/host`` 的 403 REPO_HOSTED_BY_OTHER、``/repair-host`` 的同款 403——
    文案让用户去「先解除托管」，而真正要做的是重新授权。凭据类异常必须上抛。
    """
    from fastapi import HTTPException

    R, _ = _patch_override(
        monkeypatch, probe_exc=HTTPException(status_code=401, detail="no cred"))
    with pytest.raises(HTTPException) as ei:
        R._repo_takeover_override(USER, REPO_KEY)
    assert ei.value.status_code == 401


def test_vcs_admin_can_take_over(monkeypatch):
    """该仓 admin/owner 应能接管修复（maintainer 不够），并落一条接管审计。"""
    audit: list = []
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40}, audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 1
    assert audit and audit[0][0][0] == "repos_host_takeover"


def test_vcs_member_still_blocked(monkeypatch):
    """普通成员（管不了 hooks）仍然 403。"""
    R, _ = _patch_override(monkeypatch, perm={"is_maintainer": False, "role": "developer"})
    assert R._repo_takeover_override(USER, REPO_KEY) is False


def test_repo_owner_passes_without_permission_call(monkeypatch):
    """仓库所有者天然通过，不额外打权限接口。"""
    R, calls = _patch_override(monkeypatch, login="example-org", perm=None)
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 0


def test_probe_failure_keeps_guard(monkeypatch):
    """上游不可达（非凭据类）→ 不是归属证据，保持 403（绝不放行）。

    凭据失效不在此列：那种情况必须上抛 401，见
    ``test_takeover_propagates_credential_error``。
    """
    R, _ = _patch_override(monkeypatch, probe_exc=RuntimeError("upstream down"))
    assert R._repo_takeover_override(USER, REPO_KEY) is False


def test_no_cross_request_cache(monkeypatch):
    """刻意不缓存权限结论：两次判定各探测一次（避免权限收回后仍放行）。"""
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 2


def test_registered_org_admin_still_wins_first(monkeypatch):
    """①②有登记归属时走组织判定，不触发 VCS 探测（既有行为不回归）。"""
    R, calls = _patch_override(
        monkeypatch, row_org="org-1", role="admin", perm={"is_maintainer": False})
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["login"] == 0


def test_probe_separates_deny_from_unknown(monkeypatch):
    """三态：确定性拒绝 ≠ 无法判定（CS3-02）。"""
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
    """第三档只服务「接管/修复托管」：写长期凭据的接口（bot-token /
    rebuild-webhook / generate-webhook-secret）用 allow_vcs_tier=False，
    即使调用者是该仓 maintainer 也不能接管。"""
    audit: list = []
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40}, audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY, allow_vcs_tier=False) is False
    assert calls["perm"] == 0
    assert audit == []


def test_repair_host_rejects_plain_member_takeover(monkeypatch):
    """修复托管会改写/清零 host_user_id：他人托管行上的普通成员修复即夺权，
    必须在入口被 REPO_HOSTED_BY_OTHER 拦住（与 /host 同口径）。"""
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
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
    """tk_ 会话令牌 / api_key 不是管理员身份：拿它给他人托管的仓写 bot token 必须 403
    （旧口径把通道身份当管理员，等于任意 API Key 可换长期凭据）。"""
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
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
    """真平台管理员（is_platform_admin）仍可越过归属，口径不能被误伤。"""
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(mdb, "get_host_user_id", lambda rk: "999")
    monkeypatch.setattr(R, "_repo_takeover_override",
                        lambda *a, **k: pytest.fail("admin 不应触发归属探测"))
    assert R._require_repo_bot_token_owner(
        {"id": "1", "is_platform_admin": True}, "gitcode:o/r", "配置") is None


def test_registered_org_rows_block_the_vcs_tier(monkeypatch):
    """①②已登记归属（org_id / org_repo_key）但调用者不是该组织 owner/admin：
    直接拒绝，**不触发上游探测**——否则该仓 VCS 管理员会绕过组织边界放行，
    与「跨组织不放宽」相反（#7661 验收第 4 条）。"""
    audit: list = []
    R, calls = _patch_override(monkeypatch, row_org="org-a", role="member",
                               perm={"is_maintainer": True, "role": "admin", "access_level": 40},
                               audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["login"] == 0 and calls["perm"] == 0
    assert audit == []


def test_org_repo_key_row_alone_also_blocks(monkeypatch):
    """只有 organization.org_repo_key（托管行 org_id 为空）同样算「已登记归属」。"""
    audit: list = []
    R, calls = _patch_override(monkeypatch, row_org="", org_ids=["org-b"],
                               role="member",
                               perm={"is_maintainer": True, "role": "admin", "access_level": 40},
                               audit=audit)
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["perm"] == 0


def test_vcs_tier_can_be_switched_off(monkeypatch):
    """架构守护 F1 的回退手段：GRAPE_REPO_TAKEOVER_VCS_TIER=0 时第三档整档失效，
    只保留①②，不需要改代码或发版就能把授权模型收回到平台组织角色。"""
    audit: list = []
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40},
                               audit=audit)
    monkeypatch.setenv("GRAPE_REPO_TAKEOVER_VCS_TIER", "0")
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["perm"] == 0, "开关关闭后不应再打上游探测"
    assert audit == []


def test_vcs_tier_default_on(monkeypatch):
    """默认开启（未设环境变量）：生产靠它解死锁，不能被误默认关掉。"""
    R, calls = _patch_override(monkeypatch, perm={"is_maintainer": True, "role": "admin", "access_level": 40})
    monkeypatch.delenv("GRAPE_REPO_TAKEOVER_VCS_TIER", raising=False)
    assert R._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 1


def test_repair_host_allows_vcs_admin(monkeypatch):
    """设置页一键修复在 rebuild/rehost 403 后降级到 /repair-host：
    该仓 VCS 管理员（admin/owner）必须能通过归属闸门（不抛 REPO_HOSTED_BY_OTHER）。"""
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(mdb, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mdb, "get_managed_repo_owner_row_strict",
                        lambda rk: {"host_user_id": "999", "host_login": "other-user"})
    monkeypatch.setattr(R, "_repo_takeover_override", lambda *a, **k: True)
    # 过了归属闸门后必然进入上游流程：让后续首个依赖直接抛，证明闸门已放行。
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda p: (_ for _ in ()).throw(RuntimeError("reached-upstream")))

    with pytest.raises(RuntimeError) as ei:
        R.repair_host("o", "r", provider="gitcode", user=USER)
    assert "reached-upstream" in str(ei.value)


def test_repair_host_fails_closed_when_ownership_lookup_errors(monkeypatch):
    """CS3-02：归属反查异常不能 fail-open —— 返回 503 而不是放行。"""
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(mdb, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mdb, "get_managed_repo_owner_row_strict",
                        lambda rk: (_ for _ in ()).throw(RuntimeError("db locked")))

    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=USER)
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"


@pytest.mark.parametrize("host_uid", ["0", "None", ""])
def test_repair_host_gates_registered_orphan_row(monkeypatch, host_uid):
    """CS3-08：已注册但 host_user_id 为 0/None/空的行同样要过认领闸门。

    复审指出原实现把认领闸门只写在「未注册仓」的 except 分支里：已注册行
    （历史路径 A）走完 check_repo_access 后，归属守卫因 `_row_uid not in ("0","None")`
    不成立而被跳过，于是 repair 会把 host_user_id 写成调用者。
    """
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mdb
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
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
    """拍板口径：接管同样只认仓库管理员/组织所有者，普通 maintainer 不够。"""
    R, calls = _patch_override(
        monkeypatch, perm={"is_maintainer": True, "role": "maintain"})
    assert R._repo_takeover_override(USER, REPO_KEY) is False
    assert calls["perm"] == 1


@pytest.mark.parametrize("lvl,role,expect", [
    (40, "maintainer", False),   # GitCode/Gitee/GitLab 维护者——不是管理员
    (50, "", True),              # 管理员/所有者
    (60, "", True),
])
def test_access_level_threshold_is_admin_only(monkeypatch, lvl, role, expect):
    """复审 F1：接管阈值必须是管理员（>=50），40 的维护者一律不放行。

    枚举单一来源 repo_manager._check_collaborator_admin：30 开发者 / 40 维护者 /
    >=50 管理员。此前用 `>=40` 等于把普通 maintainer 当管理员，与文档口径矛盾。
    """
    R, _ = _patch_override(monkeypatch, perm={
        "is_maintainer": True, "role": role, "access_level": lvl})
    assert R._repo_takeover_override(USER, REPO_KEY) is expect


@pytest.mark.parametrize("lvl,expect", [(40, False), (50, True)])
def test_claim_gate_access_level_threshold(monkeypatch, lvl, expect):
    """同一阈值在认领闸门（/host、repair-host、写长期凭据）上一致。"""
    R, _ = _patch_override(monkeypatch, perm={
        "is_maintainer": True, "role": "", "access_level": lvl})
    assert R._claim_allowed(USER, REPO_KEY) is expect
