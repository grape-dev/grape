"""仓库归属/接管/无主仓认领与托管失败状态映射（Issue #7632 子域）。

Issue #7632 把这套权限与归属判定从 "mgmt/routes/repos.py" 里拆出来（架构复审 A8）：
路由只做编排，规则与被共用的事实读取集中在本模块，避免接管阈值/认领条件继续长在
一个七千行的路由文件里。

本模块的职责边界：

- "VCS 侧权限三态探测"：``_probe_vcs_maintainer``（OAuth 优先、用户 PAT 兜底、
  不跨请求缓存、全程结构化日志）；
- "已登记归属的唯一读取实现"：``_recorded_ownership``（读失败 = 不可判定）；
- "接管与认领两条入口共用同一套三档规则"：``_repo_takeover_override`` /
  ``_claim_allowed``（①②档是 DB 已记录归属，③档是上游 VCS 事实，受运维开关控制）；
- "托管失败体 → HTTP 状态"：``_host_failure_status`` / ``_raise_host_failure``，
  与错误码到权限类的归集 ``_HOST_PERMISSION_CODES``。

路由层仍以同名符号导入使用；logger 名沿用路由模块，保证现网日志过滤与既有采集
口径不变。
"""
import logging
import os

from fastapi import HTTPException

from src.api.deps import get_user_token_for
from src.api.oauth_token import _is_token_error, raise_reauth_required, with_oauth_token
from src.domains.mgmt.auth.audit import log_audit

#: 沿用路由模块的 logger 名：日志采集/过滤按 component 判定，拆分不改变现网口径。
log = logging.getLogger("src.domains.mgmt.routes.repos")


#: VCS 侧权限探测的三态（与解除托管闸门同口径，Issue #7632 A9/CS1-14）。
_VCS_PASS = "pass"
_VCS_DENY = "deny"
_VCS_UNKNOWN = "unknown"


def _probe_vcs_maintainer(user: dict, provider: str, owner: str,
                          repo_name: str, *, require_admin: bool = False) -> dict:
    """VCS 侧 maintainer 三态探测——归属接管与无主仓认领共用同一实现与阈值。

    返回 ``{"state": pass|deny|unknown, "role": str, "reason": str,
    "provider_name": str, "exc": HTTPException|None}``：

    - ``pass``：调用者对该仓达到阈值——``require_admin=False`` 时是 maintainer/admin，
      ``require_admin=True`` 时只认仓库管理员/组织所有者（admin/owner）；或就是仓库所有者；
    - ``deny``：拿到**确定性**权限响应但低于阈值；

    **阈值分两档**（复审拍板）：``require_admin=False``（解除托管等既有路径）按
    maintainer 及以上；``require_admin=True``（接管他人托管行 / 认领无主仓）只认
    **仓库管理员或组织所有者**（GitHub ``role in (admin, owner)``；GitCode/Gitee/GitLab
    ``access_level >= 50``——40 是维护者，不够）。
    普通 ``maintain`` 不够——它在上游本来就没有管理 webhook 的权限，也就不该凭它拿走
    别人的托管行。
    - ``unknown``：无法判定（无令牌 / 无身份 / 限流 / 上游失败）。调用方决定把它翻成
      403 还是 429/502，差异只在异常语义，不在阈值。

    **令牌来源：OAuth 优先、用户 PAT 兜底**（复审可用性）：只用 OAuth 会让「绑了 PAT
    但没走 OAuth」的合法仓主被判 unknown → 403，等于把修复入口关在门外。PAT 同样能
    通过 ``/user`` + 协作者权限接口证明身份，故作为第二候选；两个令牌都不给出结论才
    是 unknown。限流时不再换令牌重试（换令牌打同一上游只会更糟）。

    刻意**不做跨请求缓存**：托管/修复是低频人工动作，每次探测一次即可；而缓存窗口
    本身会造成「权限收回后仍放行」的陈旧授权（A9/B2），任何 TTL 取值都需要权限变更
    频率的实测支撑，当前没有。代价是每次点击多一次上游读请求（有既有速率保护）。

    探测全程写结构化日志（provider/owner/repo/user_id/state/role/reason/source，
    不含 token），接管争议与事故复盘时能证明「当时上游到底返回了什么」（C2）。
    """
    from src.domains.mgmt.user.repo_manager import (
        _RateLimitedError, vcs_user_login, vcs_user_permission)
    from src.domains.runtime.public import get_platform_card

    _pc = get_platform_card(provider)
    _pname = ((_pc.name if _pc is not None else "") or provider or "")
    _uid = str((user or {}).get("id") or "")

    def _attempt(token: str) -> dict:
        res = {"state": _VCS_UNKNOWN, "role": "", "reason": "", "exc": None}
        try:
            _login = vcs_user_login(provider, token)
        except _RateLimitedError:
            res["reason"] = "rate_limited"
            return res
        except HTTPException as _he:
            res["reason"] = ("no_credential" if _he.status_code in (401, 403)
                             else "upstream_error")
            res["exc"] = _he
            return res
        except Exception as _e:  # noqa: BLE001 - 探测失败不是权限结论
            if _is_token_error(_e):
                # 复审 CS3-02：凭据失效不能吞成 unknown——交给 with_oauth_token 的
                # 刷新链处理，刷新也失败时它抛出 401 reauth_required。
                raise
            res["reason"] = "upstream_error"
            log.debug(f"vcs maintainer probe: login failed ({provider}): {_e}")
            return res
        if not _login:
            res["reason"] = "no_identity"
            return res
        if _login == owner:
            # 仓库所有者天然通过（与解除托管闸门同口径）。
            res["state"], res["role"] = _VCS_PASS, "owner"
            return res
        try:
            _perm = vcs_user_permission(provider, token, owner, repo_name, _login)
        except _RateLimitedError:
            res["reason"] = "rate_limited"
            return res
        except HTTPException as _he:
            res["reason"] = ("no_credential" if _he.status_code in (401, 403)
                             else "upstream_error")
            res["exc"] = _he
            return res
        except Exception as _e:  # noqa: BLE001
            if _is_token_error(_e):
                raise  # 同上：交给刷新链，不把 401 折成「无法判定」
            res["reason"] = "upstream_error"
            log.debug(f"vcs maintainer probe: permission failed ({provider}): {_e}")
            return res
        if not _perm:
            res["reason"] = "no_permission_data"
            return res
        res["role"] = str(_perm.get("role") or "")
        _role = res["role"].lower()
        try:
            _lvl = int(_perm.get("access_level") or 0)
        except (TypeError, ValueError):
            _lvl = 0
        # 拍板口径「仓库管理员或组织所有者」：40 在上游是**维护者**（GitCode/Gitee/
        # GitLab 枚举见 repo_manager._check_collaborator_admin：30 开发者 / 40 维护者 /
        # >=50 管理员），拿它当管理员等于把普通 maintainer 放进来，与文档口径矛盾
        # （架构复审 F1）。GitHub 走 role，admin/owner 才是管理员。宁可少放不可错放。
        _is_admin = _role in ("admin", "owner") or _lvl >= 50
        _ok = _is_admin if require_admin else bool(_perm.get("is_maintainer"))
        res["state"] = _VCS_PASS if _ok else _VCS_DENY
        return res

    # 候选令牌：OAuth（平台登录身份）→ 用户 PAT（只有令牌的用户也能被判定）。
    #
    # 复审 CS3-02：OAuth 分支必须把**上游调用本身**放进 with_oauth_token，401 才会
    # 走刷新链；刷新失败时它抛 401 reauth_required，这里原样存进 ``exc`` 交上层透传。
    # 此前只是借它取 token、之后自己调上游，于是过期令牌被 ``except Exception`` 吞成
    # unknown，``/api/repos/remove`` 等入口把「令牌失效」报成 502「无法获取身份」。
    out = {"state": _VCS_UNKNOWN, "role": "", "reason": "no_credential",
           "provider_name": _pname, "exc": None}
    _source = "-"
    _tokens: list[tuple[str, str]] = []

    def _log_probe() -> None:
        log.info(
            "vcs.maintainer.probe provider=%s owner=%s repo=%s user_id=%s "
            "state=%s role=%s reason=%s source=%s",
            provider or "-", owner or "-", repo_name or "-", _uid or "-",
            out["state"], out["role"] or "-", out["reason"] or "-", _source)

    try:
        _r = with_oauth_token(user, provider, _attempt)
    except _RateLimitedError:
        out["reason"] = "rate_limited"
        _log_probe()
        return out
    except HTTPException as _he:
        # 401 reauth_required / 403 凭据类：**不**换 PAT 顶替——PAT 属于另一个身份，
        # 拿它放行等于用别人的权限替这次操作背书。凭据问题就该让用户去重授权。
        out["exc"] = _he
        out["reason"] = ("no_credential" if _he.status_code in (401, 403)
                         else "upstream_error")
        out["provider_name"] = _pname
        _log_probe()
        return out
    except Exception as _e:  # noqa: BLE001 - 没有 OAuth 凭据不是错误，继续试 PAT
        log.debug(f"vcs maintainer probe: oauth token unavailable ({provider}): {_e}")
    else:
        if _r:
            out.update({k: v for k, v in _r.items()})
            out["provider_name"] = _pname
            _source = "oauth"
            # deny/pass 是确定性结论，直接采信；unknown 再换 PAT 试一次。
            if out["state"] != _VCS_UNKNOWN or out["reason"] == "rate_limited":
                _log_probe()
                return out

    try:
        _pat = get_user_token_for(str((user or {}).get("username") or ""),
                                  user_id=_uid, provider=provider)
        if _pat:
            _tokens.append(("pat", str(_pat)))
    except Exception as _e:  # noqa: BLE001
        log.debug(f"vcs maintainer probe: pat unavailable ({provider}): {_e}")

    for _src, _tok in _tokens:
        try:
            _r = _attempt(_tok)
        except Exception as _e:  # noqa: BLE001 - 只有 token 失效会走到这里（其它已在 _attempt 内定级）
            if not _is_token_error(_e):
                raise
            # PAT 不在 with_oauth_token 里，刷新链管不到它。这里给与 OAuth 分支
            # 同形的出口：401 reauth 存进 exc 交上层透传，而不是裸异常变 5xx。
            try:
                raise_reauth_required(provider)
            except HTTPException as _he:
                out.update({"state": _VCS_UNKNOWN, "role": "", "reason": "no_credential",
                            "provider_name": _pname, "exc": _he})
                _source = _src
                break
        out.update({k: v for k, v in _r.items()})
        out["provider_name"] = _pname
        _source = _src
        # deny/pass 是确定性结论，直接采信；unknown 换下一个令牌再试。
        if _r["state"] != _VCS_UNKNOWN or _r["reason"] == "rate_limited":
            break
    _log_probe()
    return out


_VCS_TIER_OFF_VALUES = frozenset({"0", "false", "no", "off"})


def _vcs_tier_enabled() -> bool:
    """架构守护 F1 的运维开关：第三档（上游 VCS 角色即接管依据）默认开启。

    生产靠它解开「组织命名空间仓在平台没有 organization 行」的死锁；把
    ``GRAPE_REPO_TAKEOVER_VCS_TIER=0`` 即可整档收回，只保留①②（平台组织角色），
    不需要为回退改代码或发版。开关状态随接管审计落库，便于确认线上用的是哪一档。
    """
    return str(os.environ.get("GRAPE_REPO_TAKEOVER_VCS_TIER", "1")).strip().lower() \
        not in _VCS_TIER_OFF_VALUES


def _parse_repo_key_for_probe(repo_key: str) -> "tuple[str, str, str]":
    """``repo_key`` → ``(provider, owner, repo)``；解析不出 owner/repo 时返回空串。"""
    from src.kernel.repo_key import parse_repo_key

    try:
        provider, owner, repo = parse_repo_key(str(repo_key or ""))
    except Exception as _e:  # noqa: BLE001 - 解析失败按「无证据」处理
        log.debug(f"repo_key parse failed ({repo_key}): {_e}")
        return "", "", ""
    return provider or "", owner or "", repo or ""


def _audit_repo_takeover(repo_key: str, row: dict, new_uid: str, *,
                         tier: str, vcs_role: str = "",
                         vcs_tier_enabled: bool | None = None) -> None:
    """归属接管放行的审计（Issue #7632：静默夺权必须可归因）。

    记录「谁把哪一行从谁手里接管、依据第几档、探测到的 VCS 角色」，不含任何令牌。
    与原托管人的 ``host-request``（反向通知）互补：那条是「请人处理」，这条是「已经换人」。
    ``vcs_tier_enabled`` 只在第三档落（记录当时运维开关状态，便于确认线上生效的档位）。
    """
    try:
        _detail = {
            "repo_key": repo_key, "tier": tier,
            "old_host_user_id": str(row.get("host_user_id") or ""),
            "new_host_user_id": new_uid, "vcs_role": vcs_role or "",
        }
        if vcs_tier_enabled is not None:
            _detail["vcs_tier_enabled"] = bool(vcs_tier_enabled)
        log_audit("repos_host_takeover", detail=_detail)
    except Exception as _ae:  # noqa: BLE001 - 审计失败不改判定
        log.warning(f"repo takeover audit failed ({repo_key}): {_ae}")


def _audit_probe_backfill(repo_key: str, provider: str, hook_id: int) -> None:
    """探活自愈回填的审计（Issue #7632 验收 2）：谁也没点，id 被改写了就必须可归因。"""
    try:
        log_audit("repos_webhook_backfill", detail={
            "repo_key": repo_key, "provider": provider, "hook_id": int(hook_id or 0),
            "source": "probe", "secret": "kept",
        })
    except Exception as _ae:  # noqa: BLE001 - 审计失败不改判定
        log.warning(f"probe backfill audit failed ({repo_key}): {_ae}")


def _recorded_ownership(user: dict, repo_key: str) -> dict:
    """已登记归属事实的**唯一**读取实现（接管①②档与无主仓认领共用）。

    返回 ``{"ok", "row", "uid", "cands", "lookup_failed", "is_org_admin"}``：

    - ``ok=False``：托管行读失败 → 归属不可判定，调用方必须 fail-closed；
    - ``cands`` 非空：该仓已有登记的组织归属（托管行 ``org_id`` 或
      ``organization.org_repo_key`` 反查）；
    - ``lookup_failed``：组织载体仓反查异常 —— 同样是「有归属但说不清」，不是「无归属」；
    - ``is_org_admin``：调用者就是这些组织之一的 owner/admin。

    复审 CS5-16：接管与认领先前各写一份判定，于是认领在「有组织记录但不是管理员」时
    会掉回上游探测，把「已登记归属不能被上游角色绕过」这条规则绕开。现在规则只有
    这一份，两处共用。
    """
    out = {"ok": True, "row": {}, "uid": str((user or {}).get("id") or ""),
           "cands": [], "lookup_failed": False, "is_org_admin": False}
    try:
        from src.domains.mgmt.user.db import get_managed_repo_owner_row_strict
        out["row"] = get_managed_repo_owner_row_strict(repo_key) or {}
    except Exception as _e:  # noqa: BLE001 - 读失败 = 不可判定（P2）
        log.warning(f"recorded ownership: row lookup failed ({repo_key}): {_e}")
        out["ok"] = False
        return out
    if not out["uid"]:
        # 调用者没有可用 id（装配/系统路径）：无从判定归属，也不该拿"无候选"去触发
        # 上游探测（复审 CS3-08）。标成不可判定，调用方按 fail-closed 处理。
        out["ok"] = False
        return out
    from src.domains.mgmt.user.org_db import get_member_role, get_org_ids_by_repo_key

    _row_org = str(out["row"].get("org_id") or "").strip()
    if _row_org:
        out["cands"].append(_row_org)
    # 组织载体仓反查：保住 org_provision 的归属回收→重托管路径，同时不会把「任意组织
    # 管理员」放进来。反查异常 ≠ 确认无归属（CS3-02）——按「有归属但说不清」处理。
    try:
        out["cands"].extend(get_org_ids_by_repo_key(repo_key))
    except Exception as _e:  # noqa: BLE001
        out["lookup_failed"] = True
        log.warning(f"recorded ownership: org_repo_key lookup failed ({repo_key}): {_e}")
    for _oid in out["cands"]:
        try:
            if get_member_role(out["uid"], _oid) in ("owner", "admin"):
                out["is_org_admin"] = True
                break
        except Exception as _e:  # noqa: BLE001 - 单个组织查不到不影响其它候选
            log.debug(f"recorded ownership: member role failed ({_oid}): {_e}")
    return out


def _repo_takeover_override(user: dict, repo_key: str, *,
                            allow_vcs_tier: bool = True) -> bool:
    """Issue #7632：托管行归属与他人时，谁还能接管/修复。

    口径（三档，前两档是 DB 已记录的归属，第三档是 VCS 事实）：

    ① 托管行 ``org_id`` 非空 → 该组织 ``owner``/``admin`` 放行；
    ② ``organization.org_repo_key`` 指向本仓（组织创建时登记的载体仓）→ 同上；
    ③ 前两条**都没有任何记录**时，调用者在该仓 VCS 侧是 ``admin``/``owner``(
       GitHub 看 role，GitCode/Gitee 看 access_level>=50）→ 放行；普通 maintainer 不够。

    第三档是 Issue #7632 事故形态的解药：组织命名空间下的仓（owner 是 VCS 组织）在平台
    ``organization`` 表里没有对应行，①② 永远不成立，于是「原托管账号只有 Developer 权限
    修不了 + 同仓管理员被当外人」形成死锁。VCS 侧仓库管理员/组织所有者本来就能管 hooks、也能
    解除托管，所以拿它作接管依据与既有闸门同口径（``_probe_vcs_maintainer``）。

    **作用域限制**（安全评审）：③ 只对「接管/修复托管」生效，由调用方用
    ``allow_vcs_tier=False`` 关掉。关掉的只是**第三档**：①②（已登记归属的组织
    owner/admin）照常放行——它们是 DB 已记录的归属事实，不属于上游探测。所以写长期
    凭据的接口（``bot-token`` / ``rebuild-webhook`` / ``generate-webhook-secret``）的完整
    口径是「原托管人 / 已登记组织的 owner-admin / 平台管理员」，只是不再接受「该仓 VCS
    管理员」（CS2-05：注释与实现对齐）。

    普通成员、跨组织 403；请求体自报的 ``org_id`` 不参与判定（不是归属证据）。
    每次放行都落 ``repos_host_takeover`` 审计（旧/新托管人 + 依据档位 + vcs_role）。
    """
    try:
        rec = _recorded_ownership(user, repo_key)
        if not rec["ok"]:
            return False
        if rec["is_org_admin"]:
            _audit_repo_takeover(repo_key, rec["row"], rec["uid"], tier="org_admin")
            return True
        # ①②**已登记归属**但不是该组织 owner/admin → 直接拒绝，不退回上游探测
        # （#7661 验收第 4 条）。反查失败同样按「归属存在但不可判定」处理（CS3-02）：
        # 不知道有没有归属时，上游角色不能顶替组织边界。
        if rec["cands"] or rec["lookup_failed"]:
            return False
        if not allow_vcs_tier or not _vcs_tier_enabled():
            return False
        # ①②都没有任何记录（VCS 组织命名空间下的仓在平台里没有 organization 行，
        # 这是 Issue #7632 的常态而不是例外）：退回 VCS 事实判定。
        _probe = _probe_vcs_maintainer(
            user, *_parse_repo_key_for_probe(repo_key), require_admin=True)
        if _probe.get("exc") is not None:
            # 复审第 31 轮：与 _claim_allowed 同口径。判定 state 之前先看凭据异常——
            # 否则 OAuth 过期被翻成 403 REPO_HOSTED_BY_OTHER「先解除托管」，
            # 而用户真正要做的是重新授权（/host 接管与 /repair-host 都走这里）。
            raise _probe["exc"]
        if _probe["state"] != _VCS_PASS:
            return False
        _audit_repo_takeover(repo_key, rec["row"], rec["uid"], tier="vcs_maintainer",
                             vcs_role=_probe["role"] or "",
                             vcs_tier_enabled=True)
        return True
    except HTTPException:
        # 凭据/上游状态类异常原样上抛：吞掉会让调用方把 401 当成「没权限」403。
        raise
    except Exception as e:  # noqa: BLE001 - 判定失败按不放行处理（保持守卫）
        log.warning(f"org admin override check failed ({repo_key}): {e}")
        return False


def _claim_allowed(user: dict, repo_key: str) -> bool:
    """无主仓认领资格（Issue #7632 越权收口）。

    此前「没有托管人 / 没登记过」的仓是谁都能认领的：

    - ``/host`` 不校验调用者与该仓的关系，任意登录用户点一次托管就能把别处的仓
      注册进平台并写入托管人；
    - 写 bot token 的闸门在 ``host_user_id`` 为空时直接放行，于是该仓任意成员
      （含只读协作者）都能塞一个长期令牌进去；
    - 未注册仓的 ``repair-host`` 只自证「能读到仓」，公有仓对任何人可读。

    口径与接管**同源同规则**（复审 CS5-16）：平台管理员 → 放行；已登记归属的组织
    owner/admin → 放行；**已登记归属但不是管理员（或归属读不出）→ 拒绝，不回落上游
    探测**——否则「org_id 指向某组织 + 调用者是该仓 VCS 管理员」会绕过组织边界。
    只有①②完全没有记录时，才用上游 ``admin``/``owner`` 判定，且同样受
    ``GRAPE_REPO_TAKEOVER_VCS_TIER`` 开关控制（复审 CS8-05）。探测无结论一律拒绝。
    """
    if str((user or {}).get("role") or "") == "admin" \
            or bool((user or {}).get("is_platform_admin")):
        return True
    rec = _recorded_ownership(user, repo_key)
    if rec["ok"] and rec["is_org_admin"]:
        log.info(f"repo claim via org admin: repo={repo_key} user_id={rec['uid']}")
        return True
    if not rec["ok"] or rec["cands"] or rec["lookup_failed"]:
        # 归属读不出 / 已登记归属但不是管理员：不给上游角色顶替的机会。
        return False
    if not _vcs_tier_enabled():
        return False
    _probe = _probe_vcs_maintainer(user, *_parse_repo_key_for_probe(repo_key),
                                   require_admin=True)
    if _probe.get("exc") is not None:
        # 复审 CS2-05：令牌失效优先于「无权限」。这里返回 False 会让 /host 抛
        # 403 REPO_CLAIM_FORBIDDEN，把真正的 401 reauth_required 盖掉——用户被
        # 告知「去申请管理员」，而实际要做的是重新授权。
        raise _probe["exc"]
    log.info(f"repo claim probe: repo={repo_key} user_id={rec['uid']} "
             f"state={_probe['state']} role={_probe['role'] or '-'} "
             f"reason={_probe['reason'] or '-'}")
    return _probe["state"] == _VCS_PASS


def _raise_claim_forbidden(user: dict, repo_key: str) -> None:
    """无主仓认领被拒：403 + 可操作文案（告诉调用者需要什么权限）。"""
    raise HTTPException(status_code=403, detail={
        "code": 403, "error_code": "REPO_CLAIM_FORBIDDEN",
        "message": "该仓库尚未登记托管人，认领需要你在这个仓库的上游平台拥有"
                   "仓库管理员或组织所有者（admin/owner）权限",
        "repo_key": repo_key,
    })


def _host_failure_status(error_code: str) -> int:
    """托管/修复失败体的 HTTP 状态（Issue #7632）。

    前端凭非 2xx 即进失败分支；返回 200 带 `status: error` 的体会让调用方把上游
    403 当成「修复完成」。限流 429、权限/凭据 403、状态冲突 409，其余上游失败 502。
    """
    _code = str(error_code or "")
    if _code == "rate_limited":
        return 429
    if _code in _HOST_PERMISSION_CODES or _code in (
            "token_missing", "token_decrypt_failed", "token_rejected_upstream",
            "credential_invalid_auto_fixable", "permission_denied_user_action"):
        return 403
    if _code == "webhook_mismatch":
        return 409
    return 502


def _raise_host_failure(result: dict, error_code: str) -> None:
    """把结构化失败体按非 2xx 抛出，字段集不变（message/step/missing/host_status）。

    `error_code` 供前端/日志按码判定（例如权限类可引导换凭据），`code` 与 HTTP
    状态一致，与其它出口同形。
    """
    _status = _host_failure_status(error_code)
    _detail = dict(result)
    _detail["code"] = _status
    _detail["error_code"] = str(error_code or "")
    raise HTTPException(status_code=_status, detail=_detail)


# Issue #5464：命中这些失败码的是「权限/凭据」类可操作错误，不能再折成
# 502「托管服务暂时不可用」——否则用户看到的永远是混合文案、无从下手。
_HOST_PERMISSION_CODES = frozenset({
    "permission_denied", "webhook_permission_denied", "webhook_credential_expired",
    "webhook_permission_denied_owner",
})
