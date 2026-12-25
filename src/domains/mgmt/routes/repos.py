"""仓库路由：列表、托管、移除、同步 + git 平台凭据/工作区（方案③ CLI 支撑）"""
from src.kernel.audit.decorators import audited
import concurrent.futures
import os
import re
import threading
import time
from fastapi import APIRouter, Body, HTTPException, Depends, Request, Query
from pydantic import BaseModel, ConfigDict, Field
from src.kernel.config import log, WORKSPACE_DIR
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.user.repo_manager import (
    fetch_repos_with_role, setup_webhook, find_existing_webhook, create_repo,
    resolve_use_path_b, resolve_webhook_reuse, owner_webhook_mode,
    ERR_TEXT_MAX as _ERR_TEXT_MAX,
    new_webhook_secret,
    resolve_hosting_webhook_secret,
    audit_webhook_write,
    WEBHOOK_REUSE_CREATE, WEBHOOK_REUSE_REBUILD, WEBHOOK_REUSE_ERROR,
    WEBHOOK_REUSE_REUSE,
)
from src.api.deps import get_current_user_or_api_key, get_bot_token, get_user_token, get_user_token_with_refresh, get_user_token_for, get_user_github_token_with_refresh, require_no_session_token, require_no_session_token_or_admin, require_org_member
from src.api.oauth_token import with_oauth_token
from src.kernel.auth_sdk.auth_token import is_takeover_session
# 单一来源：TTL 常量与「秒 / expires_at<=now 即过期」语义由 grant 模块定义（Issue #4430 CS4）
from src.domains.mgmt.git_credential_grant import GIT_CREDENTIAL_TTL as _CREDENTIAL_TTL
from src.domains.mgmt.auth.audit import log_audit
from src.domains.mgmt.user.repo_ownership import (  # noqa: F401 - 路由编排按名引用
    _HOST_PERMISSION_CODES,
    _VCS_DENY,
    _VCS_PASS,
    _VCS_UNKNOWN,
    _audit_probe_backfill,
    _audit_repo_takeover,
    _claim_allowed,
    _host_failure_status,
    _parse_repo_key_for_probe,
    _probe_vcs_maintainer,
    _raise_claim_forbidden,
    _raise_host_failure,
    _recorded_ownership,
    _repo_takeover_override,
    _vcs_tier_enabled,
)
from src.kernel.vcs_token_metrics import record_auth_failure_safe
from src.domains.mgmt.user.org_db import transfer_managed_repo_to_org
from src.domains.mgmt.user.db import update_managed_repo_bot_token, update_managed_repo_bot_username, repo_has_bot_credential, resolve_managed_repo_key
from src.domains.mgmt.user.repo_naming import validate_repo_name
from src.domains.mgmt.routes import _vcs_error_map
from src.domains.mgmt.routes import _host_identity
from src.kernel.credential_errors import (
    CREDENTIAL_ERROR_MESSAGES as _CREDENTIAL_ERROR_MESSAGES,
    WORKFLOW_CAPABILITY_KEY,
    workflow_scope_required_detail as _workflow_scope_required_detail,
)
from src.api.auth_caps import is_worker_or_api_key, is_worker_session, has_capability, CRITERIA_REPO_WRITE
from src.kernel.subgroup_routing import add_subgroup_routes  # noqa: E402

router = APIRouter(prefix="/api/repos", tags=["repos"])

# 仓库列表缓存有效期（秒）：超过后自动从 GitCode 重新拉取
REPOS_CACHE_TTL = 1800  # 30 分钟（避免频繁触发 GitCode N+1 权限查询）

# 托管仓库元数据（name/full_name）刷新 TTL（秒）：进入托管列表页时按仓库
# 从 GitCode 拉取最新仓库名并回写本地，避免每次请求全量拉取。
# 托管仓库元数据刷新已拆到独立模块（PR #3462 审查 CS1-01）：
# src/domains/mgmt/managed_repo_metadata.py；本文件只保留兼容入口。
from src.domains.mgmt import managed_repo_metadata as _managed_meta_refresh_mod

# 单轮多平台回源的整轮截止时间（秒）：超时平台按失败处理，避免单个 provider 挂起
# 长期占用 singleflight key、拖住首次同步请求。
# env 解析：空/非数字 → 回退默认 20s（不阻断应用启动）；<=0 → None = 显式关闭
# deadline（concurrent.futures.wait 无限等待，由调用方自行兜底），杜绝 wait(timeout=0)
# 立即把全部 provider 误判超时、后台永不落库的路径。
# 20s 为「单轮 member 回源」的量级估算，无 spec/厂商数值来源，按 L2 登记为待测量项；
# 可用 MEMBER_REFRESH_DEADLINE 覆盖（部署侧按实测 provider p95 调整）。
_MEMBER_REFRESH_DEADLINE_DEFAULT = 20.0


def _parse_member_refresh_deadline(raw: str) -> "float | None":
    raw = (raw or "").strip()
    if not raw:
        return _MEMBER_REFRESH_DEADLINE_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        log.warning(f"invalid MEMBER_REFRESH_DEADLINE {raw!r}, fallback to "
                    f"{_MEMBER_REFRESH_DEADLINE_DEFAULT:.1f}s")
        return _MEMBER_REFRESH_DEADLINE_DEFAULT
    if value <= 0:
        return None
    return value


MEMBER_REFRESH_DEADLINE = _parse_member_refresh_deadline(
    os.environ.get("MEMBER_REFRESH_DEADLINE", "20"))

# refresh=1 同步等待的余量（秒）：singleflight 事件唤醒 + 落库提交的调度延迟。
# 与 MEMBER_REFRESH_DEADLINE 的 provider p95 测量无关，故单独取口径（架构闸 B2）：
# <undecided: 需要线程唤醒与提交延迟的测量>；暂取 5s，超时后果仅为降级返回缓存行。
_MEMBER_REFRESH_WAIT_GRACE = 5.0

# 失效托管探活的最小间隔（秒）：同用户短时间不重复全量探活（0 = 不节流）
REPO_PROBE_INTERVAL = int(os.environ.get("REPO_PROBE_INTERVAL", "300") or 0)


# ── 凭据健康 → 列表卡片宿主状态（Issue #6677；CS1-14 收敛两个列表端点的重复实现）──
#: 取值域与投影口径的单一来源在 ``mgmt/user/host_status.py``：三个读取面（列表、
#: 托管列表、设置页/补绑出参）共用同一份分类表，避免同一行在不同页面给出不同结论。
from src.domains.mgmt.user.host_status import (  # noqa: E402
    TERMINAL as _HOST_STATUS_TERMINAL,
    # 健康态叠加与 compose 同源：列表、托管列表、设置页共用一份实现（观察项 1）。
    apply_credential_health as _apply_push_credential_health,
    compose as _compose_host_status,
)

# 探活节流守卫（进程内；多实例各自节流，可接受）
_probe_guard = threading.Lock()
_last_probe_ts: dict[int, float] = {}

# stale-while-revalidate 进程内 singleflight 状态（key = user_id + providers）。
# 过期请求先返回旧缓存，后台只允许一个刷新在飞；刷新失败保留旧值，等下次触发重试。
_REFRESH_GUARD = threading.Lock()
_REFRESH_INFLIGHT: dict[tuple, threading.Event] = {}


def _repo_web_url(repo_key: str) -> str:
    from src.domains.mgmt.repo_web_urls import repo_url

    return repo_url(repo_key)


class RepoAction(BaseModel):
    full_name: str
    # 同名仓跨平台隔离：前端把当前打开仓库的带前缀 repo_key / 平台一起带上，
    # 后端据此精确定位要解除托管的是哪一行（缺省时按请求上下文或唯一候选解析）。
    repo_key: str = ""
    provider: str = ""
    # Issue #4962 联调：在组织页点“托管”时，前端显式带上目标组织 id。
    # 缺省（空）保持原行为：不归属任何组织。
    org_id: str = ""


class CreateRepoBody(BaseModel):
    name: str
    description: str = ""
    private: bool = False
    visibility: str = ""
    auto_init: bool = True
    default_branch: str = "main"
    org: str = ""
    host_after_create: bool = False
    provider: str = ""  # R26: 用户指定创建到哪个平台
    owner: str = ""     # 仓库所属空间（个人登录名或 VCS 组织 path）；空 = 个人空间
    path: str = ""      # 仓库 URL 路径（GitCode 支持与 name 不同；GitHub 恒等于 name）


class MigrateRepoBody(BaseModel):
    repo_key: str  # 源 repo_key（带 provider 前缀，如 gitcode:ownerA/repo）
    target_owner: str  # 目标组织（VCS 侧已转移后的新 owner）
    target_repo: str = ""  # 目标仓库名（默认与源同名）


# 无显式 provider 时的兜底顺序 = 平台卡目录里实装托管全流程的平台（不再写死偏好）。
# 原为 ("github","gitcode") 字面量：既是二元平台枚举（棘轮 test_platform_whitelist_ratchet 红），
# 又让「无任何线索」的托管请求默认打到 github（2026-11-14 gitee 仓库被当 GitHub 托管的根因之一）。
def _default_token_provider_order() -> tuple[str, ...]:
    try:
        from src.domains.platform.public import hosting_providers

        return tuple(sorted(hosting_providers()))
    except Exception:
        return ()


def _get_user_provider_and_token(username: str, login_provider: str = "", user_id: int = 0) -> tuple[str, str]:
    """根据用户已绑定的令牌自动选择 provider，返回 (provider, token)。

    顺序（数据驱动）：login_provider（登录来源）→ 存量默认优先序（策略常量）
    → 其余在册平台（卡目录序）。未配卡平台不进优先序；全部无 token 返回 ("","")。
    """
    _listable = _repo_listable_providers()
    order: list[str] = []
    for _p in (login_provider, *_default_token_provider_order(), *sorted(_listable)):
        if _p and _p in _listable and _p not in order:
            order.append(_p)
    _uid = str(user_id or "")
    for _p in order:
        _tok = get_user_token_for(username, user_id=_uid, provider=_p)
        if _tok:
            return _p, _tok
    return "", ""


def _provider_from_hint(full_name: str) -> str:
    """按「仓库来源」判断 provider：repo_key 前缀 → managed_repos 已登记前缀。

    返回**在册平台卡**的 provider key 或 ''（无来源线索）。2026-11-12 起卡目录驱动
    （此前只认 github:/gitcode: 两前缀、且只在 managed_repos 里查这两家，gitee
    仓恒返回 '' → 托管被兜底误判成 github/gitcode）。
    这是托管路由的主要信息来源，避免再被「登录平台」短路误判
    （host-repo-provider-routing-fix-design.md）。
    """
    from src.kernel.repo_key import parse_repo_key
    f = (full_name or "").strip()
    if not f:
        return ""
    _listable = _repo_listable_providers()
    if ":" in f:
        _p, _o, _r = parse_repo_key(f)
        if _p in _listable and _o and _r:
            return _p
    base = f.split(":", 1)[-1]
    # 请求上下文（X-Repo-Key）已声明平台 → 直接认，别再按候选集取第一行。
    # 历史实现用 `repo_key IN (全部平台候选) LIMIT 1`：GitHub/GitCode 同名仓并存时
    # 命中的是库返回的第一行（sorted 候选中 github 在前）→ 托管动作打到另一个平台。
    try:
        from src.kernel.repo_key import current_request_provider
        _ctx = current_request_provider(base)
        if _ctx and _ctx in _listable:
            return _ctx
    except Exception:
        pass
    try:
        from src.kernel.session_manager import db, db_lock
        _cands = [f"{p}:{base}" for p in sorted(_listable)]
        if not _cands:
            return ""
        _ph = ",".join("?" * len(_cands))
        with db_lock:
            rows = db.cursor().execute(
                f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({_ph})", _cands
            ).fetchall()
        hits = set()
        for r in rows:
            _p, _, _ = parse_repo_key(r[0])
            if _p in _listable:
                hits.add(_p)
        # 只认唯一命中；同名仓多平台并存 → 不猜（返回空，由调用方按 token/显式 provider 兜底）
        return hits.pop() if len(hits) == 1 else ""
    except Exception:
        pass
    return ""


# hooks 探测 404 语义：这些平台把 hooks-404 视为"仓库可能刚被删"（需 bot token 复核）；
# 其余平台 hooks-404 是权限/不可见信号，一律跳过不判（m2 事故：GitHub 非 admin 查 hooks 回 404）。
def _provider_from_user_repos(user: dict, full_name: str) -> str:
    """用 user_repos 缓存反查仓库所属平台——比「按 token 可用性轮询」更权威。

    2026-11-14 实锤：旧壳/三方调用给 /repos/host 的 full_name 不带前缀、也不传
    ?provider=，于是 `_provider_from_hint` 无线索 → `_provider_from_token` 按顺序
    挑到 github，用 GitHub token 去查 gitee 仓库 → 上游 404「明明是管理员却托管失败」。
    这里的线索来自"这个账号的缓存里确实有这个仓库"，且只在**唯一命中**时采用，
    多个平台同名仓库时仍返回 ''（不猜）。
    """
    base = (full_name or "").split(":", 1)[-1].strip().lower()
    if not base or "/" not in base:
        return ""
    try:
        from src.domains.mgmt.user import db as _udb

        _listable = _repo_listable_providers()
        hits = set()
        for r in _udb.get_user_repos(str(user.get("id") or "")) or []:
            rk = r.get("repo_key") or ""
            if ":" not in rk:
                continue
            pfx, _, rest = rk.partition(":")
            if rest.strip().lower() == base and pfx in _listable:
                hits.add(pfx)
        return hits.pop() if len(hits) == 1 else ""
    except Exception as e:
        log.warning(f"_provider_from_user_repos failed (non-fatal): {e}")
        return ""


def _provider_from_token(user: dict) -> tuple[str, str]:
    """托管兜底：按「平台 token 是否可用」依次选择 provider。

    兜底顺序由平台卡目录派生（`_default_token_provider_order`，按 hosting_providers()
    字典序），不再有写死的平台偏好。
    不按登录平台短路（登录平台 ≠ 仓库平台，见 host-repo-provider-routing-fix-design.md）。
    只在**无法从仓库来源判定平台**时兜底，且返回的必是已实装托管全流程的平台
    （其余平台由 host_repo 显式 422，不走到这里）。
    """
    from src.api.deps import get_user_token_for as _tok_for
    uid = str(user.get("id") or "")
    for _p in _default_token_provider_order():
        try:
            _tok = _tok_for(user["username"], user_id=uid, provider=_p)
        except Exception:
            _tok = ""
        if _tok:
            return _p, _tok
    return "", ""


# 托管全流程（bot 合作者 + webhook 建/删/探 + 库回写）已实装的平台 =
# provider 模块声明 HOSTING_FULL_FLOW 的集合（模块能力位驱动，routes 零平台字面量）。
# 其余在册平台可用 /repair-host 的卡驱动兜底，但 host 全流程未接入——必须显式拒绝，
# 不能兜底成别的平台（否则 webhook 建到错误平台、repo_key 前缀错）。
def _hosting_implemented_providers() -> frozenset:
    """D109 判据收敛：统一走能力视图（与 _MODULES 声明逐字节等价，test_d109_dual_predicate 对拍）。"""
    from src.domains.platform.public import hosting_providers
    return hosting_providers()

# 仓库平台目录 = 平台卡（卡驱动，2026-11-12）：不再在 routes 里二分平台字面量。
# 此前 ("gitcode","github") 硬编码导致已绑定 gitee 的用户永远拉不到仓库、
# ?provider=gitee 被静默忽略（前端 Gitee Tab 恒空）。拉取走 token_resolver 端口
# create_provider(p).fetch_repos_with_role（S62 契约），新增平台零 routes 改动。
def _platform_links_read(uid):
    from src.domains.mgmt.auth.grape_account_db import list_platform_links as _lpl
    try:
        return _lpl(uid, read_only=True)
    except TypeError:
        return _lpl(uid)


def _repo_listable_providers() -> set:
    """可列仓平台集合 = 在册平台卡目录（读失败按空集，供只读判定使用）。"""
    from src.domains.mgmt.user.repo_platform_binding import (
        PlatformScanError, listable_repo_providers,
    )
    try:
        return set(listable_repo_providers())
    except PlatformScanError as e:
        log.warning(f"repo platform directory unavailable: {e}")
        return set()


def _repo_key_matches(repo_key: str, provider: str) -> bool:
    """repo_key 是否属于 provider（单一权威 = kernel.repo_key.parse_repo_key）。

    parse_repo_key 已定义"无前缀=默认平台（gitcode）"的归属口径，此处直接复用——
    routes 不再持有平台字面量；未知前缀（gitlab: 等）按前缀精确判定，不折算成默认平台。
    """
    from src.kernel.repo_key import parse_repo_key
    return parse_repo_key(repo_key or "")[0] == provider


def _credential_broken_label(reason: str) -> str:
    """凭据不可用的原因文案（两支：解不开 / 无可用令牌）。"""
    if reason in ("decrypt_failed", "parse_failed"):
        return "凭据无法解密（记录已损坏或密钥已变更）"
    return "登录授权已失效（无可用令牌）"


def _credential_broken_notice(broken_providers, broken_reason) -> dict:
    """凭据失效平台的响应提示（口径乙，2026-11-18 用户拍板）。

    坏平台仓库不进返回列表，但必须显式告知「某平台凭据失效，已隐藏其仓库」；
    /repos/member 与 /repos/sync 同口径，禁止静默剔除。方案甲（把坏平台缓存行
    当正常数据返回）留作有离线可见需求时的增强，且必须带 stale 标记与禁用操作。
    """
    providers = sorted(str(p) for p in (broken_providers or []))
    if not providers:
        return {}
    _reason = broken_reason or {}
    if len(providers) == 1:
        _p = providers[0]
        _hint = (f"{_p} 的{_credential_broken_label(_reason.get(_p, ''))}，"
                 f"已隐藏其仓库，请重新配置 {_p} 的 PAT 或重新授权一次")
    else:
        _parts = [f"{p}（{_credential_broken_label(_reason.get(p, ''))}）" for p in providers]
        _hint = ("以下平台的凭据失效：" + "、".join(_parts)
                 + "；已隐藏其仓库，请重新配置 PAT 或重新授权")
    return {"hint": _hint, "_credential_broken": providers, "_reauth_provider": providers[0]}


def _drop_broken_platform_rows(rows, broken_providers, bound_providers=None) -> list:
    """剔除凭据失效、未绑定或用户面不可见平台的仓库行（含缓存行）。

    Issue #3943 复审：``/repos/member`` 与 ``operable_repo_keys`` 必须同口径——
    平台被禁用后缓存行若仍返回，会出现「下拉可见但保存 403」。因此这里统一
    按 ``is_platform_visible``（真源=平台行 enabled）过滤，并按 provider 缓存
    判定结果，避免逐行查库。

    Issue #6560：缓存行前缀必须属于用户当前绑定集合。``bound_providers`` 给定时
    逐行按前缀收口——从未绑定平台的残留行（历史 K4 兜底错位数据）不再返回；
    为 None 时保持旧口径（只剔 broken + 不可见），供未声明平台不受影响的
    ``operable_repo_keys`` 历史语义使用。
    """
    if not rows:
        return list(rows or [])
    _broken = {str(p) for p in (broken_providers or [])}
    _bound = None if bound_providers is None else {str(p) for p in bound_providers}
    from src.domains.platform.public import is_platform_visible
    from src.kernel.repo_key import parse_repo_key
    _visible_cache: dict[str, bool] = {}
    result = []
    for r in rows:
        provider = parse_repo_key(r.get("repo_key") or "")[0]
        if _bound is not None and provider not in _bound:
            continue
        if provider in _broken:
            continue
        if provider not in _visible_cache:
            _visible_cache[provider] = is_platform_visible(provider)
        if not _visible_cache[provider]:
            continue
        result.append(r)
    return result


class _FetchedRepos(list):
    """_fetch_and_cache 返回的 list 子类，携带本次拉取状态。

    Issue #7871：组织补拉降级（degraded=True）时，路由层不得把该平台的
    部分结果当作完整结果覆盖/删除既有 user_repos 缓存行。保持 list 语义，
    既有把返回值当列表的调用方与测试桩零改动。
    """

    degraded: bool = False
    degraded_reasons: tuple = ()


def _fetch_and_cache(user_id: int, api_token: str, provider: str = "gitcode") -> list[dict]:
    """从 VCS 拉取仓库列表，返回结果（不写缓存——由调用方合并后一次性写入）

    2026-11-12：走 S62 provider 端口（create_provider(provider).fetch_repos_with_role），
    平台差异由平台卡/Provider 子类承担，routes 不再持有平台分支；repo_key 前缀
    统一由 provider 派生（不再折叠 gitcode）。
    Issue #7871：支持带状态变体的 provider（GitCode 组织补拉降级）时，把
    degraded 标记挂在返回的 list 子类上，供 _fetch_member_repos_parallel 识别。
    """
    from src.domains.mgmt.vcs import RepoCapability, create_provider
    prov = create_provider(provider)
    status: dict = {}
    if isinstance(prov, RepoCapability):
        repos, status = prov.fetch_repos_with_role_with_status(api_token)
    else:
        repos = prov.fetch_repos_with_role(api_token)
    if not repos:
        # FR-5.4: 空结果可能是 token scope 受限，记 warning
        log.warning(f"_fetch_and_cache: {provider} returned empty for user (token may lack repo read scope)")
    out = _FetchedRepos(repos)
    out.degraded = bool(isinstance(status, dict) and status.get("degraded"))
    out.degraded_reasons = (
        tuple(status.get("reasons") or ()) if isinstance(status, dict) else ())
    for r in out:
        if not r.get("repo_key"):
            r["repo_key"] = f"{provider}:{r.get('full_name', '')}"
    return out


def _member_refresh_key(user_id, providers) -> tuple:
    return (str(user_id), tuple(sorted(p or "" for p in (providers or ()))))


def _claim_member_refresh(key: tuple) -> "threading.Event | None":
    """singleflight 占位：未在刷新则返回本次 Event，否则返回 None。"""
    with _REFRESH_GUARD:
        if key in _REFRESH_INFLIGHT:
            return None
        event = threading.Event()
        _REFRESH_INFLIGHT[key] = event
        return event


def _release_member_refresh(key: tuple, event: "threading.Event") -> None:
    with _REFRESH_GUARD:
        if _REFRESH_INFLIGHT.get(key) is event:
            _REFRESH_INFLIGHT.pop(key, None)
    event.set()


def _wait_member_refresh(key: tuple, timeout: float = 0) -> bool:
    """等待刷新结束；当前无在飞刷新（未启动/已完成）视为已结束。"""
    with _REFRESH_GUARD:
        event = _REFRESH_INFLIGHT.get(key)
    if event is None:
        return True
    return event.wait(timeout)


def _fetch_member_repos_parallel(user: dict, providers: list[str]):
    """线程池并行回源所有 provider（原为 for 循环串行，回源耗时=各平台之和）。

    返回 (all_repos, failed_providers, reauth_provider, fatal_errors, degraded_providers)：
    - 401 reauth 为软失败（保留其他平台结果），与串行实现一致；
    - 非 401 HTTPException 记入 fatal_errors，由调用方决定是抛出（首次同步）
      还是按失败平台继续合并落库（后台刷新）；
    - 整轮回源受 `MEMBER_REFRESH_DEADLINE` 约束，超时未完成的平台按失败处理，
      不会无限期占用 singleflight key；
    - degraded_providers：拉取成功但结果不完整（Issue #7871 gitcode 组织补拉降级），
      只影响落库（保留该平台既有缓存行），不按失败处理。
    """
    all_repos: list[dict] = []
    failed_providers: list[str] = []
    degraded_providers: list[str] = []
    reauth_provider = ""
    fatal_errors: list[tuple[str, HTTPException]] = []
    if not providers:
        return all_repos, failed_providers, reauth_provider, fatal_errors, degraded_providers

    def _call(provider: str):
        def _fetch(token, _uid=user["id"], _p=provider):
            return _fetch_and_cache(_uid, token, _p)
        return with_oauth_token(user, provider, _fetch)

    max_workers = max(1, min(len(providers), 8))
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="repos-refresh")
    try:
        future_map = {p: pool.submit(_call, p) for p in providers}
        _, pending = concurrent.futures.wait(
            future_map.values(), timeout=MEMBER_REFRESH_DEADLINE)
        for provider in providers:
            future = future_map[provider]
            if future in pending:
                future.cancel()
                _deadline_txt = ("no deadline" if MEMBER_REFRESH_DEADLINE is None
                                 else f"{MEMBER_REFRESH_DEADLINE:.1f}s")
                log.warning(f"Fetch repos for {provider} timed out after "
                            f"{_deadline_txt} (user={user['username']})")
                failed_providers.append(provider)
                continue
            try:
                repos = future.result()
                if getattr(repos, "degraded", False):
                    _reasons = getattr(repos, "degraded_reasons", ())
                    log.warning(
                        f"Fetch repos for {provider} degraded (user={user['username']}): "
                        f"reasons={list(_reasons)}; keeping existing cache rows on save")
                    if provider not in degraded_providers:
                        degraded_providers.append(provider)
                if repos:
                    all_repos.extend(repos)
            except HTTPException as exc:
                if exc.status_code == 401:
                    if not reauth_provider:
                        reauth_provider = provider
                    failed_providers.append(provider)
                else:
                    fatal_errors.append((provider, exc))
                    failed_providers.append(provider)
            except Exception as exc:
                log.warning(f"Fetch repos for {provider} failed (user={user['username']}): {exc}")
                failed_providers.append(provider)
    finally:
        # shutdown(wait=False, cancel_futures=True) 只取消未开始的任务并立即返回，
        # 不等待也不中断已在执行的线程（Python 无法强杀线程）；挂起线程只能等其
        # 自行结束，但不阻塞本函数返回 / 占用 singleflight key 的判断。
        pool.shutdown(wait=False, cancel_futures=True)
    return all_repos, failed_providers, reauth_provider, fatal_errors, degraded_providers


def _merge_member_repos(cached: list[dict], all_repos: list[dict],
                        failed_providers: list[str],
                        degraded_providers: list[str] | None = None) -> list[dict]:
    """按 repo_key 去重；失败/降级平台用旧缓存补齐，避免覆盖成不完整缓存。"""
    keep_providers = list(failed_providers or []) + [
        p for p in (degraded_providers or []) if p not in (failed_providers or [])]
    seen_keys = set()
    deduped: list[dict] = []
    for r in all_repos:
        rk = r.get("repo_key", "")
        if rk not in seen_keys:
            seen_keys.add(rk)
            deduped.append(r)
    if keep_providers and cached:
        for r in cached:
            rk = r.get("repo_key", "")
            for fp in keep_providers:
                if rk.startswith(fp + ":") and rk not in seen_keys:
                    seen_keys.add(rk)
                    deduped.append(r)
                    break
    return deduped


def _save_repos_with_self_heal(user: dict, repos: list[dict], providers: list[str],
                               failed_providers: list[str], entry: str,
                               degraded_providers: list[str] | None = None) -> None:
    """两个清缓存入口的单一落库实现（CS1-14）：按刷新成功的平台替换 + strict 声明集合自愈。

    - 全部平台失败（``ok_providers`` 空）→ 保持旧缓存，不写库（避免把 synced_at 提前）；
    - 声明集合读不出来（``PlatformScanError``）→ 只做本次成功平台的行替换，不清缓存；
    - 声明集合为空 → 同上（空集不等于「全部解绑」）；
    - 否则按声明集合删除从未绑定平台的残留行（Issue #6560 自愈）；
    - degraded_providers（Issue #7871）：拉取成功但结果不完整（组织补拉降级），
      不删除/覆盖该平台既有 user_repos 行（等价于该平台不参与本次替换）。
    """
    degraded = list(degraded_providers or [])
    if degraded:
        from src.kernel.repo_key import parse_repo_key
        degraded_set = set(degraded)
        repos = [r for r in repos
                 if parse_repo_key(r.get("repo_key") or "")[0] not in degraded_set]
    ok_providers = [p for p in providers
                    if p not in failed_providers and p not in degraded]
    if not ok_providers:
        log.info(f"{entry}: no provider refreshed, keep cache "
                 f"(user={user.get('username')})")
        return
    from src.domains.mgmt.user.repo_platform_binding import (
        PlatformScanError, declared_platform_providers)

    try:
        declared = set(declared_platform_providers(user["id"]))
    except PlatformScanError as e:
        log.warning(f"{entry}: declared platform scan unavailable, skip self-heal "
                    f"(user={user.get('username')}): {e}")
        user_db.save_user_repos(user["id"], repos, providers=ok_providers)
        return
    if not declared:
        user_db.save_user_repos(user["id"], repos, providers=ok_providers)
        return
    user_db.save_user_repos(user["id"], repos, providers=ok_providers,
                            declared_providers=declared)


def _save_member_repos(user: dict, providers: list[str], repos: list[dict],
                       failed_providers: list[str],
                       degraded_providers: list[str] | None = None) -> None:
    """`/repos/member` 落库入口（口径见 ``_save_repos_with_self_heal``）。"""
    _save_repos_with_self_heal(user, repos, providers, failed_providers,
                               "member repos", degraded_providers)


def _save_synced_repos(user: dict, repos: list[dict], providers: list[str],
                       failed_providers: list[str],
                       degraded_providers: list[str] | None = None) -> None:
    """`/repos/sync` 落库入口（同一实现，避免两入口对同一输入产生不同缓存）。"""
    _save_repos_with_self_heal(user, repos, providers, failed_providers,
                               "sync repos", degraded_providers)


def _refresh_member_repos_cache(user: dict, providers: list[str]) -> None:
    """后台刷新主体：并行回源 → 合并旧缓存 → 落库 → 异步探活。

    失败语义：全部平台失败 / 401 且无任何结果 → 保留旧缓存并记日志，不写库
    （避免把 synced_at 提前变新鲜），待下次请求再次触发。非 401 硬错误（如单平台
    500）只把该平台记为失败并记 warning，健康平台结果照常合并落库，不冻结全平台缓存。
    降级语义（Issue #7871）：组织补拉降级平台的结果不完整，保留其既有缓存行。
    """
    cached = user_db.get_user_repos(user["id"])
    all_repos, failed_providers, reauth_provider, fatal_errors, degraded_providers = \
        _fetch_member_repos_parallel(user, providers)
    for provider, exc in fatal_errors:
        log.warning(f"member background refresh: {provider} failed: {exc} "
                    f"(treated as failed provider, keep its stale cache)")
    if reauth_provider and not all_repos:
        log.warning(f"member background refresh: {reauth_provider} requires reauth, keep stale cache "
                    f"(user={user.get('username')})")
        return
    if not all_repos and failed_providers and len(failed_providers) == len(providers):
        log.warning(f"member background refresh: all providers failed {failed_providers}, "
                    f"keep stale cache (user={user.get('username')})")
        return
    repos = _merge_member_repos(cached, all_repos, failed_providers, degraded_providers)
    _save_member_repos(user, providers, repos, failed_providers, degraded_providers)
    try:
        _start_stale_probe_async(user, providers)
    except Exception as e:
        log.warning(f"member: stale probe start failed (non-fatal): {e}")


def _schedule_member_refresh(user: dict, providers: list[str]) -> bool:
    """返回是否真的启动了后台刷新（singleflight 已在刷新中则返回 False）。"""
    key = _member_refresh_key(user["id"], providers)
    event = _claim_member_refresh(key)
    if event is None:
        return False

    def _run():
        try:
            _refresh_member_repos_cache(user, providers)
        except Exception as e:
            log.warning(f"member: background refresh failed (non-fatal): {e}")
        finally:
            _release_member_refresh(key, event)

    threading.Thread(target=_run, name=f"repos-refresh-{user['id']}", daemon=True).start()
    return True


def _filter_repos(user_id: int, repos: list[dict], org_id: str = "", q: str = "") -> list[dict]:
    """过滤仓库列表：返回用户身份可见的全部仓库（管理员 + 非管理员成员）。

    org_id 非空时组织隔离：
    - 已托管到当前组织的仓库 → 显示，is_hosted=true
    - 已托管到其他组织的仓库 → 隐藏（隔离）
    - 未托管的仓库 → 显示，用户可托管到当前组织

    Issue #4962：附带关注字段（is_favorite/favorite_at），支持 q 名称子串过滤，
    并始终按「关注优先」排序（关注组内 favorite_at 倒序，未关注组保持默认顺序）。

    Issue #5538（dev 实测复现）：managed_repos / organization 归 mgmt 域，必须走
    mgmt 域连接（cursor_for("mgmt")），不能用 session_manager 本进程主库——
    insight 进程主库是 insight RDS，无 organization 表，1146 被 except 吞掉后
    走 fail-closed 把全部托管仓标 _UNKNOWN_ORG 隐藏，观测页带 repo 筛选即 404
    （repo not found）。mgmt 进程里两者同库，行为不变。
    """
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.repo_visibility import org_managed_repos
    repos = list(repos)
    favorites = user_db.get_user_repo_favorites(user_id) if user_id else {}
    managed = {}
    managed_org = {}
    managed_org_name = {}
    managed_status = {}
    managed_webhook_url = {}
    # Issue #3943 复审：托管表读取失败时组织归属未知，禁止把 org_id 置 0
    # （那会让组织隔离退化为不过滤，跨组织仓库被放行）。用哨兵标记并 fail-closed。
    _UNKNOWN_ORG = object()
    _my_orgs = _member_org_ids(user_id)
    managed_org_display = {}
    managed_org_name_display = {}
    try:
        # Issue #6981（ORG-02）：组织成员可见本组织全部托管仓。user_repos 缓存只装 VCS 侧
        # 协作仓，成员没有协作关系时整组织仓库缺席。这里按成员关系并入合成行（is_admin=False
        # ——可见不授予写权限）；组织隔离按原始 org_id，团队上下文只并入该组织的仓库。
        _scope_org = "" if not org_id or str(org_id) == "0" else str(org_id)
        _seen_keys = {to_repo_key(r.get("repo_key") or r.get("full_name") or "") for r in repos}
        _seen_keys = {k for k in _seen_keys if k}
        for _row in org_managed_repos(user_id, _scope_org):
            _rk = _row["repo_key"]
            if not _rk or _rk in _seen_keys:
                continue
            _seen_keys.add(_rk)
            repos.append({
                "repo_key": _rk,
                "full_name": _row["full_name"],
                "web_url": _repo_web_url(_rk),
                "owner": _row["repo_owner"],
                "name": _row["repo_name"],
                "description": "",
                "is_admin": False,
            })
            managed_org_display.setdefault(_rk, _row["org_id"])
            managed_org_name_display.setdefault(_rk, _row["org_name"])
        # 只读取本次列表涉及的托管行，避免每次列表请求全表扫描 managed_repos。
        from src.kernel.bulk_read import SQL_IN_TERMS, reader
        _scope_keys = sorted(_seen_keys)
        with reader("mgmt") as _c:
            for _start in range(0, len(_scope_keys), SQL_IN_TERMS):
                _chunk = _scope_keys[_start:_start + SQL_IN_TERMS]
                _ph = ",".join("?" * len(_chunk))
                _c.execute(
                    "SELECT m.repo_key, m.webhook_id, m.org_id, m.host_status, COALESCE(o.name,''), "
                    "COALESCE(m.webhook_url,'') "
                    "FROM managed_repos m LEFT JOIN organization o ON o.id=m.org_id "
                    f"WHERE m.repo_key IN ({_ph})",
                    tuple(_chunk),
                )
                for _r in _c.fetchall():
                    managed[_r[0]] = _r[1]
                    managed_org[_r[0]] = _r[2] or ""
                    managed_status[_r[0]] = _r[3] or ""
                    managed_org_name[_r[0]] = _r[4] or ""
                    managed_webhook_url[_r[0]] = _r[5] or ""
        # Issue #4962 联调：仓库可能被「别的账号/别的组织」托管并带上对方 org_id，
        # 当前用户不是该组织成员。此时若把该 org_id 透给前端，前端会把它当作当前
        # 组织上下文（X-Org-ID）→ 整站 403「不是该组织的成员」，表现为「明明有仓库
        # 却打不开工作台」。这里只对本人是成员的组织透出 org 归属，其余置空（前端
        # 回落到个人组织）。
        # 隔离用原始 org，展示用「成员校验后」的 org（非成员组织不下发，
        # 但绝不能因此让组织隔离失效——隔离仍按原始 org_id 判定）。
        managed_org_display = {}
        managed_org_name_display = {}
        for _rk0, _oid0 in list(managed_org.items()):
            if _oid0 and str(_oid0) in _my_orgs:
                managed_org_display[_rk0] = _oid0
                managed_org_name_display[_rk0] = managed_org_name.get(_rk0, "")
            else:
                managed_org_display[_rk0] = ""
                managed_org_name_display[_rk0] = ""
    except Exception as e:  # noqa: BLE001 - 兜底分支必须显式 fail-closed
        log.warning(f"_filter_repos managed lookup failed, failing closed: {e}")
        for r in user_db.get_all_managed_repos():
            managed[r["repo_key"]] = r["webhook_id"]
            managed_org[r["repo_key"]] = _UNKNOWN_ORG
            managed_org_name[r["repo_key"]] = ""
            managed_status[r["repo_key"]] = r.get("host_status", "") or ""
            managed_webhook_url[r["repo_key"]] = r.get("webhook_url", "") or ""
        managed_org_display = {}
        managed_org_name_display = {}
    # Issue #6425：托管凭据完整性批量判定（webhook + 验签密钥 + 推送凭据）。
    # 读 rc 非空 key 集合一次，逐仓只做集合命中，避免列表路径逐仓多查询。
    _cred_states = {}
    try:
        _cred_states = user_db.managed_repo_credential_states(list(managed.keys()))
    except Exception as e:  # noqa: BLE001 - 判定失败回退为原 webhook 口径（不阻断列表）
        log.warning(f"_filter_repos credential state failed: {e}")
    # Issue #6677：推送凭据健康投影（只读库；路径 A/B 各自取状态，零上游调用）。
    # 只对本次用户仓库列表里已托管的仓做投影（此前传全平台 managed.keys()，
    # 用户只有几个仓也要为上千个托管仓算一遍，是全站仓库/观测接口的最大热点）。
    _health_keys = list(dict.fromkeys(
        to_repo_key(r.get("repo_key", "") or r.get("full_name", ""))
        for r in repos))
    _health_keys = [k for k in _health_keys if k and k in managed]
    _health_states = {}
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_bulk
        _health_states = push_credential_health_bulk(_health_keys)
    except Exception as e:  # noqa: BLE001 - 健康投影失败按空值（未知）展示
        log.warning(f"_filter_repos push credential health failed: {e}")
    # Issue #4241：权威地址取一次，逐仓只做前缀比对（零远程调用）
    _wh_authority = user_db.get_webhook_url()
    result = []
    for r in repos:
        full_name = r.get("full_name", "")
        repo_key = to_repo_key(r.get("repo_key", "") or full_name)
        is_admin = r.get("is_admin", False)
        in_managed = repo_key in managed
        _cred = _cred_states.get(repo_key) if in_managed else None
        if _cred is not None:
            # 出参映射走 user_db.credential_state_fields（三接口单一实现）：
            # is_hosted=凭据齐备（对外兼容口径），存在性由 in_managed 表达。
            _cred_out = user_db.credential_state_fields(_cred)
            hosted = _cred_out["is_hosted"]
            cred_missing = _cred_out["credential_missing"]
        else:
            # 判定不可用（rc 读失败）时回退到既有「托管行 + 记录存在」口径，
            # 不用常量 true 冒充齐备。
            _cred_out = None
            hosted = in_managed and bool(managed.get(repo_key))
            cred_missing = False
        # Issue #6677：真实使用失败（401/403）投影为两态，优先于旧的托管诊断。
        _health = _health_states.get(repo_key) or {
            "push_credential_health": "", "expires_at": "",
            "checked_at": "", "push_credential_source": ""}
        _health_val = _health.get("push_credential_health") or ""
        _host_status = _apply_push_credential_health(
            _compose_host_status(
                (_cred_out["credential_complete"] if _cred_out else None),
                managed_status.get(repo_key, "") if in_managed else ""),
            _health_val)
        repo_org_id = managed_org.get(repo_key, "")

        # fail-closed：托管表不可读时无法判定组织归属 → 一律隐藏（宁可少显示不越权）
        if in_managed and repo_org_id is _UNKNOWN_ORG:
            continue

        # 组织隔离：
        # - 团队组织（org_id 非空）：只显示该组织关联的仓库
        # - 个人空间（org_id 为空）：显示该用户全部仓库（含已关联团队组织的仓库），
        #   通过 org_id/org_name 给前端做组织徽标（Issue #2264：关联组织后仓库不应消失）
        if in_managed and repo_org_id and org_id and repo_org_id != org_id:
            continue

        role = "Admin" if is_admin else "Member"
        result.append({
            "repo_key": repo_key,
            "full_name": full_name,
            "web_url": _repo_web_url(repo_key),
            "owner": r.get("owner", ""),
            "name": r.get("name", ""),
            "description": r.get("description", ""),
            "role": role,
            "can_host": bool(is_admin),
            "in_managed": in_managed,
            "is_joined": in_managed,
            "is_hosted": hosted,
            # Issue #7037：托管存在性（in_managed，上方字段）与凭据齐备拆开。
            # 「已托管但缺项」必须在列表上仍显示为已托管，缺项由 credential_complete/missing 表达，
            # 否则 webhook 丢失会被渲染成「未托管」，用户读成仓库被解绑。
            "credential_complete": (_cred_out["credential_complete"] if _cred_out else None),
            "missing": (list(_cred_out.get("missing") or []) if _cred_out else []),
            # Issue #6425：webhook 已建但缺推送凭据 → 半截托管（兼容字段，设置页补绑入口消费）
            "credential_missing": cred_missing,
            "credential_missing_fields": (_cred_out["credential_missing_fields"]
                                          if _cred_out else []),
            "host_status": _host_status,
            # Issue #6677：推送凭据健康（valid/expiring_soon/expired/denied/unknown）
            # 与到期登记/最近校验时间；读取只读库，零上游调用。
            "push_credential_health": _health_val,
            "expires_at": _health.get("expires_at") or "",
            "checked_at": _health.get("checked_at") or "",
            # Issue #4241：托管仓库的 webhook 三态（ReposView 徽标/修复入口消费）
            "webhook_state": (user_db.webhook_state_for_row(
                managed.get(repo_key) or 0,
                managed_webhook_url.get(repo_key, "") or "",
                _wh_authority,
                provider=user_db.webhook_authority_provider(repo_key)) if in_managed else ""),
            "created_at": r.get("created_at", "") or "",
            "org_id": (managed_org_display.get(repo_key, "") if in_managed else ""),
            "org_name": (managed_org_name_display.get(repo_key, "") if in_managed else ""),
            # Issue #4962：关注状态（服务端持久化，两处视图共用同一 repo_key）
            "is_favorite": repo_key in favorites,
            "favorite_at": favorites.get(repo_key, ""),
        })
    return _apply_favorite_order(_filter_by_query(result, q))


def _member_org_ids(user_id) -> set:
    """当前用户实际是成员的组织 id 集合（Issue #4962 联调）。

    托管关系可能由别的账号写入（managed_repos.linked_by/org_id 指向对方组织）。
    只有本人是成员的组织才允许作为「仓库所属组织」透给前端，否则前端会把它当成
    当前组织上下文（X-Org-ID）→ 整站 403，表现为「仓库列表正常但工作台报错」。

    org_member 归 mgmt 域：走 cursor_for("mgmt")，不能用本进程主库——
    insight 进程主库无 org_member（Issue #5538，同 _filter_repos）。
    """
    from src.kernel.bulk_read import reader
    try:
        with reader("mgmt") as _c2:
            _c2.execute("SELECT org_id FROM org_member WHERE user_id=?", (str(user_id),))
            return {str(_row[0]) for _row in _c2.fetchall()}
    except Exception as exc:  # noqa: BLE001 - 组织成员查询失败只降级（不跨租户），但必须留痕
        # 失败时下面的 org_id/org_name/is_org_repo 会被置空（前端组织徽标/置顶消失），
        # 隔离判定仍按原始 org_id 生效，所以不构成越权；此前静默吞错，排障无痕。
        log.warning(f"repos: org member lookup failed for user {user_id}: {exc}")
        return set()


def _filter_by_query(repos: list[dict], q: str) -> list[dict]:
    """按项目名称子串过滤（大小写不敏感、trim 首尾空白，Issue #4962）。

    匹配字段与前端唯一实现 `shell/js/repo-search.js`（window.grapeRepoMatchesQuery）同口径：
    name / full_name / repo_key —— repo_key 形如 `<provider>:<owner>/<repo>`，所以
    provider / owner 前缀也能当关键词（此前只有前端侧边栏能搜 provider，三处口径不一致）。

    消费方：对外 API / CLI（契约驱动派生命令）直接带 `?q=`；两个 UI 为了输入即时响应
    仍取全量后本地过滤（同一份 helper），因此这里不能窄于 helper 的匹配面。
    """
    needle = (q or "").strip().lower()
    if not needle:
        return repos
    fields = ("name", "full_name", "repo_key")
    return [r for r in repos
            if any(needle in (r.get(k) or "").lower() for k in fields)]


def _apply_favorite_order(repos: list[dict]) -> list[dict]:
    """关注优先排序：关注组按 favorite_at 倒序，未关注组保持默认顺序（稳定）。"""
    favorites = [r for r in repos if r.get("is_favorite")]
    others = [r for r in repos if not r.get("is_favorite")]
    favorites.sort(key=lambda r: r.get("favorite_at") or "", reverse=True)
    return favorites + others


def operable_repo_keys(user: dict, org_id: str = "") -> set:
    """当前用户可操作仓库的 repo_key 集合（与 ``GET /repos/member`` 同口径）。

    Issue #3943：场景「关联仓库」保存校验复用本函数，避免在 scenes 路由重复实现
    组织隔离 + 平台可见性过滤，导致两处口径分叉。口径与 member 一致：
    - user_repos 缓存经 ``_filter_repos`` 按组织隔离（团队组织严格按 org_id，
      个人组织放宽到其他个人组织）；
    - 仅保留用户面可见平台（禁用平台不参与可关联集合）。

    DB 查询异常时 ``_filter_repos`` 对托管表读取失败做 fail-closed：无法判定
    组织归属的仓库一律隐藏（宁可少显示不越权），而不是把异常向上抛出后静默收窄。

    注意：本函数只读 ``user_repos`` 缓存，不触发 VCS 回源刷新（与
    ``GET /repos/member`` 的“空/过期自动刷新”相比更保守）。因此写路径
    依赖前端先加载 ``/repos/member`` 填充缓存；纯 API/深链在缓存为空时
    可能对确有权限的仓库误判 403，此时应先调用 ``GET /repos/member``
    （或 ``POST /repos/sync``）刷新缓存后重试。
    """
    uid = str((user or {}).get("id") or (user or {}).get("user_id") or "").strip()
    if not uid or uid == "0":
        return set()
    _org_id = str(org_id or (user or {}).get("org_id") or "").strip()
    from src.domains.mgmt.user.org_db import is_org_personal
    _personal_org = bool(_org_id) and is_org_personal(_org_id)
    # 与 GET /repos/member 的 _bound_providers 对齐：已声明但凭据不可用（token
    # 解不开/空 token）的平台，其缓存仓库不进可关联集合（member 同样不返回）。
    # 未声明平台不受影响，避免无身份行的历史账号被整体判空。
    _listable = _repo_listable_providers()
    _broken_providers = {
        i.get("provider") for i in _platform_links_read(uid)
        if i.get("provider") in _listable and not i.get("token_usable", True)
    }
    cached = user_db.get_user_repos(uid)
    # 复用 member 的同一过滤实现（凭据失效 + 平台可见性），避免两处口径分叉。
    visible = _drop_broken_platform_rows(cached, _broken_providers)
    filtered = _filter_repos(uid, visible, org_id=0 if _personal_org else _org_id)
    return {r.get("repo_key") for r in filtered if r.get("repo_key")}


def _platform_api_root(provider: str, owner: str, repo: str) -> str:
    """按平台卡拼原生 API 根（2026-11-12 卡驱动）。

    - dialect=gitlab（gitlab 卡）：`{api_base}/projects/{urlencoded owner/repo}`
    - 其余（github 方言：gitcode/gitee/github）：`{api_base}/repos/{owner}/{repo}`
    """
    import urllib.parse
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(provider)
    if card is None:
        raise ValueError(f"平台卡缺失: {provider}")
    base = (card.api_base or "").rstrip("/")
    if not base:
        raise ValueError(f"平台卡 api_base 为空: {provider}")
    if (card.dialect or "").lower() == "gitlab":
        # 方言值比较（card.dialect 是卡字段，不是平台名分派）：gitlab 系 API 以
        # projects/<url-encoded full path> 寻址，与 gitee_v5/github_web 的
        # repos/<owner>/<repo> 不同。守卫 test_repos_no_platform_branch 只锁
        # provider 变量与平台名的比较，此形态不在其列（评审 2026-11-13 已确认）。
        return f"{base}/projects/{urllib.parse.quote(f'{owner}/{repo}', safe='')}"
    return f"{base}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"


def _platform_api_get(provider: str, token: str, url: str, timeout: int = 5):
    """按卡 api_auth 施加凭据并发 GET：query_token→access_token 查询参数；
    private_token→PRIVATE-TOKEN 头；其余→Bearer 头。"""
    import urllib.parse, urllib.request
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(provider)
    auth = ((card.api_auth if card else "") or "").lower()
    headers = {"Accept": "application/json", "User-Agent": "Grape-DevOps"}
    if token:
        if auth == "query_token":
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}access_token={urllib.parse.quote(token, safe='')}"
        elif auth == "private_token":
            headers["PRIVATE-TOKEN"] = token
        else:
            headers["Authorization"] = f"Bearer {token}"
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers, method="GET"), timeout=timeout)


def _probe_repo_token(username: str, user_id, provider: str) -> str:
    """探活用平台 token（provider 无关：凭据域 PAT 优先 → OAuth，带预刷新）。"""
    try:
        from src.api.deps import get_user_token_for
        return get_user_token_for(username, user_id=str(user_id), provider=provider) or ""
    except Exception as e:
        log.warning(f"probe: token lookup failed for provider={provider}: {e}")
        return ""


def _probe_stale_repos(user_id):
    """检查当前用户名下的托管仓库在 VCS 上的状态，清理失效的托管记录。

    2026-11-12 卡驱动改造：按每个托管仓 repo_key 的 provider 走**对应平台卡**的
    api_base/api_auth/dialect，token 按 provider 单独解析。此前是
    "非 github 一律 gitcode.com + gitcode token"，把 gitee 托管仓拿去 gitcode
    探测（实测 404，二次复核 401，仅因 401 走"跳过"分支才没误删）。

    两步检查，都不删除数据（Issue #6876）：
    1. 并发查仓库是否可达（404 = 不可判定：可能是已删除，也可能是该 token 看不见
       私有库 → 只留痕、保留托管行，等 owner 处理）；
    2. 逐个托管行串行查 webhook（第一步判不可达的仓也会被探测，其 404 跳过不判）：
       缺失 → 置「待修复」；hooks 403/404/空列表 = 不确定 → 跳过不判，并留 INFO 级记录
       （repo_key + 状态码，本路径不再删除任何数据，日志是唯一可回溯证据）。

    删除的唯一入口是 owner/管理员显式解除托管，或上游权威 repo-deleted 事件。
    fail-safe：平台未在册 / 该平台无可用 token / 非 404 → 不做判定。
    """
    import concurrent.futures, urllib.request, urllib.error, json as _json
    # 拼地址只认 kernel 的公共口径（full_name 优先，其次 repo_key）：repo_name 是展示
    # 字段，拿它拼 /repos/{owner}/{repo_name} 会恒定 404（Issue #6876）。
    from src.kernel.repo_key import repo_address

    all_repos = user_db.get_managed_repos(user_id)
    if not all_repos:
        return

    # 平台卡目录：未在册平台不探活（不判定=不删数据）
    from src.domains.runtime.public import list_vcs_platforms
    try:
        _listable = set(list_vcs_platforms())
    except Exception:
        log.warning("_probe_stale_repos: platform card directory unavailable, skip probe round")
        return

    _username = ""
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
        _username = (get_grape_account_by_id(user_id) or {}).get("username", "") or ""
    except Exception:
        pass

    _token_cache = {}

    def _token_for(provider: str) -> str:
        if provider not in _token_cache:
            _token_cache[provider] = _probe_repo_token(_username, user_id, provider)
        return _token_cache[provider]

    # 第一步：并发查仓库是否可达（404 = 不可判定：可能已删除，也可能凭据看不见）
    def _check_exists(item) -> None:
        r = item
        repo_key = r["repo_key"]
        # repo_key carries the address the repository answers on; repo_name is a
        # display field that can drift from it, so the probe resolves the slug here.
        provider, owner, repo_name = repo_address(r)
        if not owner or not repo_name:
            return
        if provider not in _listable:
            return  # 未在册平台，不做判定
        token = _token_for(provider)
        if not token:
            return  # 该平台无可用凭据，跳过检查（不误判/不误删）
        try:
            with _platform_api_get(provider, token, _platform_api_root(provider, owner, repo_name)) as resp:
                pass  # 200 = 仓库可达
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # 404 = 不可判定：仓库已删除与凭据看不见同一响应。只留痕、保留托管行；
                # 删除的唯一入口是 owner/管理员显式解除托管或上游 repo-deleted 事件。
                log.warning(f"probe: {repo_key} unreachable (404, unverifiable) — "
                            f"keep managed row, owner action required")
        except Exception:
            pass  # 超时/网络抖动，不判定

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        # 结论（留痕 / 不判定）已在 _check_exists 内落日志，这里只等全部完成
        list(executor.map(_check_exists, all_repos))

    probe_targets = list(all_repos)  # 托管关系一律保留，逐个查 webhook

    # 第二步：串行查 webhook。托管关系一律保留：第一步判不可达的仓也会被探测，
    # 其 404 在这里跳过不判（只处理有 webhook_id 的行）。
    # FR-1.1: hooks 空列表判"不确定"跳过（可能是 token 权限不足，不是 webhook 丢失）
    webhook_lost_keys = []  # FR-2.1: webhook 丢失只置待修复，不涉及删除分类
    # Issue #7632 验收 2（探活盲区）：`webhook_id=0` 的存量行此前一律 `continue` 跳过，
    # 空壳行永远巡检不到，只能人工点修复。现在仍去查上游 hooks：有指向本平台的 hook 就
    # 回填 id（自愈），没有才置待修复；只登记/浏览过、从未托管的行仍跳过，避免误报。
    _backfill_hooks: list[tuple] = []  # (repo_key, provider, hook_id)
    from src.domains.mgmt.user.host_status import KNOWN as _HOST_STATUS_KNOWN
    _hook_url_cache: dict[str, str] = {}

    def _expected_hook_url(provider: str) -> str:
        if provider not in _hook_url_cache:
            _url = ""
            try:
                from src.domains.mgmt.user.db import (
                    _rebuild_webhook_url_for_provider, get_webhook_url)
                _auth = get_webhook_url()
                if _auth:
                    _url = str(_rebuild_webhook_url_for_provider(_auth, provider) or "")
            except Exception as _e:  # noqa: BLE001 - 取不到就当不可判定
                log.debug(f"probe: expected hook url unavailable ({provider}): {_e}")
            _hook_url_cache[provider] = _url
        return _hook_url_cache[provider]

    def _looks_hosted(row) -> bool:
        """该行是否「托管过」——只有这种行才值得在 webhook_id=0 时去上游找 hook。

        判据：仍有托管人，或落过**任一已知** ``host_status``。取值域只认
        ``host_status.py`` 的 ``KNOWN``（单一来源），不在里面自建状态字面量——否则
        漏掉真实状态会把存量行又静默排除掉，杜撰状态则永远不会命中。
        """
        _uid = str(row.get("host_user_id") or "").strip()
        if _uid and _uid not in ("0", "None"):
            return True
        _st = str(row.get("host_status") or "").strip().lower()
        return bool(_st) and _st in _HOST_STATUS_KNOWN

    for r in probe_targets:
        expected_wh = r.get("webhook_id", 0) or 0
        repo_key = r["repo_key"]
        provider, owner, repo_name = repo_address(r)
        if not owner or not repo_name:
            continue
        if provider not in _listable:
            continue
        _tok = _token_for(provider)
        if not _tok:
            continue
        if not expected_wh and not _looks_hosted(r):
            continue
        try:
            with _platform_api_get(provider, _tok, _platform_api_root(provider, owner, repo_name) + "/hooks") as resp:
                hooks = _json.loads(resp.read().decode() or "[]")
            hook_ids = {h.get("id") for h in hooks if isinstance(h, dict)} if isinstance(hooks, list) else set()
            # FR-1.1: 空列表 = 不确定（token 权限不足或无 hooks），跳过不判
            if not hook_ids:
                log.info(f"probe: {repo_key} hooks list empty (uncertain, keep row)")
                continue
            if not expected_wh:
                # 存量空壳行：上游有指向本平台回调的 hook 就回填 id；没有才判丢失。
                _want = _expected_hook_url(provider)
                if not _want:
                    # 取不到本平台回调地址 = 本次不可判定（复审 CS3-08）：不能当成
                    # 「上游没有我们的 hook」去置 webhook_missing，否则误报待修复。
                    log.info(f"probe: {repo_key} expected hook url unavailable, skip judgement")
                    continue
                _hit = 0
                from src.kernel.hook_lookup import CONFIG_URL_FIELD, hook_url as _hook_url
                _want_norm = _want.rstrip("/")
                for _h in hooks:
                    if not isinstance(_h, dict):
                        continue
                    # 复审 P1-1：GitCode/Gitee v5 把回调地址挂在**顶层 url**，GitHub 才是
                    # ``config.url``。只认后者会让主力平台的存量行永远回填不到、还被误标
                    # webhook_missing。两种口径都认（与 kernel.hook_lookup 同一实现）。
                    _u1 = _hook_url(_h).rstrip("/")
                    _u2 = _hook_url(_h, CONFIG_URL_FIELD).rstrip("/")
                    if _want_norm and _want_norm in (_u1, _u2):
                        try:
                            _hit = int(_h.get("id") or 0)
                        except (TypeError, ValueError):
                            _hit = 0
                        if _hit:
                            break
                if _hit:
                    _backfill_hooks.append((repo_key, provider, _hit))
                    log.info(f"managed repos: webhook_id=0 row {repo_key} matched upstream "
                             f"hook {_hit}, backfilling")
                else:
                    webhook_lost_keys.append((repo_key, owner, repo_name))
                    log.debug(f"managed repos: no upstream hook for {repo_key}, "
                              f"marking pending-repair")
                continue
            if expected_wh not in hook_ids:
                webhook_lost_keys.append((repo_key, owner, repo_name))
                log.debug(f"managed repos: webhook {expected_wh} not found for {repo_key}, marking pending-repair")
        except urllib.error.HTTPError as e:
            # 第一步 200 的行与第一步 404 的行都会走到这里：两种情况下 hooks 的
            # 403/404 都只说明这次 hooks 请求无权/不可见，只记日志并保留托管行，
            # 不构成任何删除证据。
            if e.code in (403, 404):
                log.info(f"probe: {repo_key} hooks probe returned {e.code} (uncertain, keep row)")
            # 其他错误跳过
        except Exception:
            pass  # 超时/网络抖动，不判定

    # Issue #7632 验收 2：回填上游已存在的 hook id（自愈）；只写 id，不动验签密钥。
    for repo_key, provider, hook_id in _backfill_hooks:
        try:
            if user_db.set_managed_repo_webhook_id(repo_key, hook_id):
                log.info(f"managed repos: backfilled webhook_id={hook_id} for {repo_key}")
                _audit_probe_backfill(repo_key, provider, hook_id)
            else:
                log.warning(f"managed repos: backfill verify failed for {repo_key}")
        except Exception as _e:  # noqa: BLE001
            log.warning(f"managed repos: backfill failed for {repo_key}: {_e}")

    # FR-2.1: webhook 丢失（仓库仍存在 200，hooks 列表非空但没有期望 id）→
    # 只置「待修复」状态，不删除任何数据。
    for repo_key, owner, repo_name in webhook_lost_keys:
        log.info(f"managed repos: webhook lost for {repo_key}, set pending-repair (no data deletion)")
        try:
            user_db.set_host_status(repo_key, "webhook_missing", "create_webhook",
                                    _host_error_text("webhook_lost"))
        except Exception:
            log.warning(f"managed repos: failed to set pending-repair for {repo_key}")

    # FR-2.3（Issue #6876）：探活不再触发级联清理。
    # 曾经这里按「user token 404 + bot token 404」删除托管行并清空 16 张关联表，
    # 一天内误删 18 个正常仓库（拼地址用了展示名 → 恒定 404）。删除的唯一合法
    # 入口是 owner/管理员显式解除托管（repos.py 的 unhost 路径）或上游权威事件
    # （webhook.py 的 repo-deleted 事件）。探活只保留 webhook 待修复标记。

def _start_stale_probe_async(user: dict, providers: list[str]) -> None:
    """异步启动失效托管探活（fire-and-forget + 节流）。

    - 平台门槛：按平台卡目录判定（2026-11-12；此前只认 gitcode/github，
      gitee-only 用户永不探活，gitee 托管仓也从不被正确探活）；
    - 节流：同用户在 REPO_PROBE_INTERVAL 内不重复全量探测；
    - token 解析下移到 _probe_stale_repos（按每个 repo_key 的 provider 各自取）。
    """
    import time as _time
    from src.domains.runtime.public import list_vcs_platforms
    try:
        _listable = set(list_vcs_platforms())
    except Exception:
        return
    if not [p for p in (providers or []) if p in _listable]:
        return  # 无任何在册平台 token，不探活
    uid = user.get("id", 0) or 0
    if not uid:
        return
    interval = REPO_PROBE_INTERVAL
    with _probe_guard:
        last = _last_probe_ts.get(uid, 0.0)
        now = _time.time()
        if interval > 0 and (now - last) < interval:
            return  # 节流：短时间不重复
        _last_probe_ts[uid] = now

    def _run():
        try:
            _probe_stale_repos(uid)
        except Exception as e:
            log.warning(f"member: stale probe failed (non-fatal): {e}")

    import threading
    threading.Thread(target=_run, daemon=True).start()


def _reauth_hint(provider: str, user: dict) -> "tuple[str, str]":
    """token 失效的用户口径（OAuth 与纯 PAT 两种来源分开说）。

    返回 (hint, action)。纯 PAT 账号不存在"重新登录授权"这回事——让他去重新登录
    只会回到同一个死循环；正确动作是到设置页重新配置 PAT。
    """
    has_identity = False
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities

        has_identity = any(str(i.get("provider") or "") == str(provider)
                           for i in get_user_identities(str(user.get("id"))))
    except Exception as e:  # 身份域不可用不影响文案兜底
        log.warning(f"_reauth_hint: identity scan skipped for {provider}: {e}")
    if has_identity:
        return (f"{provider} 登录授权已过期，请重新授权",
                "reauth_required")
    return (f"{provider} 凭据失效（PAT 可能已在平台侧删除或过期），"
            f"请到设置页重新配置 {provider} PAT",
            "credential_invalid")


_LOCAL_DEMO_REPO_KEY = "gitcode:grape-local-demo/developer-portal"
_LOCAL_DEMO_DESCRIPTION = "Local demo: Developer Portal"


def _ensure_and_list_local_demo_repos(request: Request | None, user: dict, org_id: str = "", q: str = "") -> list[dict]:
    """Loopback sqlite read path that upserts the local demo fixture rows for the current user, then lists them."""
    if request is None or request.client is None:
        return []
    loopback = {"127.0.0.1", "::1"}
    if request.client.host not in loopback or request.url.hostname not in loopback | {"localhost"}:
        return []
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.security_config import is_production

    if is_production() or get_db_backend() != "sqlite":
        return []
    uid = user["id"]
    try:
        user_db.ensure_local_demo_repo(uid, _LOCAL_DEMO_REPO_KEY, _LOCAL_DEMO_DESCRIPTION)
    except Exception:  # noqa: BLE001 - 补齐失败时只是没有演示仓，不阻断仓库列表
        log.warning("local demo repo ensure failed", exc_info=True)
    rows = [row for row in user_db.get_user_repos(uid)
            if row["repo_key"] == _LOCAL_DEMO_REPO_KEY
            and row.get("description") == _LOCAL_DEMO_DESCRIPTION and row.get("is_join")]
    if not rows:
        return []
    return [
        {**row, "is_local_demo": True, "can_host": False}
        for row in _filter_repos(uid, rows, org_id=org_id, q=q)
        if row["in_managed"] and not row["is_hosted"]
    ]


@router.get("/member", operation_id="repos_member", summary="List repos I can operate", description="Lists repositories the current user can operate (local loopback sqlite requests first upsert the local demo fixture cache rows). Reads the user_repos cache with stale-while-revalidate: fresh cache returns directly, stale cache returns immediately while a background refresh (parallel across providers) updates it; empty cache fetches once. Supports ?provider=gitcode|github to filter by platform, and ?refresh=1 to skip the cache and fetch from VCS synchronously before answering (the released contract used by write-then-read paths: the request waits up to MEMBER_REFRESH_DEADLINE and degrades to the cached rows on timeout, which then answer _cached=true plus _refresh_requested=true). Issue #4962: ?q=<substring> filters rows by project name or repo key (name / full_name / <provider>:<owner>/<repo>, case-insensitive, trimmed), every row carries is_favorite/favorite_at, and favorited rows always sort first (most recently favorited first).")
def list_member_repos(user: dict = Depends(require_org_member), provider: str = "", refresh: int = 0, q: str = "",
                     request: Request = None):
    """获取用户可操作仓库列表：优先从 user_repos 缓存读取（stale-while-revalidate）。

    - 缓存未过期：直接返回（~10ms，不回源）。
    - 缓存过期或 ?refresh=1：立即返回旧缓存，后台线程并行回源并落库；
      并发请求由进程内 singleflight 合并，只回源一次。供写操作（建仓/托管/
      解除托管）后的 "立刻要准" 路径使用，但不再同步阻塞请求。
    - 缓存为空（首次）：同步并行回源一次后返回，不劣于原串行实现。

    需求 17: 支持 ?provider=gitcode|github 按平台过滤。
    不传 provider 时拉取用户绑定的全部平台仓库（合并返回），不再只拉一个平台。

    加载前先检查托管仓库在 GitCode 上是否还存在（GitCode 删仓库不发 webhook，
    grape 收不到通知，旧记录残留导致重建同名仓库时前端误显"已托管"）。
    """
    from datetime import datetime

    # Issue #343 修复: 不再预获取 token（with_oauth_token 内部获取+预刷新），
    # 只需确定用户绑定了哪些平台
    _listable = _repo_listable_providers()
    # 可列仓平台 = 身份行 ∪ 凭据域 <p>_pat（统一入口 list_platform_links，A 批）：
    # PAT 是仓库执行凭据、不是身份绑定，只配 PAT 的账号同样可列仓。
    # token 不可用的平台不算"可列仓"（历史派生密钥解不出来 / 空 token）：否则必 401 重授权，
    # 把本可渲染引导页的入口打成报错（2026-11-16 现场）。
    _links = _platform_links_read(user["id"])
    # 2026-11-18：「用户声明过这个平台」与「这个平台的凭据现在可用」拆成两个集合。
    # 只用一个布尔会把"配置在但坏了"折叠成"没配置"，用户看到的是引导页 + 错误文案，
    # 而库里凭据行和仓库缓存其实都在（现场：6 条 PAT 解不开 → 整块列表失踪）。
    _declared_providers = {i["provider"] for i in _links if i.get("provider") in _listable}
    _bound_providers = {i["provider"] for i in _links
                        if i.get("provider") in _listable and i.get("token_usable", True)}
    _broken_providers = _declared_providers - _bound_providers
    _broken_reason = {i["provider"]: str(i.get("credential_error") or "")
                      for i in _links if i.get("provider") in _broken_providers}

    def _broken_hint(providers) -> str:
        """定向请求（400）用的单平台文案：说清原因 + 处置动作。"""
        p = sorted(providers)[0]
        return (f"{p} 的{_credential_broken_label(_broken_reason.get(p, ''))}，"
                f"请到设置页重新配置 {p} 的 PAT，或重新授权一次")

    # 口径乙（2026-11-18）：坏平台仓库一律不进返回列表，但每个 200 出口都必须带
    # hint + _credential_broken —— member / sync 同口径，禁止静默剔除。
    # 平台被本实例关闭（enabled=0）时用户面根本不存在该平台，别把它写进提示条。
    from src.domains.platform.public import is_platform_visible as _is_platform_visible
    _notice = _credential_broken_notice(
        {p for p in _broken_providers if _is_platform_visible(p)}, _broken_reason)

    # 用户面可见性（2026-11-15 方案甲）：真源=平台行 enabled。disabled 平台对用户面不提供，
    # 内网/脚本面照旧可用（托管/建仓/bot/webhook 不经这里）。判定必须排在"无绑定早退"之前，
    # 否则"已禁用"会被解释成"你没绑定"（线上实跑抓到过的顺序 bug）。
    from src.domains.platform.public import is_platform_visible
    if provider and not is_platform_visible(provider):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PLATFORM_DISABLED",
            "message": f"{provider} 已在本实例对用户面关闭（grape_t_repo_platforms.enabled=0），用户面不可列仓"})

    # 组织过滤参数（提前到这里：下面「无可用凭据」的缓存兜底也要用它）
    org_id = user.get("org_id", 0)
    _is_personal_org = False
    if org_id:
        from src.domains.mgmt.user.org_db import is_org_personal
        _is_personal_org = is_org_personal(org_id)
    _filter_org_id = 0 if _is_personal_org else org_id

    if not _bound_providers:
        # 定向请求（?provider=<p>）不接受"降级成引导页"：调用方明确要这个平台的数据，
        # 直接给出可处置的错误（凭据坏了 → CREDENTIAL_UNAVAILABLE，没绑 → 未配置）。
        if provider in _listable:
            if provider in _broken_providers:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "CREDENTIAL_UNAVAILABLE",
                    "needs_reauth": True, "provider": provider,
                    "credential_error": _broken_reason.get(provider, ""),
                    "message": _broken_hint({provider}),
                })
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"{provider} API Token 未配置，请先绑定 {provider} 平台"})
        # D102-C: 纯登录渠道账号（华为是第一个实例——有登录无仓库平台绑定）
        # 返回 200 + 空列表 + 标记位（原 400 文案"请先通过 OAuth 登录"与用户
        # 刚 OAuth 登录完的事实自相矛盾）；前端按标记走"去绑定代码平台"引导页。
        # 2026-11-13 从 rebase 丢失中恢复（守卫 test_d102c_login_only_channel 红实锤）。
        # 判据叠加「凭据可用性」后，这里是「没有可用绑定」的统一出口。此时要区分三种人：
        #   ① 真没绑代码平台 → 引导去绑定；
        #   ② 绑了但 token 不可用（历史派生密钥解不出 / refresh 为空 / PAT 已清）
        #      → 提示重新授权，否则文案会误导成"你绑的不是代码平台"（2026-11-16 现场）；
        #   ③ 凭据在但读不出来（密文解不开）
        #      → 口径乙（2026-11-18 用户拍板）：该平台缓存仓库**也不展示**（旧数据
        #        当正常数据返回会让用户点进去才发现不可用），只给可处置提示
        #        「…已隐藏其仓库…」；member / sync 同口径。
        _hint = "绑定的登录渠道不是代码托管平台——绑定 Gitee/GitCode 等代码平台后，仓库会显示在这里"
        return {
            "repos": _ensure_and_list_local_demo_repos(request, user, _filter_org_id, q),
            "_no_vcs_binding": True,
            **(_notice or {"hint": _hint}),
        }

    # 需求 17: 前端显式指定 provider 时只拉该平台（可列仓平台集合=平台卡目录驱动）
    if provider in _listable:
        if provider not in _bound_providers:
            if provider in _broken_providers:
                # 已声明但凭据不可用：不再是"未配置"（文案会让人以为没绑），
                # 给出可处置的错误码 + 重新配置提示。
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "CREDENTIAL_UNAVAILABLE",
                    "needs_reauth": True, "provider": provider,
                    "credential_error": _broken_reason.get(provider, ""),
                    "message": _broken_hint({provider}),
                })
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"{provider} API Token 未配置，请先绑定 {provider} 平台"})
        _providers = [provider]
    else:
        # 合并列表只含用户面可见平台（disabled 平台即便有绑定也不掺进来）——
        # 严格语义：不提供 = 谁都看不到，避免"看得到但配不了凭据"的半可用态。
        _providers = [p for p in _bound_providers if is_platform_visible(p)]

    # 优先读取 DB 缓存（未过期）——按组织过滤
    cached = user_db.get_user_repos(user["id"])
    synced_at = user_db.get_user_repos_synced_at(user["id"])

    def _is_expired() -> bool:
        if not synced_at:
            return True
        try:
            # D42 兼容两种存储：
            # - MySQL 存默认 datetime('now') = UTC；本地解析会显得早 8h → age 恒巨大 → 永远过期
            # - 历史/迁移可能存本地时间（CST=UTC+8）
            # 判定法：直接用「距今秒数」，若 |age| 过大则按 UTC+8 折算回本地再判。
            t = datetime.strptime(synced_at, "%Y-%m-%d %H:%M:%S")
            now = datetime.now()
            age = (now - t).total_seconds()
            # 值看起来「未来」或「非常旧」：说明基准是 UTC（与本地差约 8h）
            if abs(age) > 6 * 3600:
                # 存储值是 UTC → 用 UTC now 比（消除本地偏移）
                age = (datetime.utcnow() - t).total_seconds()
            return age > REPOS_CACHE_TTL
        except Exception:
            return True

    def _filter_by_provider(repos_list):
        """按 provider 过滤缓存（repo_key 前缀匹配，裸键归 gitcode）"""
        if provider in _listable and len(_providers) == 1:
            return [r for r in repos_list if _repo_key_matches(r.get("repo_key", ""), provider)]
        return repos_list

    if cached:
        expired = _is_expired()
        if not refresh and not expired:
            return {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(cached), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q),
                    "_cached": True, **_notice}
        # stale-while-revalidate：缓存过期时立即返回旧缓存，后台异步刷新
        # （singleflight 保证并发请求只回源一次），用户侧不等 VCS。
        # 例外：refresh=1 是已发布契约「跳过缓存同步回源并落库」（写操作后
        # 立刻要准），启动刷新后等它结束（受 MEMBER_REFRESH_DEADLINE 约束），
        # 再读一次缓存返回；等待超时则退回旧缓存，不把请求挂死。
        started = _schedule_member_refresh(user, _providers)
        _waited = False
        if refresh:
            # MEMBER_REFRESH_DEADLINE 允许 None（<=0 = 显式关闭轮级上限），
            # 此时不派生等待预算，直接等到刷新结束，不能做 None + grace 的算术。
            _budget = (None if MEMBER_REFRESH_DEADLINE is None
                       else MEMBER_REFRESH_DEADLINE + _MEMBER_REFRESH_WAIT_GRACE)
            _key = _member_refresh_key(user["id"], _providers)
            _waited = _wait_member_refresh(_key, _budget)
            if not _waited:
                log.warning(
                    f"member: refresh=1 wait timed out after {_budget:.0f}s, "
                    f"returning cached rows")
            cached = user_db.get_user_repos(user["id"]) or cached
            expired = _is_expired()
        result = {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(cached), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q),
                  "_cached": not _waited, **_notice}
        if expired:
            result["_stale"] = True
        if started:
            result["_refreshing"] = True
        if refresh:
            result["_refresh_requested"] = True
        return result

    # 首次无缓存 → 并行回源一次后返回（不劣于原串行实现，且享受并行收益）
    all_repos, failed_providers, _reauth_provider, fatal_errors, degraded_providers = \
        _fetch_member_repos_parallel(user, _providers)
    if fatal_errors:
        # 非 401 的 HTTPException 保持原语义直接抛出
        raise fatal_errors[0][1]

    # P1-6 软失败: 有结果但某平台需要重新授权 → 合并旧缓存落库后，返回部分结果 + reauth 标记
    # (修复: 此前直接 return 跳过 save_user_repos，导致 GitCode 新增仓库不落库，
    #  工作台 check_repo_access 只认 user_repos 表 → 大厅可见但 403，缓存永不自愈)
    if _reauth_provider and all_repos:
        # 首次无缓存路径（cached 恒空），仅做去重
        _deduped = _merge_member_repos([], all_repos, failed_providers, degraded_providers)
        # 部分成功也落库（只替换取到数据的平台，失败平台旧缓存保留）
        _save_member_repos(user, _providers, _deduped, failed_providers, degraded_providers)
        return {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(_deduped), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q),
                **_notice, "_partial": True, "_reauth_provider": _reauth_provider}
    # 有平台需要重新授权且无任何结果：
    # - 显式 ?provider=<p>（定向请求）→ 仍抛 401，调用方明确要该平台数据；
    # - 合并列表（默认工作区入口）→ 降级成「无可用绑定」引导页（200 + _no_vcs_binding）。
    #   2026-11-16 实锤：清理 PAT / 平台侧吊销后，工作区整页被 401 打成「加载失败:
    #   gitcode 授权已过期」，而用户既没有可点的处置入口、也不该被当成授权过期——
    #   此时他就是一个「没有任何可用仓库绑定」的账号，应按引导页渲染。
    if _reauth_provider and not all_repos:
        _hint, _action = _reauth_hint(_reauth_provider, user)
        if provider in _listable:
            raise HTTPException(status_code=401, detail={
                "code": 401, "message": _hint, "action": _action,
                "provider": _reauth_provider,
            })
        _base = {
            "repos": [],
            "_no_vcs_binding": True,
            "_reauth_provider": _reauth_provider,
            "hint": _hint,
        }
        _base.update(_notice)   # 凭据失效原因优先于泛化的"授权过期"文案
        return _base

    if not all_repos and failed_providers:
        # 确有平台拉取失败（首次无缓存可兜底）→ 502
        raise HTTPException(status_code=502, detail={"code": 502, "message": "加载仓库列表失败，请稍后重试"})
    # Issue #538: 绑定正常、拉取成功、账号下确无仓库 → 合法空结果，
    # 走与有结果一致的正常路径（去重→落库空列表→返回空数组），不误判为失败

    # 首次无缓存路径（cached 恒空）：合并=按 repo_key 去重，失败平台无旧缓存可补
    repos = _merge_member_repos([], all_repos, failed_providers, degraded_providers)
    _save_member_repos(user, _providers, repos, failed_providers, degraded_providers)

    # 缓存过期/重建路径：异步 + 节流地启动失效托管探活（请求不等它）
    try:
        _start_stale_probe_async(user, _providers)
    except Exception as e:
        log.warning(f"member: stale probe start failed (non-fatal): {e}")

    # 部分平台失败时附加提示
    result = {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(repos), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q), "_cached": False}
    if failed_providers:
        result["_partial"] = True
        result["_failed_providers"] = failed_providers
    result.update(_notice)   # 凭据失效平台：仓库已剔除，但必须显式告知（口径乙）
    return result


@router.post("/sync", operation_id="repos_sync", summary="Sync repo list from VCS", description="Manually syncs the repository list from VCS, refreshes the user_repos cache and probes/cleans stale managed records.")
@audited
def sync_repos(user: dict = Depends(require_org_member), request: Request = None):
    """手动从 VCS 同步仓库列表，刷新 user_repos 缓存，并探活清理失效托管记录。

    组织隔离：同步 GitCode 全量到 user_repos 缓存，但返回时按当前组织过滤
    （只返回该组织已托管的仓库 + 个人组织返回全量）。
    """
    # Issue #343 修复: 不再预获取 token（with_oauth_token 内部获取+预刷新）
    _listable = _repo_listable_providers()
    # 可同步平台 = 身份行 ∪ 凭据域 <p>_pat（统一入口 list_platform_links，A 批）
    # 2026-11-18：必须与 /repos/member 同口径只取 token_usable 的平台——
    # 否则凭据不可用的平台也会被拿去拉仓，全部失败后统一抛 502「同步失败」，
    # 用户点一次刷新只得到一句无关的错误（实测 12:51:16 两次）。
    _links = _platform_links_read(user["id"])
    _providers = [i["provider"] for i in _links
                  if i.get("provider") in _listable and i.get("token_usable", True)]
    # 口径乙（2026-11-18）：部分平台凭据失效时也要显式提示「已隐藏其仓库」，
    # 与 /repos/member 同一个 notice 构造器，禁止静默只同步好平台。
    _broken_sync = {i["provider"] for i in _links
                    if i.get("provider") in _listable and not i.get("token_usable", True)}
    _broken_reason_sync = {i["provider"]: str(i.get("credential_error") or "")
                           for i in _links if i.get("provider") in _broken_sync}
    from src.domains.platform.public import is_platform_visible as _is_platform_visible_sync
    _notice_sync = _credential_broken_notice(
        {p for p in _broken_sync if _is_platform_visible_sync(p)}, _broken_reason_sync)
    if not _providers:
        from src.domains.mgmt.user.org_db import is_org_personal

        org_id = user.get("org_id", "")
        demos = _ensure_and_list_local_demo_repos(request, user, "" if is_org_personal(org_id) else org_id)
        if demos:
            return {"repos": demos, **_notice_sync}
        _broken = sorted(_broken_sync)   # 与上面的 notice 共用同一集合，别算两遍
        if _broken:
            _first = _broken[0]
            _reason = next((str(i.get("credential_error") or "") for i in _links
                            if i.get("provider") == _first), "")
            _msg = (f"{_first} 的访问凭据无法解密（记录已损坏或密钥已变更），请重新配置 PAT 或重新授权"
                    if _reason in ("decrypt_failed", "parse_failed")
                    else f"{_first} 的登录授权已失效，请重新授权或配置 PAT")
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "CREDENTIAL_UNAVAILABLE",
                "needs_reauth": True, "providers": _broken,
                "credential_error": _reason, "message": _msg,
            })
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API Token 未配置"})

    from src.domains.mgmt.user.repo_manager import _dialect_of as _dialect_of_sync
    if any(_dialect_of_sync(p) == "gitee_v5" for p in _providers):
        # 异步 + 节流启动失效托管探活（请求不等它，短时间不重复）
        try:
            _start_stale_probe_async(user, _providers)
        except Exception as e:
            log.warning(f"sync: stale probe start failed (non-fatal): {e}")

    all_repos, failed_providers, _reauth_provider, fatal_errors, degraded_providers = \
        _fetch_member_repos_parallel(user, _providers)
    if fatal_errors:
        raise fatal_errors[0][1]

    # P1-6 软失败: 有结果但某平台需要重新授权 → 继续保存+返回部分结果 + reauth 标记
    _has_reauth = bool(_reauth_provider)

    if not all_repos and failed_providers:
        # 确有平台拉取失败 → 502
        raise HTTPException(status_code=502, detail={"code": 502, "message": "同步失败，请稍后重试"})
    # Issue #538: 拉取成功但账号下无仓库 → 合法空结果，落库空缓存并正常返回同步成功

    seen_keys = set()
    deduped = []
    for r in all_repos:
        rk = r.get("repo_key", "")
        if rk not in seen_keys:
            seen_keys.add(rk)
            deduped.append(r)
    repos = deduped
    # 只替换刷新成功的平台，失败平台旧缓存保留（与 member 同口径）；
    # 同时清掉用户从未绑定平台的残留缓存行（Issue #6560 写侧自愈）。
    # Issue #7871：组织补拉降级平台不参与替换，避免删除/覆盖其既有缓存行。
    _save_synced_repos(user, repos, _providers, failed_providers, degraded_providers)

    org_id = user.get("org_id", "")
    # 个人组织不隔离（显示全量用户仓库），非个人组织才隔离
    from src.domains.mgmt.user.org_db import is_org_personal_read
    _filter_org_id = "" if is_org_personal_read(org_id) else org_id
    if _has_reauth:
        _msg = f"同步成功（{_reauth_provider} 授权已过期，请重新登录授权）"
        if _filter_org_id:
            return {"repos": _filter_repos(user["id"], repos, org_id=_filter_org_id),
                    **_notice_sync, "message": _msg, "_partial": True,
                    "_reauth_provider": _reauth_provider}
        return {"repos": _filter_repos(user["id"], repos, org_id=0),
                **_notice_sync, "message": _msg, "_partial": True,
                "_reauth_provider": _reauth_provider}
    if _filter_org_id:
        # 非个人组织：已托管到其他组织的仓库不显示，未托管的显示
        return {"repos": _filter_repos(user["id"], repos, org_id=_filter_org_id), "message": "同步成功",
                **_notice_sync}
    return {"repos": _filter_repos(user["id"], repos, org_id=0), "message": "同步成功",
            **_notice_sync}


@router.get("/check-name", operation_id="repos_check_name", summary="Check repo name availability", description="Checks whether a repository with the same name already exists under the current user.")
def check_repo_name(name: str,
                    provider: str = Query("", description="目标平台，空=按已绑令牌自动选择"),
                    owner: str = Query("", description="所属空间路径（GitLab 可填组/子组），空=个人空间"),
                    user: dict = Depends(require_no_session_token)):
    """检查指定平台/空间下是否已存在同名仓库（Issue #3580：支持组/子组）。"""
    # Issue #4231：非法名称在 token/上游调用前拦截（0 次上游调用），只回裸原因。
    name = (name or "").strip()
    _name_ok, _name_reason = validate_repo_name(name)
    if not _name_ok:
        raise HTTPException(status_code=400, detail={"code": 400, "message": _name_reason})
    if provider:
        api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""),
                                       provider=provider)
    else:
        provider, api_token = _get_user_provider_and_token(
            user["username"], user.get("login_provider", ""), user.get("id", 0))
    if not api_token:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API Token 未配置"})
    _space = (owner or "").strip()
    if _space and not _valid_space_path(_space):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "所属空间格式非法"})
    _assert_owner_visible(provider, api_token, _space, user)

    # B 批（2026-11-13）：平台无关——登录名走 provider.verify_token（卡驱动 /user），
    # 存在性走 VcsApiClient.get_repo_info（卡驱动 repo 端点），零平台名分支。
    # Issue #3563：身份获取改经 with_oauth_token 包装——过期 token（上游 401）走
    # 刷新重试，仍失败统一 401 reauth_required（detail 带 provider，Spec v2），
    # 替代零信息量 502；其余上游异常剥离内部 URL 后短消息化（原文仅落日志）。
    from src.domains.mgmt.vcs import create_provider
    from src.api.oauth_token import sanitize_upstream_error
    from src.domains.runtime.public import VcsApiClient
    try:
        # 捕获 with_oauth_token 实际使用的 token（刷新成功后重取 repo 信息用旧 token 会再 401）
        _used_token = {"v": api_token}
        def _verify_identity(t, _p=provider):
            _used_token["v"] = t
            return create_provider(_p).verify_token(t)
        _uinfo = with_oauth_token(user, provider, _verify_identity)
        # GitLab /user 的登录名字段是 username（github/gitcode 是 login），
        # 只认 login 会让 GitLab 个人空间查重直接 502「无法获取当前用户身份」。
        login = str((_uinfo or {}).get("login", "") or (_uinfo or {}).get("username", "") or "") if isinstance(_uinfo, dict) else ""
        login = _space or login          # 指定空间时按空间路径查重（子组仓不误判为占用）
        if not login:
            # verify_token 已成功但响应无 login：确实取不到身份（保留原文案）
            raise HTTPException(status_code=502, detail={"code": 502, "message": "无法获取当前用户身份"})
        _repo_info = VcsApiClient(provider, _used_token["v"], login, name).get_repo_info()
        if isinstance(_repo_info, dict) and str(_repo_info.get("error", "")).strip() == "HTTP 404":
            return {"exists": False}
        if isinstance(_repo_info, dict) and _repo_info.get("error"):
            _short = sanitize_upstream_error(_repo_info.get("error"))
            raise HTTPException(status_code=502, detail={
                "code": 502, "message": _short})
        return {"exists": True, "full_name": f"{login}/{name}"}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"check_repo_name failed (provider={provider}, user={user.get('id', '')}): {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": sanitize_upstream_error(e)})


@router.get("/create-targets", operation_id="repos_create_targets",
            summary="List spaces a repository can be created in",
            description="Returns the personal namespace login plus provider-declared spaces "
                        "(GitLab: groups the token can create projects in, full_path form). "
                        "Providers without organisation namespaces return an empty list.")
def list_create_targets(provider: str = Query("", description="目标平台，空=按已绑令牌自动选择"),
                        user: dict = Depends(require_no_session_token)):
    if provider:
        api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""),
                                       provider=provider)
    else:
        provider, api_token = _get_user_provider_and_token(
            user["username"], user.get("login_provider", ""), user.get("id", 0))
    if not api_token:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API Token 未配置"})
    # 目标上下文（登录名 + 可建仓空间）：缓存是应用服务的横切能力，
    # 路由只做参数整形（默认 1800s，meta/env 可配，0 = 不走缓存）。
    from src.domains.mgmt.vcs import namespaces as _targets

    return _targets.create_targets(provider, api_token)


def _assert_owner_visible(provider: str, api_token: str, owner: str, user: dict) -> None:
    """owner 校验的 HTTP 适配：领域规则在 `mgmt.user.namespaces`，这里只映射错误码。"""
    from src.domains.mgmt.user.namespaces import NamespaceNotVisible, assert_owner_visible

    try:
        assert_owner_visible(provider, api_token, owner,
                             {"login": str(user.get("username") or "")})
    except NamespaceNotVisible as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "NAMESPACE_NOT_VISIBLE", "message": str(exc)})


def _owner_from_full_name(full_name: str) -> str:
    """建仓响应 full_name → owner（Issue #3580：子组仓 owner 是完整组路径）。

    GitLab 子组仓 `full_name = grp/sub/proj`：取最后一段之前的完整路径
    （按首个 `/` 切会把 owner 截成 grp → webhook 路径拼错、托管 404）。
    """
    _fn = str(full_name or "")
    return _fn.rpartition("/")[0] if "/" in _fn else ""


def _valid_space_path(value: str) -> bool:
    """所属空间路径校验（Issue #3580）：GitLab 支持组/子组（`group/sub`）。

    段级规则：非空、非点段、字符集限字母数字下划线连字符点; 禁首尾斜杠。其它平台只传单段
    （组织名/登录名），同样被这条规则接受（零回归）。
    """
    import re as _re

    if not value or value.startswith("/") or value.endswith("/"):
        return False
    for seg in value.split("/"):
        if not seg or seg in (".", "..") or not _re.match(r"^[\w\-.]+$", seg):
            return False
    return True


def _webhook_password_for_entry(webhook_secret: str) -> str:
    """托管入口唯一的 hook password 来源：恒为仓库级随机密钥，空即 fail-closed。

    2026-12-19：历史上这里在非 owner 分支回落 bot token，而 GitCode 会把 hook
    password 回显给仓库管理员 → 等于泄露跨仓写凭据。任何入口都不得再传 token。
    """
    if not webhook_secret:
        raise RuntimeError("webhook_secret is empty; refusing to create a hook "
                           "without a per-repo random secret")
    return webhook_secret


@router.post("/create", operation_id="repos_create", summary="Create repository (optionally auto-host)", description="Creates a repository via the VCS API; optionally auto-hosts it afterwards.")
@audited
def create_new_repo(body: CreateRepoBody, user: dict = Depends(require_no_session_token)):
    """通过 VCS API 新建仓库，可选创建后自动托管"""
    from src.kernel.repo_key import to_repo_key
    name = (body.name or "").strip()
    _name_ok, _name_reason = validate_repo_name(name)
    if not _name_ok:
        raise HTTPException(status_code=400, detail={"code": 400, "message": _name_reason})
    owner = (body.owner or "").strip()
    if owner and not _valid_space_path(owner):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "所属空间格式非法（可填组/子组路径如 group/sub，段只能含字母数字下划线连字符点，禁 .. 与首尾斜杠）"})
    repo_path = (body.path or "").strip()
    if repo_path:
        _path_ok, _path_reason = validate_repo_name(repo_path, "仓库路径")
        if not _path_ok:
            raise HTTPException(status_code=400, detail={"code": 400, "message": _path_reason})

    if body.visibility in ("private", "public"):
        private = (body.visibility == "private")
    else:
        private = body.private

    # R26: 优先用用户指定的 provider；未指定时 fallback 到自动选择
    if body.provider:
        provider = body.provider
        # B 批（2026-11-13）：token 解析零平台分支——统一入口内部按 provider 走
        # ①凭据域 PAT → ②OAuth 身份域（github 专用 getter 本就是本入口的包装）
        api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=provider)
    else:
        provider, api_token = _get_user_provider_and_token(user["username"], user.get("login_provider", ""), user.get("id", 0))
    if not api_token:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API Token 未配置，请先通过 OAuth 登录或配置个人 Token"})

    # 授权不猜（2026-11-20）：owner 是用户可控输入，前端下拉只是服务端清单的投影。
    # 建仓前用**服务端自己拉的清单**校验；不匹配就拒，别把「是否越权」押给上游语义。
    _assert_owner_visible(provider, api_token, owner, user)

    _precheck_repo_create_duplicate(provider, api_token, owner=owner, name=name, path=repo_path)

    # B 批（2026-11-13）：建仓走 provider 端口（GitHub/GitCode/GitLab 各自实现），
    # 路由层不再按平台名分派 create_github_repo / create_repo。
    # Issue #7402：失败出口收敛（归因日志 + 有界重试 + 单点映射）见 _create_repo_via_provider。
    repo_info = _create_repo_via_provider(
        provider, api_token, name=name, description=body.description, private=private,
        owner=owner, path=repo_path,
        auto_init=body.auto_init, default_branch=body.default_branch)

    full_name = repo_info.get("full_name") or ""
    owner = repo_info.get("owner") or ""
    if isinstance(owner, dict):
        owner = owner.get("login") or owner.get("username") or owner.get("name") or ""
    # GitCode 建仓响应不带 owner 字段（只有 namespace/human_name），此前 owner 落空
    # 导致 webhook 拼成 /repos//<name>/hooks → 404、托管永久 partial。统一从
    # full_name 兜底解析，github/gitcode/其它卡路径口径一致。
    if not owner:
        owner = _owner_from_full_name(full_name)
    repo_name = repo_info.get("name") or (full_name.rpartition("/")[2] or name)

    try:
        def _fetch(token, _uid=user["id"], _p=provider):
            return _fetch_and_cache(_uid, token, _p)
        with_oauth_token(user, provider, _fetch)
    except Exception:
        pass

    if body.host_after_create:
        from src.domains.mgmt.user.db import get_webhook_url
        webhook_url = get_webhook_url()
        if not webhook_url:
            # Issue #372: webhook_url 未配置时不阻断创建，只跳过托管
            # Issue #671: 托管未完成也兜底注册最小 managed_repos 行（幂等），
            # 保证新仓库进入注册链路（repair-host / A2A / 事件可见），不再悬空。
            try:
                _repo_key = to_repo_key(full_name, provider=provider)
                user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=None,
                                         dev_scene=None, bot_username=None)
                user_db.mark_user_repo_join(user["id"], _repo_key, is_join=True, is_admin=True)
                user_db.set_host_status(_repo_key, "webhook_missing", "configure_webhook_url", _host_error_text("webhook_url_missing"))
            except Exception as _reg_e:
                log.warning(f"create_new_repo: fallback registration failed: {_reg_e}")
            try:
                _fetch_and_cache(user["id"], api_token, provider)
            except Exception:
                pass
            return {"repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name, "hosted": False, "message": "仓库已创建，但 webhook_url 未配置，请稍后手动托管"}
        # B 批（2026-11-13）：托管准备全部走平台卡配置（get_hosting_provider_config），
        # 回调后缀/全局 bot/webhook 三件套/db 列名/建 hook 鉴权参数均卡派生。
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
        _hcfg = get_hosting_provider_config(provider)
        # 2026-11-22 修：基址不含 "/webhook/" 段时（裸隧道基址即此形态）旧写法整段
        # 不执行 → 平台 hook 落到 / 而非 /webhook/<provider>，回调必然 404。
        # 统一走「按平台卡重建」（同 config_store 的单一来源），基址写不写路径都对。
        from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider as _rebuild_wh_url
        webhook_url = _rebuild_wh_url(webhook_url, provider)

        # Issue #372: 路径 B 支持——无全局 bot token 时用用户 token + 随机密钥
        # Issue #3354: 刚建仓时 VCS 侧可能尚未就绪（find/setup webhook 404），对
        # 「仓库不存在或无权访问」类时序性错误做有限退避重试（3 次，5s/15s/45s）；
        # 权限/限流/参数类错误快速失败，避免误伤真实缺权场景。
        import secrets as _secrets
        _repo_key = to_repo_key(full_name, provider=provider)
        _create_global_bot_token = _hcfg["bot_token"]
        _use_path_b = resolve_use_path_b(_hcfg, _create_global_bot_token)
        # GitHub 建 hook 用所有者令牌（该方言只允许仓库 admin 建 webhook）
        _owner_webhook = _owner_webhook_mode(_hcfg, _use_path_b)
        _webhook_secret = resolve_hosting_webhook_secret(
            generate=lambda: _secrets.token_urlsafe(32))
        _retry_delays = _HOST_AFTER_CREATE_RETRY_DELAYS
        _max_attempts = len(_retry_delays) + 1
        _attempts = 0
        _hook_id = 0
        _hook_rebuilt = False
        _last_code = "host_failed"
        _last_err = None
        _reuse_failed = ""
        _webhook_verified = None
        _wh_token = api_token
        for _idx in range(_max_attempts):
            _attempts = _idx + 1
            try:
                # P2-7: 路径 A 用 bot token，路径 B 用用户 token。方言强制 B（如 gitlab_v4）时
                # 即便配了全局 bot token 也不能拿它当 webhook 密钥——PAT 会随
                # X-Gitlab-Token 外泄给项目维护者，且 DB 侧密钥为空会让投递全 404。
                _path_token = api_token if _use_path_b else (_create_global_bot_token or api_token)
                # github_web（_owner_webhook）：查/建 hook 需要仓库 admin，GitHub 上的
                # 平台机器人通常只有 push（POST /hooks 被伪造成 404），因此无论路径 A/B
                # 都用提交者（仓库所有者）令牌；其它方言沿用 _path_token 的选择。
                _wh_token = api_token if _owner_webhook else _path_token
                existing_id = _hcfg["find_webhook"](_wh_token, owner, repo_name, webhook_url)
                wh_col = _hcfg["db_token_field"]
                _bot_token_col = _hcfg["db_bot_token_field"]
                if existing_id:
                    # Issue #5374 S1：复用/重建判定收敛到 resolve_webhook_reuse（唯一实现）。
                    # owner 模式库内有密钥 → 原样沿用（禁止轮换）；无密钥 → 删旧重建；
                    # 删旧失败 → 结构化失败，绝不静默复用（静默复用 = 该仓继续全量 403）。
                    _reuse = resolve_webhook_reuse(
                        _hcfg, _repo_key, existing_id, _owner_webhook,
                        remove_args=(_wh_token, owner, repo_name),
                        actor_user_id=user.get("id") or 0,
                        webhook_url=webhook_url)
                    existing_id = _reuse["hook_id"]
                    _webhook_secret = _reuse["secret"]
                    # CS2-04：rebuild 分支的旧 hook 已被 resolve 删掉，随后由本入口建新 hook——
                    # 留痕必须记 after_rebuild，否则审计写「no_existing_hook」与事实相反。
                    _hook_rebuilt = _reuse_rebuilt(_reuse)
                    _webhook_verified = _reuse.get("verified")
                    if _reuse["action"] == WEBHOOK_REUSE_ERROR:
                        _reuse_failed = _host_error_text("webhook_mismatch")
                        raise RuntimeError(
                            f"create_new_repo: webhook reuse failed ({_reuse['reason']}) "
                            f"hook={_reuse['hook_id']}")
                if existing_id:
                    # P1-2: 路径 B 成功时写空串（不写 stale 用户 token），webhook 验证依赖 webhook_secret
                    _db_wh_token = ""  # 2026-12-19：平台 hook 凭据列不再写任何访问凭据
                    user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=existing_id,
                        **{wh_col: _db_wh_token, _bot_token_col: (_create_global_bot_token if not _use_path_b else "")},
                        host_user_id=(user["id"] if _use_path_b else 0), webhook_secret=_webhook_secret,
                        # Issue #4241：落盘本次实际注册地址（漂移判定基线）
                        webhook_url=webhook_url)
                    _hook_id = existing_id
                else:
                    hook_id = _hcfg["setup_webhook"](
                        _wh_token, owner, repo_name, webhook_url,
                        **_hcfg["setup_webhook_kwargs"](_webhook_secret, _wh_token, _owner_webhook))
                    # CS8-05：首建 hook 也要留痕（resolve 的 create 分支在此路径不可达）
                    _audit_hook_created(_repo_key, provider, hook_id,
                                        user.get("id") or 0, entry="create_new_repo",
                                        after_rebuild=_hook_rebuilt)
                    # P1-2: 路径 B 成功时写空串（不写 stale 用户 token），webhook 验证依赖 webhook_secret
                    _db_wh_token = ""  # 2026-12-19：平台 hook 凭据列不再写任何访问凭据
                    user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=hook_id,
                        **{wh_col: _db_wh_token, _bot_token_col: (_create_global_bot_token if not _use_path_b else "")},
                        host_user_id=(user["id"] if _use_path_b else 0), webhook_secret=_webhook_secret,
                        # Issue #4241：落盘本次实际注册地址（漂移判定基线）
                        webhook_url=webhook_url)
                    _hook_id = hook_id
                user_db.mark_user_repo_join(user["id"], _repo_key, is_join=True, is_admin=True)
                break
            except Exception as e:
                _last_err = e
                _last_code = _classify_host_failure(
                    e, _hcfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
                if _idx < len(_retry_delays) and _last_code in _HOST_AFTER_CREATE_RETRYABLE:
                    log.warning(
                        f"create_new_repo: host attempt {_attempts}/{_max_attempts} failed "
                        f"({_last_code}), retry in {_retry_delays[_idx]}s: {e}")
                    _host_after_create_sleep(_retry_delays[_idx])
                    continue
                break

        if not _hook_id:
            # Issue #3354: 终态失败——具体原因 + 重试次数写入 host_error，host_status 维持
            # 失败态（webhook 未建立），前端可据此展示「托管失败，点击重试」。
            # Issue #671: 失败也兜底注册最小 managed_repos 行（幂等），保证进入注册链路，
            # 用户可经 repair-host 自愈（未注册仓 repair-host 会 403）。
            _retry_count = max(0, _attempts - 1)
            _last_text = _host_error_text_for(_last_code, _last_err)
            _rate_limited = _last_code == "rate_limited"
            if _rate_limited:
                # Issue #6160：限流文案已含等待时长，不追加「已重试 N 次」偏移口径
                _host_err = _last_text
                _retry_after = _upstream_retry_after(_last_err)
            else:
                _host_err = f"{_reuse_failed or _last_text}（已重试 {_retry_count} 次）"
            # Issue #5374 S1：删旧失败是「密钥不一致」而非「hook 缺失」——后者会让人
            # 以为补建即可，前者必须显式暴露给前端（本次未写入任何密钥）。
            _fail_status = "webhook_mismatch" if _reuse_failed else "webhook_missing"
            _fail_step = "webhook_mismatch" if _reuse_failed else "create_webhook"
            log.warning(f"create_new_repo: host failed after {_attempts} attempts: {_host_err}")
            try:
                user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=None,
                                         dev_scene=None, bot_username=None)
                user_db.mark_user_repo_join(user["id"], _repo_key, is_join=True, is_admin=True)
                user_db.set_host_status(_repo_key, _fail_status, _fail_step, _host_err)
            except Exception as _reg_e:
                log.warning(f"create_new_repo: fallback registration failed: {_reg_e}")
            # Issue #7632：托管失败出口一次上游对账（带冷却，吞错，不改原始失败结论）。
            _post_failure_reconcile(_repo_key, provider, owner, repo_name,
                                    _wh_token, webhook_url, _host_err)
            _result = {"repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name, "provider": provider,
                       "hosted": False, "host_status": _fail_status, "host_error": _host_err,
                       "retry_count": _retry_count,
                       "message": f"仓库已创建，但托管失败: {_host_err}"}
            if _rate_limited:
                # Issue #6160：限流可重试，附带等待秒数供前端/调用方退避
                _result["retryable"] = True
                _result["retry_after"] = _retry_after
            return _result

        try:
            from src.api.session_store import ensure_default_agent_sessions
            ensure_default_agent_sessions(_repo_key)
        except Exception as _se:
            log.warning(f"create_new_repo: ensure_default_agent_sessions failed: {_se}")
        # Issue #3354: 重试后成功需清掉历史失败诊断，保证工作台显示已托管。
        try:
            user_db.set_host_status(_repo_key, "")
        except Exception:
            pass
        try:
            _fetch_and_cache(user["id"], api_token, provider)
        except Exception:
            pass
        return {"repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name, "provider": provider,
                "hosted": True, "webhook_id": _hook_id,
                "webhook_verified": _webhook_verified,
                "web_url": _repo_web_url(to_repo_key(full_name, provider=provider)),
                "message": "仓库创建并托管成功"}

    return {"repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name, "provider": provider, "hosted": False, "message": "仓库创建成功",
                "web_url": _repo_web_url(to_repo_key(full_name, provider=provider))}


def _bound_repo_bot_username(repo_key: str, bot_token: str,
                             known_login: str = "") -> str:
    """Issue #3427（复审）：仓库级显式绑定 bot 的 username。

    优先读绑定接口已校验持久化的 managed_repos.bot_username；known_login 为
    解析器 probe 已取得的 login（GET /user 一次），命中即复用，避免对同一
    token 再发一次上游请求；均无时用绑定 token 调上游 verify_token 取 login
    （与 bind 接口同口径）。均失败返回空串——不回退全局 bot username
    （避免邀请/落库错误 bot）。
    """
    try:
        from src.domains.mgmt.user.db import get_managed_repo_bot_username
        _u = get_managed_repo_bot_username(repo_key)
        if _u:
            return _u
    except Exception as e:
        log.warning(f"_bound_repo_bot_username: db read failed repo={repo_key}: {type(e).__name__}")

    def _persist(_login: str) -> None:
        # 与 bind 接口同口径持久化（best-effort），后续读直接命中 DB
        try:
            from src.domains.mgmt.user.db import update_managed_repo_bot_username
            if not update_managed_repo_bot_username(repo_key, _login):
                log.debug(f"_bound_repo_bot_username: persist skipped repo={repo_key}")
        except Exception as _pe:  # noqa: BLE001
            log.debug(f"_bound_repo_bot_username: persist failed repo={repo_key}: {_pe}")

    if known_login:
        _persist(known_login)
        return known_login
    if bot_token:
        try:
            from src.kernel.token_resolver import create_provider_from_repo_key
            _info = create_provider_from_repo_key(repo_key).verify_token(bot_token)
            _login = (_info.get("login") or "") if isinstance(_info, dict) else ""
            if _login:
                _persist(_login)
            return _login
        except Exception as e:  # noqa: BLE001
            log.warning(f"_bound_repo_bot_username: verify_token failed repo={repo_key}: {type(e).__name__}")
    return ""


def _try_github_bot_collaborator(user_token: str, bot_token: str, bot_username: str,
                                 owner: str, repo: str) -> dict:
    """尝试将 GitHub bot 加入仓库维护者，返回结果信号给前端。

    流程：
    1. 用 bot token 调 GET /repos/{owner}/{repo}，看 permissions 判断 bot 当前权限
    2. 权限够（maintain/admin/push）→ 直接返回 ok
    3. 权限不够但已是 collaborator（有 pull）→ 用用户 token PUT 升级为 maintain（无需邀请）
    4. 不是 collaborator → 用用户 token 邀请 → bot token accept → 再查权限

    Issue #372 §16.3: 整个函数体包 try/except，bot_token 无效时不抛异常，
    返回 {"bot_status": "error"} 供调用方降级到路径 B。
    """
    if not bot_token or not bot_username:
        return {"bot_collaborator_needed": True, "bot_username": "", "bot_status": "not_configured"}

    try:
        from src.domains.mgmt.user.repo_manager import add_github_collaborator, accept_github_invite, get_github_repo_permissions

        # 0. 用 bot token 查自己对该仓库的权限
        perms = get_github_repo_permissions(bot_token, owner, repo)
        if perms and (perms.get("admin") or perms.get("maintain") or perms.get("push")):
            log.info(f"GitHub bot {bot_username} has sufficient permissions in {owner}/{repo}: {perms}")
            return {"bot_collaborator_needed": False, "bot_username": bot_username, "bot_status": "ok"}

        # 权限不够或不是 collaborator → 尝试用用户 token 升级/邀请
        if user_token:
            added = add_github_collaborator(user_token, owner, repo, bot_username, "push")
            if added:
                perms_after = get_github_repo_permissions(bot_token, owner, repo)
                if perms_after and (perms_after.get("admin") or perms_after.get("maintain") or perms_after.get("push")):
                    log.info(f"GitHub bot {bot_username} permissions upgraded to {perms_after}")
                    return {"bot_collaborator_needed": False, "bot_username": bot_username, "bot_status": "ok"}

                accepted = accept_github_invite(bot_token, owner, repo)
                if accepted:
                    perms_final = get_github_repo_permissions(bot_token, owner, repo)
                    if perms_final and (perms_final.get("admin") or perms_final.get("maintain") or perms_final.get("push")):
                        log.info(f"GitHub bot {bot_username} permissions after accept: {perms_final}")
                        return {"bot_collaborator_needed": False, "bot_username": bot_username, "bot_status": "ok"}

                log.info(f"GitHub bot {bot_username} invite sent but accept/perm not effective (accepted={accepted})")
                return {"bot_collaborator_needed": True, "bot_username": bot_username,
                        "bot_status": "invite_pending",
                        "bot_invite_url": f"https://github.com/{owner}/{repo}/settings/access"}
            else:
                return {"bot_collaborator_needed": True, "bot_username": bot_username,
                        "bot_status": "add_failed",
                        "bot_invite_url": f"https://github.com/{owner}/{repo}/settings/access"}
        else:
            return {"bot_collaborator_needed": True, "bot_username": bot_username,
                    "bot_status": "insufficient_permission" if (perms and perms.get("pull")) else "not_configured",
                    "bot_invite_url": f"https://github.com/{owner}/{repo}/settings/access"}
    except Exception as e:
        log.warning(f"_try_github_bot_collaborator: error (bot_token may be invalid): {e}")
        return {"bot_collaborator_needed": True, "bot_username": bot_username, "bot_status": "error"}


# Issue #4169：上游错误分流抽到共享模块（scenes 分支端点复用同一口径），
# 私有名保留模块级别名以兼容既有内部引用，行为零变更。
_UPSTREAM_CODE_RE = _vcs_error_map._UPSTREAM_FAILED_CODE_RE

_upstream_status_code = _vcs_error_map.upstream_status_code

_host_502_detail = _vcs_error_map.host_502_detail

# Issue #6160：429 限流的统一 detail + Retry-After 解析 + 频率文案（三入口共用）。
_host_rate_limited_detail = _vcs_error_map.host_rate_limited_detail

_upstream_retry_after = _vcs_error_map.upstream_retry_after

_rate_limited_message = _vcs_error_map.rate_limited_message


def _post_failure_reconcile(repo_key: str, provider: str, owner: str, repo_name: str,
                            webhook_token: str, webhook_url: str, reason: str) -> None:
    """Issue #7632：托管/修复失败出口的一次上游对账（吞错，不影响原失败响应）。

    先落失败诊断再调用本函数——对账成功时会把状态覆盖为更准确的结论（复用 /
    上游确认无 hook），对账无法判定则维持调用方已落的失败态。
    """
    try:
        from src.domains.mgmt.user.webhook_alignment import reconcile_after_host_failure
        _outcome = reconcile_after_host_failure(
            repo_key, token=webhook_token or "", owner=owner, repo=repo_name,
            webhook_url=webhook_url or "", reason=reason or "",
            cool_unknown=True)
        log.info(f"host failure reconcile: {repo_key} provider={provider or '-'} "
                 f"outcome={_outcome.get('action')}")
    except Exception as _re:  # noqa: BLE001 - 对账失败不影响失败响应主链
        log.warning(f"host failure reconcile failed ({repo_key}, "
                    f"provider={provider or '-'}): {_re}")


def _host_status_marker(repo_key: str, scope: str = "host_repo"):
    """返回托管诊断落库助手（失败仅告警，不阻断主流程；Issue #2126）。

    Issue #3427：走 upsert_host_status（注册仓 UPDATE / 未注册仓仅记结构化
    warning——诊断不落 managed_repos 主表，避免污染 managed_repo_exists 判定）。
    """
    def _mark(status: str, step: str = "", error: str = ""):
        try:
            from src.domains.mgmt.user.db import upsert_host_status
            upsert_host_status(repo_key, status, step, error)
        except Exception as e:
            log.warning(f"{scope}: set host_status={status} failed: {e}")
    return _mark


def _host_owner_conflict(repo_key: str, user: dict, org_id: str = "") -> None:
    """托管归属前置校验（Issue #3580 G2 方案 A / 对齐 PR #1854）。

    已托管且 host_user_id 指向他人、或 org_id 属于别的组织 → 403。
    同一用户/同一组织重复托管视为幂等重入（继续走后续流程，不额外建 hook）；
    历史路径 A 托管（host_user_id 为空）不拦，保持存量语义。
    """
    from src.domains.mgmt.user.db import get_managed_repo_owner_row_strict

    # Issue #7632 复审 P2：读失败必须与「没有这一行」区分开——DB 抖动时把
    # 「不可判定」当「无托管人」会直接放行一次托管。这里翻成 503（retryable）。
    try:
        row = get_managed_repo_owner_row_strict(repo_key)
    except Exception as _e:  # noqa: BLE001 - 归属不可判定即拒绝
        log.warning(f"host owner conflict: ownership lookup failed ({repo_key}): {_e}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
            "message": "暂时无法确认该仓库的托管归属，请稍后重试",
            "retryable": True})
    if not row:
        return
    uid = str((user or {}).get("id") or "")
    row_uid = str(row.get("host_user_id") or "")
    # Issue #7632：归属证据三档——托管行 org_id / organization.org_repo_key /
    # 该仓上游仓库管理员/组织所有者（admin/owner，比解除托管的 maintainer 阈值更严）；
    # 三档都不成立才 403。
    if row_uid and row_uid not in ("0", "None") and uid and row_uid != uid:
        # 三档归属证据任一成立即放行（组织 owner/admin / 组织载体仓 / 该仓 VCS admin/owner）；
        # 普通成员、跨组织维持 403。
        if not _repo_takeover_override(user, repo_key):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_HOSTED_BY_OTHER",
                "message": "该仓库已由其他账号托管；如需转移请先解除托管"})
    row_org = str(row.get("org_id") or "")
    cur_org = "" if org_id in (None, "", 0, "0") else str(org_id)
    if row_org and cur_org and row_org != cur_org:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "REPO_HOSTED_BY_OTHER_ORG",
            "message": "该仓库已由其他组织托管；如需转移请先在原组织解除托管"})


def _gitlab_host_precheck(provider: str, owner: str, repo_name: str, api_token: str) -> None:
    """GitLab 托管前置校验（对齐 PR #1854，方案 A）。

    GitLab 的 `/user` 只返回 username（没有 login 字段），也没有 v5 的
    collaborators/permission 端点，所以不能复用 v5 段。这里走 provider 端口：
    verify_token 取 username → get_collaborator_permission
    （/projects/{path}/members/all/{uid}）判 access_level >= 40（Maintainer）。

    失败语义与 v5 段一致：身份取不到/通道异常 → 502，权限不足 → 403。
    """
    from src.domains.mgmt.vcs import create_provider

    try:
        prov = create_provider(provider)
        info = prov.verify_token(api_token) or {}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - 上游/凭据异常统一 502，原文只落日志
        log.warning(f"host_repo gitlab identity failed: {e}")
        if _classify_host_error(e) == "rate_limited":
            # Issue #6160：429 限流独立分档，与托管其它方言口径一致
            raise _host_failure_exception("gitlab_identity", e, "rate_limited")
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "GITLAB_IDENTITY_FAILED",
            "message": "无法获取 GitLab 用户身份，请确认 PAT 有效且具备 api scope"})
    login = str((info or {}).get("username") or (info or {}).get("login") or "").strip()
    if not login:
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "GITLAB_IDENTITY_FAILED",
            "message": "无法获取当前用户身份"})
    if login.lower() == str(owner or "").lower():
        return
    try:
        perm = prov.get_collaborator_permission(api_token, owner, repo_name, login) or {}
    except Exception as e:  # noqa: BLE001
        log.warning(f"host_repo gitlab permission check failed ({owner}/{repo_name}): {e}")
        if _classify_host_error(e) == "rate_limited":
            # Issue #6160：协作者权限接口 429 走统一频率文案（优先 Retry-After）
            raise _host_failure_exception("gitlab_permission", e, "rate_limited")
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "GITLAB_PERMISSION_CHECK_FAILED",
            "message": "无法读取该 GitLab 仓库的成员权限"})
    if not isinstance(perm, dict):
        perm = {}
    try:
        level = int(perm.get("access_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if level < 40:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "无权限托管该仓库：需要 Maintainer 及以上权限"})


def _v5_host_precheck(provider: str, owner: str, repo_name: str, api_token: str,
                      user: dict, fail_record=None) -> None:
    """v5 方言（gitcode/gitee）托管前置校验：身份 + 仓库管理员权限。

    原 host_repo 内联段（Issue #383/#395 错误分流）抽成函数，只做机械搬移，
    语义与报文逐字不变；新增 GitLab 方言后由调用点按 _dialect 分派。
    Issue #3427：可选 fail_record（host_repo 的 _fail_record）——预检各失败出口
    在函数内按分流码落 host_error（未注册仓仅记结构化 warning，不落主表），调用方无需再包一层。
    """
    from src.domains.mgmt.user.repo_manager import _check_collaborator_admin, _req
    # B 批（2026-11-13）：v5 API 基址从平台卡派生（gitee/gitcode 同方言不同域）；
    # 原硬编码 https://gitcode.com/api/v5 会让 gitee 仓的预检打错平台。
    from src.domains.runtime.public import get_platform_card as _gpc_host
    _pc_host = _gpc_host(provider)
    _v5_base = ((_pc_host.api_base if _pc_host is not None else "")
                or "https://gitcode.com/api/v5").rstrip("/")
    try:
        def _get_user(token):
            return _req("GET", f"{_v5_base}/user", token)
        user_data = with_oauth_token(user, provider, _get_user)
        current_user = user_data.get("login", "")
        if not current_user:
            raise HTTPException(status_code=502, detail={"code": 502, "message": "无法获取当前用户身份"})

        if current_user == owner:
            is_admin = True
        else:
            def _check_admin(token, _owner=owner, _repo=repo_name, _cu=current_user):
                # P1-1 返工: 直接调 _req 绕过 _check_collaborator_admin 的 except RuntimeError: return False，
                # 让原始 401/403 RuntimeError 穿透到 with_oauth_token 触发刷新重试。
                import urllib.parse as _up
                _perm_url = f"{_v5_base}/repos/{_owner}/{_up.quote(_repo, safe='')}/collaborators/{_up.quote(_cu, safe='')}/permission"
                _data = _req("GET", _perm_url, token)
                _access_level = 0
                try:
                    _access_level = int(_data.get("access_level", 0) or 0)
                except (TypeError, ValueError):
                    pass
                if _access_level >= 40:
                    return True
                if str(_data.get("permission", "") or "").lower() == "admin":
                    return True
                _perm = _data.get("permissions") or {}
                return bool(_perm.get("admin")) if isinstance(_perm, dict) else False
            is_admin = with_oauth_token(user, provider, _check_admin)

        if not is_admin:
            raise HTTPException(status_code=403, detail={"code": 403, "error_code": "PERMISSION_DENIED", "message": "无权限托管该仓库：请使用该仓库所有者的凭据，或授予机器人管理员权限后再试"})
    except HTTPException as _he:
        # Issue #3427：权限/422 等失败出口也写 host_error（未注册仓仅记结构化 warning）
        if fail_record is not None:
            fail_record("precheck_permission", _host_http_error_code(getattr(_he, "detail", None)), "partial")
        raise
    except RuntimeError as e:
        # Issue #383/#395: 上游 RuntimeError 分流——含内部 API URL 的原文不得透出给用户。
        # Issue #6160: 统一以 _classify_host_error(e) 为唯一分类源；429 限流不再落
        # upstream_unavailable + 502，而是 429 + Retry-After，避免用户误判平台故障并连点。
        # _req 报文格式固定：GitCode API {method} {url} failed ({code}): {text}
        log.warning(f"host_repo upstream failed: {e}")
        _class = _classify_host_error(e)
        if _class == "repo_not_found":
            # 仓库不存在/无权访问（业务语义 404，而非网关故障 502）
            if fail_record is not None:
                fail_record("precheck_permission", "repo_not_found", "partial")
            raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库不存在或无权访问"})
        if _class == "permission_denied":
            # token 失效/无权（with_oauth_token 已做刷新重试，仍失败说明凭据或权限不足）
            # FR-5.2: 401/403 返回 TOKEN_PERMISSION_INSUFFICIENT 供前端映射
            if fail_record is not None:
                fail_record("precheck_permission", "permission_denied", "partial")
            raise HTTPException(status_code=403, detail={"code": 403, "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
                "message": "Token 权限不足或已过期，请更新后重试或改用 OAuth"})
        if _class == "rate_limited":
            # 账号级限流：对外 429 + 统一频率文案（优先上游 Retry-After，缺省 60s）
            _retry_after = _upstream_retry_after(e)
            if fail_record is not None:
                # 复审 CS2-05 第 4 轮：本次异常就在手上，落库文案必须与响应体同源。
                # 回调契约：`(step, code, status, err=None)`；仓内调用方
                # （host_repo 的 _fail_record、org_provisioning 的 lambda）均兼容 4 参。
                fail_record("precheck_permission", "rate_limited", "partial", e)
            raise HTTPException(
                status_code=429,
                detail=_host_rate_limited_detail(
                    "gitcode_user_permission", e,
                    message=_host_rate_limited_text(e),
                    retry_after=_retry_after, step="precheck_permission"),
                headers={"Retry-After": str(_retry_after)})
        if fail_record is not None:
            fail_record("precheck_permission", "upstream_unavailable", "partial")
        raise HTTPException(status_code=502, detail=_host_502_detail("gitcode_user_permission", e))
    except Exception as e:
        # Issue #383/#395: 兜底不拼接上游原文（防泄露内部 URL/报文），原文仅落日志
        log.warning(f"host_repo upstream failed: {e}")
        if fail_record is not None:
            fail_record("precheck_permission", "upstream_unavailable", "partial")
        raise HTTPException(status_code=502, detail=_host_502_detail("gitcode_user", e))


def _gitcode_webhook_502_detail(code: int, owner: str = "", repo_name: str = "") -> dict:
    """GitCode webhook 创建失败的结构化 502（401=token 失效 / 404=仓库不存在）。"""
    if code == 401:
        return {
            "code": 502, "error_code": "WEBHOOK_TOKEN_INVALID",
            "message": "GitCode 登录已失效，请重新绑定/登录 GitCode 后重试",
            "host_status": "webhook_missing", "missing": ["webhook"], "step": "create_webhook",
        }
    _target = f"{owner}/{repo_name}" if owner and repo_name else "该仓库"
    return {
        "code": 502, "error_code": "REPO_NOT_FOUND",
        "message": f"仓库 {_target} 不存在于 GitCode，请确认仓库所属平台与托管账号平台一致",
        "host_status": "webhook_missing", "missing": ["webhook"], "step": "create_webhook",
    }


# Issue #2126: 路径 B 降级（全局 bot 不可用）统一诊断文案
_HOST_PATH_B_FALLBACK_TEXT = "全局 bot 不可用，已切换为用户令牌模式"

# Issue #2126: 托管失败原因统一分类与可读文案（诊断落库/返回前端均使用，不含 token/内部 URL）
_HOST_ERROR_TEXT = {
    "permission_denied": "权限不足：请使用仓库所有者凭据，或授予机器人管理员权限",
    "repo_not_found": "仓库不存在或无权访问",
    # 复审 CS2-05：本表在 import 期求值，写成 `_rate_limited_message()` 会把
    # 「请 1 分钟后重试」冻结成常量；上游 Retry-After=120 时响应体说 2 分钟、
    # 落库的 host_error 却说 1 分钟。带真实分钟数的文案只走 `_host_error_text_for(code, err)`，
    # 本表给出的是「不含等待时长」的通用频率文案。
    "rate_limited": "操作过于频繁，请稍后重试",
    "upstream_unavailable": "代码托管平台暂时不可用，请稍后重试",
    "token_missing": _CREDENTIAL_ERROR_MESSAGES["TOKEN_MISSING"],
    # Issue #3427：凭据读侧分层错误码（host_error 落库与前端渲染共用）
    "token_decrypt_failed": "凭据密文解密失败（密钥变更或密文损坏），请重新绑定 Bot Token 或重新 OAuth 绑定",
    "token_rejected_upstream": "凭据已被上游平台拒绝（401，已失效或被吊销），请重新生成 PAT 并绑定",
    # Issue #5472：失败话术分层——凭据失效可由平台自动修复，不再引导无效的「修复托管」；
    # 确实无权限才要求用户授权；上游不可用只提示稍后重试。
    "credential_invalid_auto_fixable": "机器人凭据已失效（令牌被吊销或机器人已离开仓库），重新托管/修复会自动清理旧凭据并重新邀请机器人",
    "permission_denied_user_action": "当前账号对仓库权限不足：请使用仓库所有者凭据，或授予机器人管理员权限",
    "webhook_url_missing": "webhook_url 未配置，请先配置服务公网地址",
    "webhook_failed": "webhook 创建失败，请检查权限后重试",
    # 建 webhook 是仓库管理员动作：GitHub 只允许仓库 admin 创建 hook，
    # 机器人只有 push 时上游返回 404（伪装成“仓库不存在”）。
    "webhook_permission_denied": "webhook 创建失败：机器人/凭据对仓库没有管理员权限（GitHub 仅允许仓库管理员创建 webhook），请将机器人提升为 Admin 或使用仓库所有者令牌后重试",
    # GitHub 方言：/hooks 401 = 凭据失效/授权范围不足，重新授权即可，不是“提权”
    "webhook_credential_expired": "托管凭据已被上游拒绝（401，已失效或缺少 webhook 管理授权），请重新登录/重新授权该平台账号后重试",
    # 2026-12-19 路径 B 定案：gitcode/gitee 用提交者本人凭据建 hook，403 = 本人无该仓 hook 权限
    "webhook_permission_denied_owner": "托管失败：当前账号对该仓库没有 webhook 管理权限（平台按提交者本人身份建 hook）。请用仓库管理员账号托管，或请仓库管理员为你的账号开通 hooks 权限后重试",
    "webhook_lost": "webhook 已被删除或丢失，请使用一键修复重建",
    # Issue #5374 S1：复用判定要求删旧重建但删不掉 → 库内密钥与上游 hook 必然不一致。
    # 此时不写 secret、不写 token（写了只会让该仓静默全量 403），必须响亮失败。
    "webhook_mismatch": "webhook 验签密钥与仓库平台不一致：旧 hook 无法替换（多为权限不足），本次未写入密钥，请检查仓库管理员权限后重新托管/修复",
    "bot_failed": "bot 加入项目失败，请检查邀请权限",
    "host_failed": "托管流程未完成，请稍后重试或使用一键修复",
}


def _host_error_text(code: str) -> str:
    return _HOST_ERROR_TEXT.get(code or "", _HOST_ERROR_TEXT["host_failed"])


def _host_error_text_for(code: str, err_or_data=None) -> str:
    """失败码 → 用户文案：限流按本次 Retry-After 渲染，其余沿用稳定文案（Issue #6160）。

    复审 CS2-05：`rate_limited` 的分钟数只能来自本次失败的上游异常/响应头。拿不到异常时
    回落不带分钟数的通用频率文案，不编造等待时长——否则落库的 `host_error` 会与
    429 响应体的真实分钟数分叉（诊断提示刷新后自相矛盾）。
    """
    if code == "rate_limited":
        if err_or_data is None:
            return _HOST_ERROR_TEXT["rate_limited"]
        return _host_rate_limited_text(err_or_data)
    return _host_error_text(code)


def _host_rate_limited_text(err_or_data=None) -> str:
    """429 限流的统一文案：按 Retry-After 换算分钟，缺失兜底 1 分钟（Issue #6160）。"""
    return _rate_limited_message(_upstream_retry_after(err_or_data))


#: 路径 A 清不掉 stale secret 时的唯一文案（CS1-14：此前在 2 处各写一遍）
_WEBHOOK_CLEAR_FAILED_TEXT = "仓库已托管但旧验签密钥未清除，投递将持续 403，请重试托管"


def _webhook_mismatch_http(message: str = "") -> HTTPException:
    """502 WEBHOOK_MISMATCH 的唯一构造点（CS1-14）。

    判据收口：删旧 hook 失败 / 自愈重建失败 / 库内密钥与上游不一致，三条路径都归到
    同一个可判定错误体（status + error_code + host_status + missing + step）。
    """
    return HTTPException(status_code=502, detail={
        "code": 502, "error_code": "WEBHOOK_MISMATCH",
        "message": message or _host_error_text("webhook_mismatch"),
        "host_status": "webhook_mismatch", "missing": ["webhook"],
        "step": "webhook_mismatch"})


def _secret_clear_failed_http() -> HTTPException:
    """502 WEBHOOK_SECRET_CLEAR_FAILED 的唯一构造点（CS1-14）。"""
    return HTTPException(status_code=502, detail={
        "code": 502, "error_code": "WEBHOOK_SECRET_CLEAR_FAILED",
        "message": _WEBHOOK_CLEAR_FAILED_TEXT,
        "host_status": "webhook_mismatch", "missing": ["webhook"],
        "step": "clear_webhook_secret"})


def _reuse_rebuilt(reuse: dict) -> bool:
    """统一“本次是否在复用入口重建了 hook”判定（resolve 的 rebuild 或 ping 自愈）。"""
    return reuse.get("action") == WEBHOOK_REUSE_REBUILD or bool(reuse.get("rebuilt"))


def _apply_webhook_reuse(hcfg, repo_key: str, existing_id, owner_webhook, *,
                         remove_args=None, remove_args_provider=None,
                         verify_args_provider=None,
                         stored_secret=None, actor_user_id="", mark=None,
                         entry: str = "host_repo", webhook_url: str = ""):
    """调用唯一复用判定，并把 `error` 分支收口成结构化 502（CS1-01/CS1-14）。

    四个托管入口此前各自「调 helper + 判 error + 拼 502」，同一语义多份实现；
    这里只保留调用与标记（`mark` 由入口注入自己的状态写入口）。
    """
    reuse = resolve_webhook_reuse(
        hcfg, repo_key, existing_id, owner_webhook, stored_secret=stored_secret,
        remove_args=remove_args, remove_args_provider=remove_args_provider,
        verify_args_provider=verify_args_provider,
        actor_user_id=actor_user_id, webhook_url=webhook_url)
    if reuse["action"] == WEBHOOK_REUSE_ERROR:
        if callable(mark):
            mark("webhook_mismatch", "webhook_mismatch", _host_error_text("webhook_mismatch"))
        log.warning(f"{entry}: webhook reuse failed ({reuse['reason']}) repo={repo_key} "
                    f"hook={reuse['hook_id']}, nothing written")
        raise _webhook_mismatch_http()
    return reuse


def _audit_hook_created(repo_key: str, provider: str, hook_id, actor_user_id,
                        *, entry: str, after_rebuild: bool = False) -> None:
    """首次托管在上游建 hook 的留痕（CS8-05：path A/路径 B 首建此前 0 行）。

    `resolve_webhook_reuse` 的 create 分支只在 `existing_id` 为空时返回，而四个入口
    都只在「已有 hook」块内调用它 → 首建永远拿不到那一行，故在建 hook 成功后统一补。
    detail 只记结构，不含密钥值。
    """
    audit_webhook_write("webhook.rebuild", {
        "repo_key": repo_key, "provider": provider,
        "hook_id": int(hook_id or 0), "action": "create",
        # CS2-04：rebuild 之后也会走到入口的建 hook 分支（旧 hook 刚被删），此时
        # 「原本没有 hook」与事实相反；reason 必须区分「新建 / 替换」，否则归因错误。
        "reason": f"{entry}:{'after_rebuild' if after_rebuild else 'no_existing_hook'}"},
        actor_user_id=actor_user_id)


def _host_fail_step(detail, default: str = "precheck_permission") -> str:
    """托管失败的阶段名：优先沿用 detail.step（如 owner_token / token_missing）。

    HTTP 类失败若一律标 precheck_permission，真实卡点（缺令牌、hook 建不起来）就被
    掩盖成「预检没过」，前端修复入口按 stage 给出的指引也会跑偏。
    """
    return str(detail.get("step")) if isinstance(detail, dict) and detail.get("step") else default


def _validate_and_maybe_invalidate_rc(provider: str, token: str, owner: str,
                                      repo_name: str, bot_username: str,
                                      repo_key: str, log_prefix: str) -> dict:
    """校验仓库级 bot 权限，仅明确失效才清理（Issue #5472）。

    三处入口（GitHub 托管 / 通用托管 / repair-host）共用同一口径，消除复制块：
    - ``valid``  → 可用，跳过邀请；
    - ``invalid``（401/403/404/权限不足）→ 清理旧凭据**行**（删行 + 清 legacy 列），
      **不撤销上游 PAT**（``revoke_token=False``）。托管/修复属系统自动清理，此时
      令牌可能仍有效或被多仓复用，GitLab 的 ``DELETE /personal_access_tokens/self``
      不可逆，撤销只保留给显式解除托管与人工脚本；
    - ``unknown``（429/5xx/网络/身份不可验）→ **不清理**，由调用方回落邀请/修复，
      避免瞬时故障误删仍有效的凭据。
    返回校验结果 dict（含 usable/state/reason/http_code）。
    """
    from src.domains.mgmt.user.repo_manager import (
        invalidate_repo_bot_credentials as _inval_rc,
        validate_repo_bot_credential as _validate_rc,
    )
    val = _validate_rc(provider, token, owner, repo_name, bot_username)
    state = str(val.get("state") or "")
    if state == "invalid":
        _inval_rc(repo_key, provider, reason=str(val.get("reason") or ""), token=token,
                  revoke_token=False)
    elif state != "valid":
        log.warning(f"{log_prefix}: repo-level bot credential unknown "
                    f"repo={repo_key} reason={val.get('reason')} "
                    f"http={val.get('http_code')} -> keep credential, fall back")
    return val


# Issue #3354: 建仓后自动托管重试退避（秒）——刚建仓 VCS 侧未就绪时消化时序竞态
_HOST_AFTER_CREATE_RETRY_DELAYS = (5, 15, 45)
# 仅「仓库不存在或无权访问」属刚建仓时序性错误；权限/限流/参数类快速失败
_HOST_AFTER_CREATE_RETRYABLE = ("repo_not_found",)


def _host_after_create_sleep(seconds: int) -> None:
    """建仓后重试间隔（托管退避与建仓失败退避共用；独立函数便于测试注入）。"""
    time.sleep(seconds)


_REPO_CREATE_STAGE = "repo_create"
_REPO_CREATE_RETRY_DELAYS = (1, 3)
_REPO_CREATE_KIND_RATE_LIMITED = "rate_limited"
_REPO_CREATE_KIND_TIMEOUT = "timeout"
_REPO_CREATE_KIND_CONNECT = "connect"
_REPO_CREATE_KIND_OTHER = "other"
_REPO_CREATE_RETRY_KINDS = (_REPO_CREATE_KIND_RATE_LIMITED, _REPO_CREATE_KIND_CONNECT)
_REPO_CREATE_RATE_LIMIT_MAX_WAIT = 30
_REPO_CREATE_CONFLICT_ON = (409,)
_REPO_CREATE_CONFLICT_MARKERS = ("already exists", "already been taken", "已存在", "已经存在")
_REPO_CREATE_CONFLICT_MESSAGE = "同名仓库已存在"
_REPO_CREATE_UNCERTAIN_HINT = ("本次可能已建仓：请先确认同名仓库是否存在，再决定是否重建"
                               "（建仓不幂等，直接重试可能产生第二个仓库）")
_REPO_CREATE_TIMEOUT_MARKERS = ("timed out", "timeout")
_REPO_CREATE_CONNECT_MARKERS = ("failed to establish a new connection", "newconnectionerror",
                                "connection refused", "name or service not known",
                                "nodename nor servname", "temporary failure in name resolution",
                                "getaddrinfo")
_REPO_CREATE_INDETERMINATE_MARKERS = ("connection aborted", "connection reset",
                                      "remote end closed", "remotedisconnected",
                                      "server disconnected", "protocolerror", "badstatusline")


def _repo_create_failure_text(err_or_dict) -> str:
    """失败对象 → 用于文本判据的报文（dict 拼 error/detail/message，异常取 str）。"""
    if isinstance(err_or_dict, dict):
        return " ".join(str(err_or_dict.get(k) or "")
                        for k in ("error", "detail", "message"))
    return str(err_or_dict or "")


def _repo_create_is_timeout(err_or_dict) -> bool:
    """超时判据（含「可能已受理」语义：写路径不重试）。"""
    from src.domains.mgmt.user.repo_manager import UpstreamTimeoutError

    if isinstance(err_or_dict, (UpstreamTimeoutError, TimeoutError)):
        return True
    try:
        import requests as _requests
        if isinstance(err_or_dict, _requests.exceptions.Timeout):
            return True
    except Exception:
        pass
    if _upstream_status_code(err_or_dict):
        return False
    _text = _repo_create_failure_text(err_or_dict).lower()
    return any(marker in _text for marker in _REPO_CREATE_TIMEOUT_MARKERS)


def _repo_create_is_connect_failure(err_or_dict) -> bool:
    """连接未建立判据：请求没到达上游，重试不会重复建仓。

    只在确认不是超时之后调用——`requests` 的 ConnectTimeout 同时继承
    ConnectionError 与 Timeout，先判连接会把「可能已受理」当成「未发出」。
    类型同样不能作判据：响应期断连也是 ConnectionError，只看报文特征。
    """
    if _upstream_status_code(err_or_dict):
        return False
    _text = _repo_create_failure_text(err_or_dict).lower()
    if any(marker in _text for marker in _REPO_CREATE_INDETERMINATE_MARKERS):
        return False
    return any(marker in _text for marker in _REPO_CREATE_CONNECT_MARKERS)


def _repo_create_failure_kind(err_or_dict) -> str:
    """建仓失败归类：限流 / 超时 / 连接未建立 / 其它（决定是否重试）。"""
    if _upstream_status_code(err_or_dict) == 429:
        return _REPO_CREATE_KIND_RATE_LIMITED
    if _repo_create_is_timeout(err_or_dict):
        return _REPO_CREATE_KIND_TIMEOUT
    if _repo_create_is_connect_failure(err_or_dict):
        return _REPO_CREATE_KIND_CONNECT
    return _REPO_CREATE_KIND_OTHER


def _repo_create_retry_delay(err_or_dict, kind: str, fallback: int) -> int:
    """一次重试的等待秒数：429 按上游 Retry-After（钳到 1..30），连接未建立按固定退避。"""
    if kind != _REPO_CREATE_KIND_RATE_LIMITED:
        return fallback
    return min(_REPO_CREATE_RATE_LIMIT_MAX_WAIT,
               max(1, _upstream_retry_after(err_or_dict, default=1)))


def _repo_create_conflict_detail(message: str = "", upstream_status: int = 0) -> dict:
    """同名仓库的 409 detail（预检命中与上游冲突共用同一出口）。

    不静默复用同名仓：历史/他人同名仓不能当成本次成果再挂托管（会错绑 webhook）。
    """
    return {
        "code": 409,
        "error_code": "REPO_ALREADY_EXISTS",
        "message": message or _REPO_CREATE_CONFLICT_MESSAGE,
        "upstream": {"stage": _REPO_CREATE_STAGE, "status": upstream_status or None,
                     "retryable": False},
        "retryable": False,
        "retry_hint": ("同名仓库已存在：若这是上次建仓超时/5xx 之后的再次提交，"
                       "说明首次实际已创建，请直接使用该仓库；如需新建请换一个名称"),
    }


def _repo_create_timeout_detail() -> dict:
    """建仓超时的 504 detail：结果不确定，不自动重试。"""
    return {
        "code": 504,
        "error_code": "UPSTREAM_REPO_CREATE_TIMEOUT_UNCERTAIN",
        "message": "建仓请求超时，仓库可能已创建",
        "upstream": {"stage": _REPO_CREATE_STAGE, "status": 0, "retryable": True},
        "retryable": True,
        "retry_hint": _REPO_CREATE_UNCERTAIN_HINT,
    }


def _repo_create_invalid_response_detail() -> dict:
    """构建仓调用返回非仓信息的 502 detail：不当作建仓成功继续走托管。

    契约破坏说明不了建仓是否已落库，因此按不确定态回给调用方（同超时口径）。
    """
    return {
        "code": 502,
        "error_code": "UPSTREAM_REPO_CREATE_INVALID_RESPONSE",
        "message": "建仓接口返回了无法识别的响应",
        "upstream": {"stage": _REPO_CREATE_STAGE, "status": None, "retryable": False},
        "retryable": False,
        "retry_hint": _REPO_CREATE_UNCERTAIN_HINT,
    }


def _repo_create_exc_label(err_or_dict) -> str:
    """日志里的失败类型：异常取类名，上游 err-dict 标明来源形态。"""
    return type(err_or_dict).__name__ if isinstance(err_or_dict, Exception) \
        else "upstream_error_dict"


def _log_repo_create_failure(provider: str, owner: str, name: str, path: str,
                             err_or_dict, attempt: int, duration_ms: float) -> None:
    """建仓失败的结构化 ERROR（trace_id 由 log formatter 自动附加，路由不解析 traceparent）。

    原文一律经 `upstream_error_message()` 脱敏后入日志：query_token 平台的上游 URL
    带 access_token，`str(exc)` 原样落库等于把凭据写进 Loki。
    """
    log.error(
        "repo_create_failed provider=%s owner=%s name=%s path=%s exc=%s upstream_status=%s "
        "attempt=%s duration_ms=%.0f",
        provider, owner or "-", name, path or name,
        f"{_repo_create_exc_label(err_or_dict)}: "
        f"{_vcs_error_map.upstream_error_message(err_or_dict)}",
        _upstream_status_code(err_or_dict),
        attempt, duration_ms)


def _map_repo_create_failure(err_or_dict, provider: str, owner: str, name: str) -> HTTPException:
    """建仓失败 → 语义化 HTTPException（复用 #3922 写路径单点映射，不另立分类）。

    409 与「已存在」文本 → 409、401/403 → 403、其余 4xx 同码透传、5xx 与无码 → 502；
    同名冲突再补 `error_code=REPO_ALREADY_EXISTS`（共享映射的 409 分支只带 code/message）。

    报文先经 `upstream_error_message()` 脱敏再交给共享映射：那边的 WARNING 把 detail
    原样打印，而 query_token 平台的上游 URL 带 access_token，`str(exc)` 落日志等于把
    凭据写进 Loki。状态码单独入参，脱敏不回退冲突/透传的判定。
    """
    _detail = _vcs_error_map.upstream_error_message(err_or_dict)
    _mapped = _vcs_error_map.map_upstream_error(
        _upstream_status_code(err_or_dict), _detail,
        stage=_REPO_CREATE_STAGE,
        conflict_on=_REPO_CREATE_CONFLICT_ON,
        conflict_markers=_REPO_CREATE_CONFLICT_MARKERS,
        conflict_message=_REPO_CREATE_CONFLICT_MESSAGE,
        message="创建仓库被上游拒绝，请检查仓库名与所属空间后重试",
        permission_message=("Token 权限不足或已过期：创建仓库需要在所属空间建仓的权限，"
                            "请更新后重试或改用 OAuth"),
        retry_hint=("可稍后重试；若持续失败，请确认仓库名是否已被占用、"
                    "Token 是否有该空间的建仓权限"),
        log_prefix=f"repo_create {provider} {owner or '-'}/{name}")
    if _mapped.status_code == 409:
        _message = (_mapped.detail or {}).get("message") \
            if isinstance(_mapped.detail, dict) else ""
        return HTTPException(status_code=409, detail=_repo_create_conflict_detail(
            _message or _REPO_CREATE_CONFLICT_MESSAGE,
            upstream_status=_upstream_status_code(err_or_dict) or 409))
    return _mapped


def _create_repo_via_provider(provider: str, api_token: str, *, name: str, description: str,
                              private: bool, owner: str, path: str,
                              auto_init: bool, default_branch: str) -> dict:
    """建仓端口调用：异常与上游 err-dict 收敛到同一失败出口。

    429 与连接未建立各至多重试 2 次（共 3 次调用）；5xx 与超时不重试——建仓不幂等，
    上游可能已落库，重试只会多建一个仓库，因此按不确定态回给调用方。
    """
    from src.domains.mgmt.vcs import create_provider, create_repo_kwargs

    _delays = _REPO_CREATE_RETRY_DELAYS
    _attempt = 0
    while True:
        _attempt += 1
        _t0 = time.monotonic()
        _repo_info = None
        _error = None
        try:
            _repo_info = create_provider(provider).create_repo(
                api_token=api_token, name=name, description=description, private=private,
                owner=owner, path=path,
                **create_repo_kwargs(provider, auto_init, default_branch))
        except HTTPException:
            raise
        except Exception as e:
            _error = e
        if _error is None and isinstance(_repo_info, dict) and _repo_info.get("error"):
            _error = _repo_info
        _duration_ms = (time.monotonic() - _t0) * 1000
        if _error is None:
            if not isinstance(_repo_info, dict):
                log.error("repo_create_invalid_response provider=%s owner=%s name=%s path=%s "
                          "attempt=%s duration_ms=%.0f resp_type=%s",
                          provider, owner or "-", name, path or name, _attempt, _duration_ms,
                          type(_repo_info).__name__)
                raise HTTPException(status_code=502, detail=_repo_create_invalid_response_detail())
            log.info(
                "repo_create_ok provider=%s owner=%s name=%s path=%s attempt=%s duration_ms=%.0f",
                provider, owner or "-", name, path or name, _attempt, _duration_ms)
            return _repo_info
        _kind = _repo_create_failure_kind(_error)
        _log_repo_create_failure(provider, owner, name, path, _error, _attempt, _duration_ms)
        if _kind in _REPO_CREATE_RETRY_KINDS and _attempt <= len(_delays):
            _host_after_create_sleep(
                _repo_create_retry_delay(_error, _kind, _delays[_attempt - 1]))
            continue
        if _kind == _REPO_CREATE_KIND_TIMEOUT:
            raise HTTPException(status_code=504, detail=_repo_create_timeout_detail())
        raise _map_repo_create_failure(_error, provider, owner, name)


def _repo_create_login(provider: str, api_token: str) -> str:
    """token 身份登录名（个人空间预检用；GitLab 的 /user 登录名是 username）。"""
    from src.domains.mgmt.vcs import create_provider

    _info = create_provider(provider).verify_token(api_token)
    if not isinstance(_info, dict):
        return ""
    return str(_info.get("login") or _info.get("username") or "")


def _precheck_repo_create_duplicate(provider: str, api_token: str, *, owner: str, name: str,
                                    path: str) -> None:
    """建仓前同名预检：命中即 409，建仓调用 0 次。

    预检只读上游，自身失败必须降级继续——查不了存在性不等于不能建仓
    （只读端点抖动、token 对该空间无读权限都会走到这里）。
    """
    try:
        _space = owner or _repo_create_login(provider, api_token)
        if not _space:
            log.warning(f"repo_create precheck skipped (provider={provider}, "
                        f"owner 为空且身份不可解析)")
            return
        from src.domains.runtime.public import VcsApiClient
        _info = VcsApiClient(provider, api_token, _space, path or name).get_repo_info()
        if not isinstance(_info, dict) or not (_info.get("full_name")
                                               or _info.get("path_with_namespace")
                                               or _info.get("id")):
            return
        raise HTTPException(status_code=409, detail=_repo_create_conflict_detail())
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"repo_create precheck failed (provider={provider}, "
                    f"owner={owner or '-'}, name={name}): "
                    f"{_vcs_error_map.upstream_error_message(e) or type(e).__name__}")


def _classify_host_error(err: Exception) -> str:
    """把上游异常归类为稳定的失败码（仅用状态码，不解析/透出原始报文）。"""
    code = _upstream_status_code(err) if isinstance(err, Exception) else 0
    if code in (401, 403):
        return "permission_denied"
    if code == 404:
        return "repo_not_found"
    if code == 429:
        return "rate_limited"
    if code >= 500 or code == 0:
        return "upstream_unavailable"
    return "host_failed"


def _owner_webhook_mode(hcfg: dict | None, use_path_b: bool) -> bool:
    """webhook 鉴权是否必须用仓库所有者令牌（路径 B / GitHub 方言）。

    Issue #5374：实现已下沉到 `repo_manager.owner_webhook_mode`（唯一实现），
    本函数只做路由层薄封装——存量对齐/对账任务也委托同一函数，避免两份实现漂移。
    """
    return owner_webhook_mode(hcfg, use_path_b)


_HOOK_PERMISSION_RE = re.compile(r"/hooks(?:/\d+)? failed \((?:403|404)\)")
_HOOK_UNAUTHORIZED_RE = re.compile(r"/hooks(?:/\d+)? failed \(401\)")
#: v5 家族（gitee/gitcode）建 hook 被 403：路径 B 下这是「本人对该仓没有 hook 管理
#: 权限」，语义与 GitHub 的「机器人不是 admin」不同，文案不能串用（2026-12-19 路径 B 定案）。
_HOOK_FORBIDDEN_RE = re.compile(r"/hooks(?:/\d+)? failed \(403\)")


def _is_webhook_permission_error(err: Exception, dialect: str = "") -> bool:
    """建 webhook 被上游按权限拒绝（GitHub 伪装成 404）的识别。

    **只对 `github_web` 方言成立**：GitHub 只允许仓库 admin 管理 webhook，机器人
    只有 push 时 `POST /hooks` 返回 404 Not Found。

    `gitee_v5`（gitcode/gitee）的 `/hooks` 404 语义完全不同——那是「仓库/钩子尚不
    存在」，建仓后 VCS 未就绪时正是靠这个 404 命中退避重试。把 v5 的 404 也判成
    权限拒绝，既会跳过重试，又会给出 GitHub 专属的提权文案。
    """
    return dialect == "github_web" and bool(_HOOK_PERMISSION_RE.search(str(err)))


def _classify_host_failure(err: Exception, dialect: str = "",
                          use_path_b: bool = False) -> str:
    """托管失败分类（按方言细化）。

    GitHub 方言：`/hooks` 401 是凭据失效（重新授权），403/404 是缺少管理员权限。
    其它方言维持原口径（`_classify_host_error`），404 仍归 `repo_not_found`，
    以便建仓后的退避重试继续生效。
    """
    if dialect == "github_web":
        if _HOOK_UNAUTHORIZED_RE.search(str(err)):
            return "webhook_credential_expired"
        if _HOOK_PERMISSION_RE.search(str(err)):
            return "webhook_permission_denied"
    elif use_path_b and _HOOK_FORBIDDEN_RE.search(str(err)):
        # 路径 B：用的是用户自己的凭据 → 403 就是「你对该仓没有 hook 权限」，
        # 引导到授权而不是「授权机器人」。
        return "webhook_permission_denied_owner"
    return _classify_host_error(err)


def _host_failure_exception(stage: str, err: Exception, code: str) -> HTTPException:
    """托管异常 → 分层 HTTPException（Issue #5464）。

    权限/凭据类：403 + 可操作指引，retryable=False；
    其余（网络/5xx/限流）：沿用 502 结构化 detail，retryable 由上游状态决定。
    上游原文仍只落日志，不进响应体。
    """
    if code in _HOST_PERMISSION_CODES:
        return HTTPException(status_code=403, detail=_vcs_error_map.host_permission_detail(
            stage, _host_error_text(code),
            upstream_status=_upstream_status_code(err), step=stage))
    if code == "rate_limited":
        # Issue #6160：429 是「等待后可恢复」的频率限制，不是网关故障——与 502 分离。
        _retry_after = _upstream_retry_after(err)
        return HTTPException(
            status_code=429,
            detail=_host_rate_limited_detail(
                stage, err, message=_host_rate_limited_text(err),
                retry_after=_retry_after, step=stage),
            headers={"Retry-After": str(_retry_after)})
    return HTTPException(status_code=502, detail=_host_502_detail(
        stage, err, message=_host_error_text(code)))


def _rc_bot_permission_state(provider: str, bot_token: str, owner: str, repo_name: str,
                             bot_username: str) -> str:
    """仓库级 rc 机器人对仓库的真实权限状态（Issue #5464 复审 Required-2 / CS3-01）。

    返回三态：
    - ``valid``：上游 200 且为 maintainer/admin；
    - ``invalid``：上游明确 401/403/404，或 200 但权限低于 maintainer（离仓/令牌失效）；
    - ``unknown``：网络、5xx、限流、方言不支持——**瞬时故障，不得据此删除凭据**。

    必须走 `vcs_user_permission_status`：旧的 `vcs_user_permission` 把确定性
    403/404 归一成 `access_level=0 / role=""`，无法与「没探到」区分，会把
    「机器人已被移出仓库」误判成 unknown 而继续复用失效 rc。
    """
    if not bot_token:
        return "unknown"
    if not bot_username:
        # Finding-A：老 rc 行没登记 bot_username，而失效令牌恰恰 probe 不出 login。
        # 先探令牌本身：401/403/404 = 令牌失效 → invalid（可自愈）；探不到 → unknown。
        from src.domains.mgmt.user.repo_manager import vcs_token_login_status
        _lu = vcs_token_login_status(provider, bot_token)
        if _lu["status"] in (401, 403, 404):
            return "invalid"
        bot_username = _lu["login"]
        if not bot_username:
            return "unknown"
    try:
        from src.domains.mgmt.user.repo_manager import vcs_user_permission_status
        _res = vcs_user_permission_status(provider, bot_token, owner, repo_name, bot_username) or {}
    except Exception as e:
        code = _upstream_status_code(e)
        return "invalid" if code in (401, 403, 404) else "unknown"
    _state = _res.get("state")
    if _state == "denied":
        return "invalid"
    if _state == "ok":
        return "valid" if _res.get("is_maintainer") else "invalid"
    return "unknown"


def _apply_stale_rc_fallback(provider: str, *, repo_key: str, api_token: str,
                             owner: str, repo_name: str, cred_login: str,
                             use_path_b: bool, global_bot_token: str,
                             owner_token: str, webhook_token: str) -> dict:
    """rc 命中但机器人已无权限时：清失效凭据 + 换令牌（Issue #5464 Required-2/CS1-17）。

    返回 ``{"invalidated": bool, "api_token": str, "webhook_token": str, "state": str}``
    （``state`` 为三态结论 valid/invalid/unknown，供调用方判断是否走了自愈）。
    单独成函数是为了让「自愈分支」有可驱动、可断言的入口（复审 CS8-02/CS8-03），
    而不是只能靠 inspect.getsource 的文本断言。
    """
    bot_login = _bound_repo_bot_username(repo_key, api_token, cred_login or "")
    state = _rc_bot_permission_state(provider, api_token, owner, repo_name, bot_login)
    out = {"invalidated": False, "api_token": api_token, "webhook_token": webhook_token}
    if state != "invalid":
        out["state"] = state
        return out
    log.warning(
        f"host: rc bot {bot_login or '?'} has no maintainer permission on "
        f"{owner}/{repo_name} (residual after unbind), clearing rc and re-inviting")
    _audit_rc = {"repo_key": repo_key, "bot_login": bot_login, "state": state,
                 "credentials": ["bot"]}
    try:
        from src.domains.insight.public import delete_repo_credential_value as _rc_del
        _rc_del(repo_key, "bot")
        log_audit("repos_unmanage", detail={**_audit_rc, "result": "stale_rc_invalidated"})
    except Exception as _rc_del_e:
        log.warning(f"host: clear stale rc bot credential failed repo={repo_key}: {_rc_del_e}")
        log_audit("repos_unmanage",
                  detail={**_audit_rc, "result": "stale_rc_cleanup_failed",
                          "error": str(_rc_del_e)[:200]})
    # 失效的 rc 令牌不能再当 bot 身份用（邀请接受、bot 自查都会 403）。
    _new_api = global_bot_token or owner_token or api_token
    _new_wh = webhook_token
    if not _new_wh or _new_wh == api_token:
        _new_wh = (owner_token or "") if use_path_b else (global_bot_token or "")
    out.update({"invalidated": True, "api_token": _new_api, "webhook_token": _new_wh,
                "state": state})
    return out


def _raise_unbind_precheck_failed(user: dict, repo_key: str, err) -> None:
    """解绑前置检查失败的唯一出口（复审 CS1-14）：502 可重试 + 审计留痕。"""
    log.warning(f"repos/remove: precheck failed repo={repo_key}: {err}")
    log_audit("repos_unmanage", user_id=user["id"], operator_id=user["id"],
              detail={"repo_key": repo_key, "result": "precheck_failed",
                      "error": str(err)[:200]})
    raise HTTPException(status_code=502, detail={
        "code": 502, "error_code": "UNBIND_PRECHECK_FAILED",
        "message": "解绑前置检查失败（未做任何清理）；请稍后重试",
        "host_status": "unknown", "missing": [], "step": "precheck",
        "retryable": True,
    })


def _unbind_cleanup_detail(code: int, *, message: str, retryable: bool,
                           retry_hint: str, upstream_status: int = 0) -> dict:
    """解绑失败 detail 的唯一构造点（复审 CS1-14）。

    403/502 两处内联结构字段同源，避免后续改错误码/文案时只改一处而漂移。
    """
    return {
        "code": code,
        "error_code": "PERMISSION_DENIED" if code == 403 else "UNBIND_REMOTE_CLEANUP_FAILED",
        "message": message,
        "host_status": "partial",
        "missing": ["webhook"],
        "step": "remove_webhook",
        "upstream": {"stage": "remove_webhook", "status": upstream_status or None,
                     "retryable": retryable},
        "retryable": retryable,
        "retry_hint": retry_hint,
    }


def _host_http_error_code(detail) -> str:
    """从 HTTPException.detail 提取稳定失败码（兼容 error_code/detail.code）。"""
    if not isinstance(detail, dict):
        return "host_failed"
    ec = str(detail.get("error_code", "") or "").upper()
    if ec in ("PERMISSION_DENIED", "TOKEN_PERMISSION_INSUFFICIENT"):
        return "permission_denied"
    if ec == "REPO_NOT_FOUND":
        return "repo_not_found"
    if ec == "RATE_LIMITED":
        return "rate_limited"
    if ec == "WEBHOOK_URL_NOT_CONFIGURED":
        return "webhook_url_missing"
    if ec == "TOKEN_NOT_BOUND":
        return "token_missing"
    # Issue #3427：凭据读侧分层错误码
    if ec == "TOKEN_MISSING":
        return "token_missing"
    if ec == "TOKEN_DECRYPT_FAILED":
        return "token_decrypt_failed"
    if ec == "TOKEN_REJECTED_UPSTREAM":
        return "token_rejected_upstream"
    if ec in ("BOT_CREDENTIAL_INVALID", "CREDENTIAL_INVALID"):
        return "credential_invalid_auto_fixable"
    if detail.get("code") in (401, 403):
        return "permission_denied"
    if detail.get("code") == 404:
        return "repo_not_found"
    return "host_failed"


def _apply_credential_gate(_repo_key: str, _payload: dict, *,
                           _mark_fn=None, _finalize=None) -> dict:
    """托管写成功的唯一出口：完整性门禁 + 收尾（标记加入 / 建会话 / 失效缓存）。

    webhook 已建但缺推送凭据（仓库级 Token / 托管人都没有）不得写成功态：改标
    ``credential_missing`` 并回传缺失项，让前端显示缺凭据与补绑入口。完整性判定
    失败时按原行为收尾，不阻断已完成的托管写。
    """
    _gated = None
    try:
        from src.domains.mgmt.user.db import reconcile_credential_host_status as _recon
        _st = _recon(_repo_key)
    except Exception as _ce:  # noqa: BLE001
        log.warning(f"host_repo credential gate failed repo={_repo_key}: {_ce}")
        _st = None
    if _st is not None and not _st.get("complete"):
        _gated = dict(_payload or {})
        _gated.update({
            "hosted": False,
            "host_status": "credential_missing",
            "missing": _st.get("missing", []),
            "message": "仓库 webhook 已建立，但缺推送凭据：请补绑仓库级 Token 或指定托管人",
        })
    if _gated is not None:
        # 无 finalize（判定单测/只读调用）返回改判后的 payload；有则走统一收尾出口。
        return _finalize(_repo_key, _gated) if _finalize else _gated
    if _mark_fn:
        _mark_fn("")
    return _finalize(_repo_key, _payload) if _finalize else None


@router.post("/host", operation_id="repos_host", summary="Host repository", description="Registers an existing repository for hosting: creates the webhook and sets up the repo bot.",
             responses={
                 403: {"description": "Permission or credential rejected by the upstream "
                                      "platform (token cannot manage hooks, or the repository "
                                      "is hosted by another account)."},
                 409: {"description": "Webhook state conflict (webhook_mismatch): the upstream "
                                      "hook differs from the recorded one."},
                 429: {"description": "Upstream platform rate limit hit; retry later."},
                 502: {"description": "Other upstream failure while creating the webhook."},
                 503: {"description": "Hosting ownership could not be read "
                                     "(REPO_OWNERSHIP_CHECK_UNAVAILABLE); retry later."},
             })
@audited
def host_repo(body: RepoAction, user: dict = Depends(require_no_session_token), request: Request = None,
              provider: str = ""):
    """托管仓库（建 webhook + 加 bot 为维护者 + 注册到 managed_repos）。

    provider 参数由调用方传入（如 create_from_template 已确定 provider）；
    不传时自动选择（向后兼容）。
    """
    from src.kernel.repo_key import to_repo_key
    # 调用方点名的平台：provider 判定会按 token 兜底改写它，这里先留原值供注册校验。
    _provider_arg = str(provider or "").strip()
    # CS2-04：本次托管是否经历过「删旧重建」——建 hook 留痕的 reason 据此区分
    # 新建 / 替换（rebuild 后旧 hook 已删，不能声称「原本没有 hook」）。
    _hook_rebuilt = False
    # 归属组织：优先「请求体显式传入的 org_id」（组织页托管时前端带上）；
    # 其次 user.org_id（组织 provisioning 路径）。请求头里的 X-Org-ID 只是浏览上下文，
    # 不做自动归属——否则在 A 组织页浏览时托管 B 的仓库会被误挂。
    # 显式 org_id 必须校验成员关系（Issue #4962 联调：原来恒为空 → 组织页托管成功后
    # managed_repos.org_id='' ，组织页永远看不到这个仓库）。
    _org_id = (str(getattr(body, "org_id", "") or "")).strip()
    if not _org_id and isinstance(user, dict):
        _org_id = str(user.get("org_id", "") or "")
    if _org_id:
        from src.domains.mgmt.user.org_db import get_member_role as _gmr
        if not _gmr(str(user.get("id") or ""), _org_id):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "ORG_NOT_MEMBER",
                "message": "不是该组织的成员"})
    # ===== provider 判定：仓库来源优先于登录平台（host-repo-provider-routing-fix-design.md）=====
    if not provider:
        provider = _provider_from_hint(body.full_name)
    if not provider:
        # 无前缀线索时先查本账号缓存（唯一命中才用），再谈 token 兜底
        provider = _provider_from_user_repos(user, body.full_name)
    # 剥离 provider 前缀（在册平台前缀均剥），下游统一用纯 owner/repo
    from src.kernel.repo_key import parse_repo_key as _prk
    _raw = body.full_name
    if ":" in _raw:
        _pfx, _powner, _prepo = _prk(_raw)
        if _pfx in _repo_listable_providers() and _powner and _prepo:
            _raw = f"{_powner}/{_prepo}"
            body.full_name = _raw
    # GitLab 支持子组（grp/sub/proj）：owner 是最后一段之前的所有路径，
    # 按第一个斜杠切会把 owner 落成 grp、repo 落成 sub/proj（托管行 owner 错）。
    # 其余平台没有子组，rsplit 与 split 等价。
    if "/" not in _raw:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    owner, repo_name = _raw.rsplit("/", 1)
    if not owner or not repo_name:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})

    # D44: 显式 provider > 仓库来源提示；仍无 → 按平台 token 可用性自动选择（github 优先，不以登录平台短路）
    _listable = _repo_listable_providers()
    _legacy_user_token = ""
    if provider and provider in _listable:
        # B 批：token 解析零平台分支（含 github/gitee/gitlab 在册平台）
        _legacy_user_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=provider)
    else:
        provider, _legacy_user_token = _provider_from_token(user)

    _rk_resolve = to_repo_key(body.full_name, provider=provider)

    _mark_host = _host_status_marker(_rk_resolve, "host_repo")

    def _fail_record(_step: str, _code: str, _status: str = "failed", _err=None) -> None:
        """Issue #3427：托管失败出口统一落 host_error。

        与 ``_host_status_marker`` 共用同一落库口（注册仓 UPDATE / 未注册仓仅
        结构化 warning），本函数只多做「稳定码 → 可读文案」的渲染。

        ``_err`` 传本次失败的上游异常（可选）：限流文案的分钟数来自它的 Retry-After，
        不传则落不含分钟数的通用频率文案（复审 CS2-05：落库与 429 响应体必须同源，
        且不得把 import 期冻结的「请 1 分钟后重试」写进台账）。
        """
        _mark_host(_status, _step, _host_error_text_for(_code, _err))

    # 未注册平台显式拒绝（Issue #7632）：调用方点名的平台不在平台卡目录时，上面的
    # provider 判定会按 token 兜底改成另一个平台——仓库被托管到错误平台，repo_key
    # 前缀与 webhook 地址跟着全错。点名了要么按它办，要么明确拒绝。
    _provider_arg = _provider_arg.lower()
    if _provider_arg:
        from src.domains.runtime.public import get_platform_card as _get_platform_card
        if _get_platform_card(_provider_arg) is None:
            _fail_record("hosting_not_implemented", "host_failed")
            raise HTTPException(status_code=422, detail={
                "code": 422, "error_code": "PLATFORM_NOT_REGISTERED",
                "message": f"平台 {_provider_arg} 未在平台卡目录注册，无法托管；"
                           f"请确认平台名或先在平台卡中注册该平台"})

    # 托管全流程未接入的平台：显式拒绝（不兜底成 github/gitcode，避免 webhook/前缀错配）
    if provider and provider not in _hosting_implemented_providers():
        _fail_record("hosting_not_implemented", "host_failed")
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "HOSTING_NOT_IMPLEMENTED",
            "message": f"平台 {provider} 的托管全流程（bot 合作者/webhook）尚未接入；"
                       f"如 DB 已有托管行可用 /api/repos/{owner}/{repo_name}/repair-host 修复"})
    from src.domains.mgmt.user.db import get_webhook_url
    webhook_url = get_webhook_url()
    if not webhook_url:
        # Issue #372 §14.2.3: 报错带结构化 guidance，指导用户自服务而非指向管理员
        from src.domains.mgmt.user.db import get_meta_value as _gmv
        _detect_failed = _gmv("webhook_url_detect_failed") or ""
        _tried = ["server-config.json (not found)"]
        if _detect_failed:
            _tried.append("auto-detect (egress blocked or hostname loopback)")
        else:
            _tried.append("auto-detect (not yet attempted — access Web UI via public IP to trigger)")
        _fail_record("configure_webhook_url", "webhook_url_missing", "webhook_missing")
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "WEBHOOK_URL_NOT_CONFIGURED",
            "message": "webhook_url not configured",
            "host_status": "webhook_missing",
            "missing": ["webhook_url"],
            "step": "configure_webhook_url",
            "guidance": {
                "tried": _tried,
                "action": "Access this Web UI via public IP (auto-detect will trigger on login), or set webhook_url in Settings",
                "example": "http://<public-ip>/webhook/gitcode"
            }
        })
    # B 批（2026-11-13）：回调路径按平台卡派生（D12/W3 同一来源链）。
    # 2026-11-22 修：旧写法「基址里没有 /webhook/ 段就整段跳过」，裸基址（如隧道
    # 基址 https://<id>.tunnel.example.com）会建出缺平台路径的 hook → 平台回调 404
    # （实锤 gitcode:org-a/repo-a）。改为按平台卡重建，缺段自动补。
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider as _rebuild_wh_url
    webhook_url = _rebuild_wh_url(webhook_url, provider)

    # B 批（2026-11-13）：托管配置/方言一次解析，下面两段按**方言**而非平台名分派
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config as _get_hcfg
    from src.domains.mgmt.user.repo_manager import _dialect_of as _dialect_of_provider
    _hcfg = _get_hcfg(provider)
    _dialect = _dialect_of_provider(provider)

    # Issue #3580 G2（对齐 PR #1854）：托管归属前置校验（全体方言，只读 + 403）。
    # 已托管给他人/他组织 → 403；同用户/同组织重复托管按幂等重入处理。
    from src.kernel.repo_key import to_repo_key as _to_rk_pre
    # HTTP 大厅路径依赖 require_no_session_token，不注入 org_id，因此这里的
    # _org_id 恒为 ""；REPO_HOSTED_BY_OTHER_ORG 分支只对显式传 org_id 的
    # org_provision 调用生效。不要误以为 X-Org-ID 仍参与托管归属校验。
    _host_owner_conflict(_to_rk_pre(body.full_name, provider=provider), user, _org_id)

    # Issue #3427：凭据读侧单点解析优先——固定顺序「仓库级 bot（rc）→ 全局 bot
    # → 用户身份」。用户 token 仅作解析器全链未命中（TOKEN_MISSING /
    # TOKEN_DECRYPT_FAILED）后的身份层兜底，避免「可解密但已失效的用户 token」
    # 遮蔽有效 rc/global（Spec 固定顺序）；解析器已判 TOKEN_REJECTED_UPSTREAM
    # （probe 401）时**禁止兜底**——继续用同一失效 token 只会在上游再失败，
    # 绕过分层 401 与 host_error（复审 Spec-2）。
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    from src.kernel.credential_errors import (CredentialErrorCode,
                                              credential_error_code_for,
                                              credential_error_detail_for)
    # B 批：文案按平台卡名派生（零平台分支，统一走 runtime.public 门面）
    from src.domains.runtime.public import get_platform_card as _gpc_tok
    _pc_tok = _gpc_tok(provider)
    _pname_tok = ((_pc_tok.name if _pc_tok is not None else "") or provider)
    api_token = ""
    _cred = resolve_credential_detailed(_rk_resolve, probe=True)
    if _cred and _cred.ok and _cred.token:
        api_token = _cred.token
        log.info(f"host_repo: credential resolver hit source={_cred.source} "
                 f"repo={_rk_resolve} degraded={list(_cred.degraded)}")
    elif (_legacy_user_token
          and credential_error_code_for(_cred)
          in (CredentialErrorCode.TOKEN_MISSING.value,
              CredentialErrorCode.TOKEN_DECRYPT_FAILED.value)):
        log.info(f"host_repo: credential resolver miss "
                 f"error_code={credential_error_code_for(_cred)}, "
                 f"fallback user token repo={_rk_resolve}")
        api_token = _legacy_user_token
    else:
        _detail = credential_error_detail_for(_cred, _pname_tok)
        _detail["repo_key"] = _rk_resolve
        _fail_record("resolve_token", _host_http_error_code(_detail), _err=_detail)
        raise HTTPException(status_code=_detail["code"], detail=_detail)

    # 回归修复（2026-11-25 1f20d90f4）：owner 令牌与 bot 令牌分离。
    # 解析器命中 rc/global 只决定「哪个 bot 做事」——那是 bot 身份，
    # 拿它去邀请 bot 自己 / 建 hook 会被上游 403（真因曾被折成 502 兜底文案）。
    # 所有「以仓库所有者身份」的动作（邀请协作者、路径 B 建/查 webhook、
    # gitlab 预检）只用 _owner_token；缺失时结构化失败，绝不回落 bot 令牌。
    _cred_source = ((_cred.source or "") if (_cred is not None and _cred.ok) else "")
    _owner_token = _host_identity.resolve_owner_token(_legacy_user_token, _cred_source, api_token)

    # Issue #7632 越权收口（位置由复审 P1 定死：必须排在凭据诊断之后，否则无 token /
    # 令牌失效的调用者会先被告知「你没有权限」，而不是「去绑凭据」这个 400/502 出口）。
    # 本接口此前对「未登记 / 无托管人」的仓没有任何成员校验，任意登录用户点一次托管就能
    # 把别处仓库注册进平台并写入 host_user_id；现在无主仓的认领要求该仓上游仓库管理员或
    # 组织所有者（与接管同阈值；40=维护者不够）。
    # `request is None` 是进程内装配路径（org_provision / 场景自动装配）——平台自己发起
    # 的建仓流程，不经过人，也不该被「认领」语义拦住。
    if request is not None:
        _claim_rk = _to_rk_pre(body.full_name, provider=provider)
        try:
            from src.domains.mgmt.user.db import (
                get_managed_repo_owner_row_strict as _claim_row_of)
            _claim_row = _claim_row_of(_claim_rk) or {}
        except Exception as _ce:  # noqa: BLE001 - 归属不可判定即拒绝（fail-closed）
            log.warning(f"host_repo: claim gate lookup failed ({_claim_rk}): {_ce}")
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                "message": "暂时无法确认该仓库的托管归属，请稍后重试",
                "retryable": True})
        _claim_uid = str(_claim_row.get("host_user_id") or "")
        # 已有托管人（且不是本人）的情形由上面的 _host_owner_conflict 判定，这里只管
        # 「无主」：未登记行、或历史路径 A 留下的 host_user_id=0/空。
        if _claim_uid in ("", "0", "None") \
                and not _claim_allowed(user, _claim_rk):
            _raise_claim_forbidden(user, _claim_rk)


    def _path_b_owner_token() -> str:
        """路径 B（用户令牌模式）需要的所有者令牌；缺失即结构化失败（400，不触发登出）。"""
        if not _owner_token:
            _fail_record("owner_token", "token_missing", "partial")
            # 用 400 而非 401：401 会被前端当作「登录态失效」触发登出
            # （与 repair-host 的 TOKEN_NOT_BOUND 口径一致）。
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "TOKEN_NOT_BOUND",
                "message": "缺少该平台的用户令牌：托管降级为用户令牌模式需要它，请重新登录或绑定 Token 后重试",
                "missing": ["token"], "step": "owner_token"})
        return _owner_token

    def _finalize_host_write(_repo_key: str, _payload: dict) -> dict:
        """托管写成功的唯一出口：标记加入 + 建默认会话 + 失效 user_repos 缓存。

        invalidate 必须在 mark_user_repo_join 之后执行——后者可能为仓库写入新的
        synced_at（MAX 取最新会掩盖其余 stale 行），统一在此兜底置空。
        """
        from src.api.session_store import ensure_default_agent_sessions
        user_db.mark_user_repo_join(user["id"], _repo_key, is_join=True, is_admin=True)
        ensure_default_agent_sessions(_repo_key)
        user_db.invalidate_user_repos(user["id"])
        # 托管进团队组织：后台确保每日分析任务并为该仓触发一次 AI 分析
        if _org_id:
            try:
                from src.domains.mgmt.user.org_db import get_org as _get_org

                _org = _get_org(_org_id) or {}
                if _org and not _org.get("is_personal"):
                    import threading as _th

                    def _analysis_run():
                        try:
                            from src.domains.mgmt import org_analysis

                            org_analysis.ensure_analysis_automation(_org_id, actor_id=user["id"])
                            org_analysis.schedule_all_analysis(
                                _org_id, trigger="link",
                                delay=org_analysis.ANALYSIS_LINK_DEBOUNCE_SECONDS,
                                fallback_repo_key=_repo_key, actor_id=user["id"])
                        except Exception as _ae:  # noqa: BLE001
                            log.warning(f"host repo analysis trigger failed org={_org_id} repo={_repo_key}: {_ae}")

                    _th.Thread(target=_analysis_run, name=f"org-analysis-{_org_id}-{_repo_key}",
                               daemon=True).start()
            except Exception as _hook_exc:  # noqa: BLE001
                log.debug(f"host repo org-analysis hook skipped: {_hook_exc}")
        # M-3：显式回传归属，调用方可感知「大厅托管=未归属」；
        # 不再让忽略 X-Org-ID 的语义变更只停留在服务端行为。
        _payload = dict(_payload or {})
        _payload["org_id"] = str(_org_id or "")
        _payload["org_attached"] = bool(_org_id)
        return _payload

    # ===== GitHub 仓库托管 =====
    if _dialect == "github_web":
        repo_key = to_repo_key(body.full_name, provider=provider)

        # Issue #2126: 托管诊断落库助手
        _gh_mark = _host_status_marker(repo_key, f"host_repo {provider}")

        # bot 全局配置（B 批：卡驱动来源链 bot_token/bot_username，零平台分支）
        gh_bot_username = _hcfg["bot_username"]

        # Issue #3427（复审 Spec-2/3）：GitHub 托管路径按解析器命中决定——
        # 显式绑定的仓库级 bot（source=rc）必须当作路径 A 使用，否则会写回
        # host_user_id 转路径 B，后续解析器跳过 rc，显式绑定在 GitHub 上失效。
        _gh_source = ((getattr(_cred, "source", "") or "")
                      if (_cred is not None and _cred.ok) else "")
        # bot token 仅在解析器命中 rc/global 时取解析结果；source=user（用户身份）
        # 不再借全局 bot 判路径 A——与解析器首选一致，用户身份直接走路径 B。
        _gh_bot_token = api_token if _gh_source in ("rc", "global") else ""
        if _gh_source == "rc":
            # 显式绑定 bot：username 取绑定接口已校验持久化的 rc login
            # （bind 写入 managed_repos.bot_username），为空时用绑定 token 调
            # verify_token 兜底；不回退全局 bot username（会邀请/落库错误 bot）。
            _gh_bot_username = _bound_repo_bot_username(
                repo_key, api_token, getattr(_cred, "login", "") or "")
            # Issue #5472：仓库级凭据存在 ≠ 仍可写。托管前真实校验（401/403/404 或
            # 权限不足 = 失效），仅明确失效才清旧凭据；unknown 不清理。失效/未知都
            # 回落全局 bot 邀请/路径 B，与通用分支同一 helper、同一口径。
            _gh_rc_val = _validate_and_maybe_invalidate_rc(
                provider, api_token, owner, repo_name, _gh_bot_username,
                repo_key, "host_repo GitHub")
            if not _gh_rc_val.get("usable"):
                _gh_state = str(_gh_rc_val.get("state") or "")
                log.warning(f"host_repo GitHub: repo-level bot credential not usable "
                            f"repo={repo_key} state={_gh_state} "
                            f"reason={_gh_rc_val.get('reason')} "
                            f"http={_gh_rc_val.get('http_code')} -> fall back to invite")
                _gh_source = "global"
                _gh_bot_token = _hcfg["bot_token"] or ""
                _gh_bot_username = gh_bot_username
                # 同通用分支：失效 rc 令牌不得继续充当 owner token。
                _owner_token = _host_identity.resolve_owner_token(
                    _legacy_user_token, "global", "")
                _gh_mark("partial", "validate_rc_bot",
                         _host_error_text("credential_invalid_auto_fixable"
                                          if _gh_state == "invalid"
                                          else "upstream_unavailable"))
        else:
            _gh_bot_username = gh_bot_username

        # Issue #372: GitHub 路径 B——无可用 GitHub bot token 时跳过 bot 协作者
        _gh_use_path_b = not _gh_bot_token
        import secrets as _secrets
        from src.domains.mgmt.user.db import (
            clear_managed_repo_webhook_token as _clear_gh_webhook_token,
            get_webhook_secret as _gh_stored_secret_of)
        # Issue #4787(A8)：GitHub 方言恒为「所有者令牌 + 随机密钥」模式，与是否配了全局
        # bot 无关；_owner_webhook_mode 是该判定的单一来源，三个托管入口共用。
        _gh_owner_webhook = _owner_webhook_mode(_hcfg, _gh_use_path_b)
        _gh_webhook_secret = _secrets.token_urlsafe(32) if _gh_owner_webhook else ""
        _gh_hook_token = ""

        try:
            # Issue #455: 托管前归属/权限前置校验（GitHub）——非所有者/无管理员权限
            # 直接 403 明确提示，避免上游 403 被包装成无上下文 502（原仅 WARNING）。
            # 经 with_oauth_token 走 token 刷新机制（与下游一致）；无法确认权限（None/网络类）
            # 不阻断，交给下游既有流程处理。
            from src.domains.mgmt.user.repo_manager import _github_req, _GITHUB_API_BASE
            import urllib.parse as _gh_up

            def _gh_precheck(token, _owner=owner, _repo=repo_name):
                _info = _github_req(
                    "GET", f"{_GITHUB_API_BASE}/repos/{_owner}/{_gh_up.quote(_repo, safe='')}", token)
                try:
                    _uinfo = _github_req("GET", f"{_GITHUB_API_BASE}/user", token)
                except Exception:
                    _uinfo = {}
                _login = (_uinfo or {}).get("login", "") if isinstance(_uinfo, dict) else ""
                _perms = (_info.get("permissions") or {}) if isinstance(_info, dict) else {}
                return {"info": _info, "login": _login, "perms": _perms}

            try:
                # 预检必须用「真正会去建 hook 的那个身份」：github_web 的 hook 一律由
                # 仓库所有者令牌创建（见下方 _path_b_owner_token()），这里若用绑定 bot
                # PAT 判 admin，bot 只有 push 时会在建 hook 之前 403，把本 Issue 修好的
                # 路径整段挡掉。rc 无显式 owner 令牌时 resolve_owner_token 本就回落到
                # rc 令牌，行为不变；非 rc 来源仍走用户 OAuth（未成为协作者时只有它
                # 能读权限）。
                if _gh_source == "rc":
                    _gh_pre = _gh_precheck(_owner_token or api_token)
                else:
                    _gh_pre = with_oauth_token(user, provider, _gh_precheck)
            except RuntimeError as _gh_pre_err:
                _gh_pre = None
                _gh_pre_code = _upstream_status_code(_gh_pre_err)
                log.warning(f"host_repo GitHub: permission pre-check upstream failed: {_gh_pre_err}")
                if _gh_pre_code == 404:
                    raise HTTPException(status_code=404, detail={
                        "code": 404, "error_code": "REPO_NOT_FOUND",
                        "message": f"仓库 {owner}/{repo_name} 不存在于 GitHub 或无权访问，请确认仓库归属与授权",
                    })
                if _gh_pre_code in (401, 403):
                    raise HTTPException(status_code=403, detail={
                        "code": 403, "error_code": "PERMISSION_DENIED",
                        "message": "无法访问该 GitHub 仓库（权限不足）：请使用该仓库所有者的凭据，或授予机器人管理员权限后再试",
                    })
                # 网络类：无法确认权限 → 不阻断，继续既有流程
                log.warning(f"host_repo GitHub: permission pre-check skipped (network/unknown: {_gh_pre_err})")
            if isinstance(_gh_pre, dict) and _gh_pre.get("info"):
                _gh_info = _gh_pre["info"]
                _gh_login = _gh_pre.get("login", "")
                _gh_perms = _gh_pre.get("perms") or {}
                _gh_is_owner = bool(((_gh_info.get("owner") or {}).get("login") or "") == _gh_login)
                if not _gh_is_owner and not _gh_perms.get("admin"):
                    log.warning(f"host_repo GitHub: permission pre-check failed (owner={_gh_is_owner}, admin={_gh_perms.get('admin', False)}) for {owner}/{repo_name}")
                    raise HTTPException(status_code=403, detail={
                        "code": 403,
                        "error_code": "PERMISSION_DENIED",
                        "message": "无权限托管该 GitHub 仓库：请使用该仓库所有者的凭据，或授予机器人管理员权限后再试",
                    })

            _find_hook = _hcfg["find_webhook"]
            if _gh_source == "rc":
                # rc 场景：_owner_token 优先用户显式令牌，只有它缺失时才回落到
                # 仓库级绑定令牌（见 resolve_owner_token 的优先级）。查 hook 需要
                # admin 权限，两种令牌都必须是该仓库的管理员。
                existing_id = _find_hook(_owner_token, owner, repo_name, webhook_url)
            else:
                existing_id = with_oauth_token(
                    user, provider,
                    lambda t: _find_hook(t, owner, repo_name, webhook_url))
            if existing_id:
                # Issue #372 R6.2 / Issue #4787(A8) / Issue #5374 S1：复用判定收敛到
                # `resolve_webhook_reuse`（唯一实现）。github_web 恒 owner 模式：
                # 库内有密钥 → 原样复用（禁止轮换）；库内无密钥 = 旧 hook 按「令牌即密钥」
                # 建的 → 删旧重建；删旧失败 → 结构化失败（不写密钥、不写令牌）。
                _gh_reuse = _apply_webhook_reuse(
                    _hcfg, repo_key, existing_id, _gh_owner_webhook,
                    stored_secret=(_gh_stored_secret_of(repo_key) if _gh_owner_webhook else ""),
                    actor_user_id=user.get("id") or 0,
                    # 惰性求值：纯复用（库里有密钥）不需要删 hook，也就不该因为
                    # 缺所有者令牌而 400（旧写法在参数里提前调 _path_b_owner_token）。
                    # verify_args_provider 只读 _owner_token、无 host_status 副作用；
                    # 确定需要 rebuild 时才调用带 _fail_record 的 remove_args_provider。
                    verify_args_provider=(lambda: ((_owner_token, owner, repo_name)
                                                   if _owner_token else None)),
                    remove_args_provider=lambda: (_path_b_owner_token(), owner, repo_name),
                    mark=_gh_mark, entry="host_repo GitHub", webhook_url=webhook_url)
                existing_id = _gh_reuse["hook_id"]
                _gh_webhook_secret = _gh_reuse["secret"]
                _hook_rebuilt = _reuse_rebuilt(_gh_reuse)
                # 复用校验/自愈已下沉到 resolve_webhook_reuse（方言级，三入口同路径）。
            if existing_id:
                # Issue #372 §16.3a: 先检查 bot 协作者状态，error 时降级到路径 B（再写 DB）
                _bot_result = {"bot_collaborator_needed": False}
                # Issue #3427（复审 Spec-2）：rc 显式绑定 bot 已在绑定接口校验、
                # 前置预检也用绑定 token 完成——跳过全局 bot 邀请流程。
                if not _gh_use_path_b and _gh_source != "rc":
                    _bot_result = _try_github_bot_collaborator(_owner_token, _gh_bot_token, _gh_bot_username, owner, repo_name)
                    # R12.3: invite_pending/add_failed 也降级到路径 B
                    # （rc 已由外层 `_gh_source != "rc"` 整体跳过邀请，不会进入本分支）
                    if _bot_result.get("bot_status") in ("error", "invite_pending", "add_failed"):
                        log.warning(f"host_repo GitHub: bot status={_bot_result.get('bot_status')}, falling back to path B")
                        _gh_use_path_b = True
                        _gh_webhook_secret = _secrets.token_urlsafe(32)
                        _gh_mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)
                        # R25.2: A→B 降级时删除旧 webhook（路径 A 创建时无 secret），
                        # 强制用新 secret 重建。删失败时保留旧 existing_id + 旧 secret
                        # 不新建（避免双 webhook 收重复事件）。
                        if existing_id:
                            try:
                                _hcfg["remove_webhook"](_path_b_owner_token(), owner, repo_name, existing_id)
                                existing_id = None
                                log.info("host_repo GitHub A→B: removed old webhook for rebuild")
                            except Exception as _re:
                                log.warning(f"host_repo GitHub A→B: remove old webhook failed: {_re}")
                                # 删失败：保留旧 existing_id，回退到路径 A 语义
                                _gh_use_path_b = False
                                _gh_webhook_secret = ""
                if existing_id:
                    # P1-2 / Issue #4787(A8)：owner 模式（含路径 B）一律写空串。鉴权读侧
                    # get_repo_webhook_config 优先级是「rc 凭据 → 平台 webhook 列 →
                    # webhook_secret」，列里残留令牌会盖掉随机密钥 → 验签失败（投递 403）。
                    _gh_db_wh_token = "" if (_gh_use_path_b or _gh_owner_webhook) else api_token
                    user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=existing_id,
                                             **{_hcfg["db_token_field"]: _gh_db_wh_token,
                                                _hcfg["db_bot_token_field"]: ("" if _gh_use_path_b else _gh_bot_token)},
                                             bot_username=(_gh_bot_username if not _gh_use_path_b else ""), org_id=_org_id,
                                             host_user_id=(user["id"] if _gh_use_path_b else 0), webhook_secret=_gh_webhook_secret,
                                             # Issue #4241：落盘本次实际注册地址
                                             webhook_url=webhook_url)
                    if _gh_owner_webhook:
                        # add_managed_repo 对空值是「保留已存值」，清平台令牌列必须显式做
                        _clear_gh_webhook_token(repo_key, provider)
                    return _apply_credential_gate(
                        repo_key,
                        {"message": ("仓库已托管（已重建 webhook）" if _hook_rebuilt
                                     else "仓库已托管（复用已有 webhook）"),
                         "webhook_id": existing_id,
                         "webhook_verified": _gh_reuse.get("verified"), **_bot_result},
                        _mark_fn=_gh_mark, _finalize=_finalize_host_write)

            # Issue #372 §16.3a: 先检查 bot 协作者状态再建 webhook + 写 DB
            _bot_result = {"bot_collaborator_needed": False}
            # Issue #3427（复审 Spec-2）：rc 显式绑定 bot 跳过全局 bot 邀请流程
            if not _gh_use_path_b and _gh_source != "rc":
                _bot_result = _try_github_bot_collaborator(_owner_token, _gh_bot_token, _gh_bot_username, owner, repo_name)
                # R12.3: invite_pending/add_failed 也降级到路径 B
                # （rc 已由外层 `_gh_source != "rc"` 整体跳过邀请，不会进入本分支）
                if _bot_result.get("bot_status") in ("error", "invite_pending", "add_failed"):
                    log.warning(f"host_repo GitHub: bot status={_bot_result.get('bot_status')}, falling back to path B")
                    _gh_use_path_b = True
                    _gh_webhook_secret = _secrets.token_urlsafe(32)
                    _gh_mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)
            # 建 webhook 是仓库管理员动作，必须用仓库所有者令牌：GitHub 只允许仓库
            # admin 管理 webhook，而平台机器人通常只有 push（POST /hooks 返回 404）。
            # 密钥固定用随机值，绝不复用令牌本身——令牌刷新/重新登录后验签不能失效。
            _gh_hook_token = _path_b_owner_token()
            if not _gh_webhook_secret:
                _gh_webhook_secret = _secrets.token_urlsafe(32)
            hook_id = _hcfg["setup_webhook"](
                _gh_hook_token, owner, repo_name, webhook_url,
                **_hcfg["setup_webhook_kwargs"](_gh_webhook_secret, _gh_hook_token, True))
            _audit_hook_created(repo_key, provider, hook_id, user.get("id") or 0,
                                entry="host_repo_github", after_rebuild=_hook_rebuilt)
            from src.domains.runtime.onboarding import cleanup_stale_repo_data
            cleanup_stale_repo_data(repo_key)
            # 验签统一走 webhook_secret：token 列写空串，不落任何用户令牌
            _gh_db_wh_token = ""
            user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=hook_id,
                                     **{_hcfg["db_token_field"]: _gh_db_wh_token,
                                        _hcfg["db_bot_token_field"]: ("" if _gh_use_path_b else _gh_bot_token)},
                                     bot_username=(_gh_bot_username if not _gh_use_path_b else ""), org_id=_org_id,
                                     host_user_id=(user["id"] if _gh_use_path_b else 0), webhook_secret=_gh_webhook_secret,
                                     # Issue #4241：落盘本次实际注册地址
                                     webhook_url=webhook_url)
            if _gh_owner_webhook:
                # 同上：清掉平台 webhook 令牌列，验签只走 webhook_secret
                _clear_gh_webhook_token(repo_key, provider)
            return _apply_credential_gate(
                repo_key, {"message": "仓库托管成功", "webhook_id": hook_id, **_bot_result},
                _mark_fn=_gh_mark, _finalize=_finalize_host_write)
        except HTTPException as _he:
            # 失败阶段沿用 detail.step（如 owner_token / token_missing），避免所有 HTTP 类
            # 失败都被误标成 precheck_permission，掩盖真实卡点（前端「修复」入口据 stage 引导）。
            _he_detail = getattr(_he, "detail", None)
            _gh_mark("partial", _host_fail_step(_he_detail),
                     _host_error_text_for(_host_http_error_code(_he_detail), _he_detail))
            # Issue #7632：失败出口一次上游对账（吞错，不改原始失败响应）。
            _post_failure_reconcile(
                repo_key, provider, owner, repo_name,
                _gh_hook_token or _owner_token or api_token, webhook_url,
                str(_he_detail or _he)[:_ERR_TEXT_MAX])
            raise
        except Exception as e:
            # Issue #455: 502 带上下文（stage/上游状态/retryable），原文仅落日志防泄露
            # 建 webhook 被权限拒绝要单独归类，不能混成“仓库不存在”的上游 404。
            _gh_code = _classify_host_failure(e, "github_web")
            _gh_mark("partial", "github_host", _host_error_text_for(_gh_code, e))
            log.warning(f"host_repo GitHub failed: {e}")
            # Issue #7632：失败出口一次上游对账（带冷却，吞错，不改原始失败结论）。
            _post_failure_reconcile(
                repo_key, provider, owner, repo_name,
                _gh_hook_token or _owner_token or api_token, webhook_url,
                str(e)[:_ERR_TEXT_MAX])
            # Issue #5464：权限类 403 可操作，暂时性错误才 502 可重试
            raise _host_failure_exception("github_host", e, _gh_code)

    # ===== GitCode 仓库托管 =====
    # Issue #345: 改用统一入口读取全局 bot 配置
    # bot 全局配置（B 批：卡驱动来源链 bot_token/bot_username，零平台分支）
    global_bot_token = _hcfg["bot_token"]
    global_bot_username = _hcfg["bot_username"]

    # Issue #3427（复审 Spec-2）：通用分支与 GitHub 同口径——解析器显式命中
    # 仓库级 bot（source=rc）时，写库不得回填 host_user_id（否则转路径 B 后
    # 后续解析器跳过 rc，显式绑定在 gitee/gitlab 上失效）。webhook 仍可按
    # _use_path_b 用用户 token + 随机密钥，凭据解析则恒定回 rc。
    _vcs_source = _cred_source

    # Issue #5472（复审 minor）：rc 校验必须前移到 owner/webhook token 选择与
    # _v5_host_precheck 之前。否则「无显式用户令牌 + 仅有失效 rc」时，预检先用
    # 失效 rc 401/403 抛出，旧凭据得不到清理；且 path B 的 webhook_token 会残留
    # 已失效的旧 rc 令牌。repo_key/marker 提前派生复用。
    repo_key = to_repo_key(body.full_name, provider=provider)
    _mark = _host_status_marker(repo_key)
    _bot_usable = False
    if _vcs_source == "rc":
        _rc_user = (getattr(_cred, "login", "") or "") or _bound_repo_bot_username(
            repo_key, api_token, "")
        _rc_val = _validate_and_maybe_invalidate_rc(
            provider, api_token, owner, repo_name, _rc_user, repo_key, "host")
        if _rc_val.get("usable"):
            _bot_usable = True
            log.info(f"host: repo bound to repo-level bot (source=rc) and permission "
                     f"verified, skip global bot invite {owner}/{repo_name}")
        else:
            _rc_state = str(_rc_val.get("state") or "")
            log.warning(f"host: repo-level bot credential not usable "
                        f"repo={repo_key} state={_rc_state} "
                        f"reason={_rc_val.get('reason')} http={_rc_val.get('http_code')} "
                        f"-> fall back to invite")
            # 失效/未知都按「普通仓库」口径走邀请；保留解析器命中的全局 bot 选择。
            _vcs_source = "global"
            # 旧 rc 令牌已失效，绝不能再被当作所有者令牌去邀请/建 hook；
            # 仅显式用户令牌可作为所有者身份（缺失即结构化失败，不误用坏令牌）。
            _owner_token = _host_identity.resolve_owner_token(
                _legacy_user_token, "global", "")
            _mark("partial", "validate_rc_bot",
                  _host_error_text("credential_invalid_auto_fixable"
                                   if _rc_state == "invalid"
                                   else "upstream_unavailable"))

    # webhook 路径：方言强制（gitlab_v4 必须随机密钥）或没配 bot token 时走 B。
    # bot_token 本身仍用于「邀请 bot 协作者 + 仓库回帖凭据」，与 webhook 路径无关——
    # 此前把它置空来选路径，等于把「bot 出镜」一起关掉了。
    # Issue #5472（复审 minor）：必须在 rc 校验之后——失效 rc 已在上面清理并让
    # _owner_token 回落到显式用户令牌，path B 才不会把旧 rc 令牌残留进 webhook_token。
    _use_path_b = resolve_use_path_b(_hcfg, global_bot_token)
    if _use_path_b:
        # 路径 B：无全局 Bot Token，用「所有者」Token 建 webhook
        # （回归修复：原实现用 api_token——那是解析器命中的 bot 令牌，必然 403）
        webhook_token = _path_b_owner_token()
        # 生成随机 webhook 验证密钥（与 token 解耦，避免 token 刷新导致 webhook 验证失败）
        import secrets as _secrets
        _webhook_secret = _secrets.token_urlsafe(32)
    else:
        # 路径 A：webhook 统一用全局 bot token 创建/查（方案 C）
        webhook_token = global_bot_token
        # 2026-12-19：random 模式下同样用仓库级随机密钥（不把 bot token 写进 hook）
        _webhook_secret = resolve_hosting_webhook_secret()

    # 前置身份/权限校验（Issue #3580 对齐 PR #1854）：按方言分派。
    # gitlab_v4 走 provider 端口（/user 取 username、members/all 取权限）；
    # github 已在上面独立分支返回；其余（gitcode/gitee v5）走 _v5_host_precheck
    # 并把 _fail_record 传入（Issue #3427：预检各失败出口在函数内落 host_error）。
    try:
        if _dialect == "gitlab_v4":
            # 预检是「以仓库所有者身份」查身份与权限，必须用 owner 令牌（回归修复）
            _gitlab_host_precheck(provider, owner, repo_name, _owner_token)
        else:
            _v5_host_precheck(provider, owner, repo_name, _owner_token, user, _fail_record)
    except HTTPException as _he:
        if _dialect == "gitlab_v4":
            # 同 GitHub 分支：预检/建 hook 的真实卡点阶段优先，不一律记成 precheck_permission
            _he_detail = getattr(_he, "detail", None)
            _fail_record(_host_fail_step(_he_detail), _host_http_error_code(_he_detail),
                         "partial", _err=_he_detail)
        raise

    try:
        from src.domains.mgmt.user.repo_manager import add_collaborator, accept_invite_for_repo, get_member_permission, _RateLimitedError
        # 通用段（gitee_v5）：前缀按本次判定的 provider 派生（实弹 2026-11-13：
        # 裸 to_repo_key 恒默认 gitcode，gitee 仓 webhook 建对了但库内键写错前缀）
        # repo_key/_mark 已在上方 rc 校验前派生（Issue #5472 复审 minor）。

        # Issue #3580 G2（对齐 PR #1854）：GitLab 先落占位行，建 hook 成功后由下方
        # add_managed_repo 覆盖为真实 id；并发由 repo_key 唯一键 + 入口的归属校验兜住，
        # 失败态由 _mark 记为 partial/failed。
        # Issue #7632：占位传 None（保留哨兵）而不是显式 0——重托管已登记仓时，后续
        # 任何一步失败都不得把既有 hook id 清零（新建行 INSERT 仍落默认 0）。
        if _dialect == "gitlab_v4":
            user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=None,
                                     host_user_id=str(user["id"]), org_id=_org_id)
            _mark("hosting", "reserve", "")

        # 1) 邀请 bot 为维护者（owner token 必需）→ 2) bot 接受 → 3) bot 自查权限
        # 原则：凡能查/能建一律 bot token；owner token 仅身份确认 + 本步邀请
        # Issue #372: 路径 B（无全局 bot token）跳过 bot 协作者流程
        # Issue #372 §16.1: 路径 A bot 协作者失败时降级到路径 B（不 raise 502）
        import secrets as _secrets
        # collab token 与 webhook 路径解耦：gitlab_v4 的 bot_token 恒空（路径 B），
        # 但 bot 仍应被邀为维护者并持有回帖凭据（此前因此变成"用户身份回帖"）。
        # bot 是否「真的可用」与 webhook 走哪条路径是两件事（审查三-1）：
        # gitlab_v4 的 webhook 必须路径 B，但 bot 若能进这个仓就应落下 bot 凭据。
        # 回归修复：邀请是「以仓库所有者身份」的动作，只能用 owner 令牌；
        # 解析器命中 rc（仓库已显式绑定 bot）时跳过全局 bot 邀请——
        # 与 GitHub 分支 `_gh_source != "rc"` 同口径，绑定接口已校验 bot 权限。
        if _vcs_source == "rc":
            # Issue #5464（复审 Required-2）：rc 不是免检通行证，先验真实权限再决定是否复用。
            _fb = _apply_stale_rc_fallback(
                provider, repo_key=repo_key, api_token=api_token, owner=owner,
                repo_name=repo_name, cred_login=getattr(_cred, "login", "") or "",
                use_path_b=_use_path_b, global_bot_token=global_bot_token,
                owner_token=_owner_token, webhook_token=webhook_token)
            if _fb["invalidated"]:
                api_token = _fb["api_token"]
                webhook_token = _fb["webhook_token"]
                _vcs_source = ""
                _bot_usable = False
                _mark("partial", "rebind_bot", "仓库级机器人凭据已失效，已重新邀请机器人")
        # rc 校验已前移到预检之前（Issue #5472 复审 minor），此处只消费结果。
        if not _bot_usable and global_bot_token and global_bot_username and _owner_token:
            _mark("partial", "invite_bot", "")
            ok, add_err = add_collaborator(_owner_token, owner, repo_name, global_bot_username, "maintainer")
            if ok:
                _bot_usable = True
            if not ok:
                # 兜底：add_collaborator 失败可能是已成员/已邀请，用 bot token 自查确认
                try:
                    bot_perm = get_member_permission(global_bot_token, owner, repo_name, global_bot_username)
                    access_level = (bot_perm or {}).get("access_level", 0) or 0
                except _RateLimitedError as _rl:
                    log.warning(f"host: perm check rate-limited (non-fatal), mark bot_missing: {_rl}")
                    _retry_after = _upstream_retry_after(_rl)
                    _rl_text = _host_rate_limited_text(_rl)
                    _mark("bot_missing", "check_bot", _rl_text)
                    raise HTTPException(
                        status_code=429,
                        detail=_host_rate_limited_detail(
                            "check_bot", _rl, message=_rl_text,
                            retry_after=_retry_after, step="check_bot",
                            host_status="bot_missing", missing=["bot"]),
                        headers={"Retry-After": str(_retry_after)})
                except Exception:
                    # §16.1: 非限流异常（401/404）→ 降级到路径 B
                    log.warning(f"host: path A get_member_permission failed, falling back to path B")
                    _use_path_b = True
                    webhook_token = _path_b_owner_token()
                    _webhook_secret = _secrets.token_urlsafe(32)
                    _mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)
                else:
                    if access_level >= 40:
                        _bot_usable = True
                        log.info(f"host: add_collaborator failed but bot {global_bot_username} already maintainer (access_level={access_level}) in {owner}/{repo_name}, continue")
                    else:
                        # §16.1: bot 权限不足 → 降级到路径 B（原 raise 502）
                        log.warning(f"host: bot access_level={access_level} < 40, falling back to path B")
                        _use_path_b = True
                        webhook_token = _path_b_owner_token()
                        _webhook_secret = _secrets.token_urlsafe(32)
                        _mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)

            # Accepting the repository bot's invitation is independent of the webhook
            # path: path B only picks which token builds the webhook, while GitCode is
            # invite-based and the bot stays a non-member until this call succeeds.
            if not accept_invite_for_repo(global_bot_token, owner, repo_name):
                log.warning(f"host: no invite to accept for {owner}/{repo_name}, bot may already be member")

            if not _use_path_b:
                # 校验 bot 已是维护者（access_level>=40）——用 bot token；限流/失败允许降级继续（方案 B）
                try:
                    bot_perm = get_member_permission(global_bot_token, owner, repo_name, global_bot_username)
                    access_level = (bot_perm or {}).get("access_level", 0) or 0
                    if access_level < 40:
                        # §16.1: 权限不足 → 降级到路径 B（原 raise 502）
                        log.warning(f"host: bot perm check inconclusive (level={access_level}), falling back to path B")
                        _use_path_b = True
                        webhook_token = _path_b_owner_token()
                        _webhook_secret = _secrets.token_urlsafe(32)
                        _mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)
                except _RateLimitedError as _rl:
                    # 限流：权限未判定，继续 webhook（不阻塞），host_status 待 dashboard 复查
                    log.warning(f"host: perm check rate-limited (continue): {_rl}")
                except Exception:
                    # §16.1: 非限流异常 → 降级到路径 B
                    log.warning(f"host: path A perm check failed, falling back to path B")
                    _use_path_b = True
                    webhook_token = _path_b_owner_token()
                    _webhook_secret = _secrets.token_urlsafe(32)
                    _mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)

        elif not _bot_usable:
            # 无 owner 令牌（用户未绑定该平台令牌）或 rc 已失效且无法邀请 → 后续
            # 以结构化失败收场；文案由外层按真实阶段落库。
            log.warning(f"host: no usable bot flow for {owner}/{repo_name} "
                        f"(owner_token_missing or invalid rc), skip bot invite")

        # 4) webhook：路径 A 用 bot token 查/建；路径 B 用用户 token + 随机密钥
        # Issue #5374：owner 判定在写库前统一算一次（原只在复用分支内定义，创建分支
        # 写库时拿不到，路径 A 的 stale secret 清理无从判断）。
        _owner_webhook = _owner_webhook_mode(_hcfg, _use_path_b)
        try:
            existing_id = _hcfg["find_webhook"](webhook_token, owner, repo_name, webhook_url)
        except Exception as _fe:
            # 查询现有 webhook 失败：绝不能当成"没有 hook"继续建（会重复挂同 URL 两条），
            # 也要给出结构化失败而不是裸 500（GitLab 适配器已不再吞异常）。
            log.warning(f"host: query existing webhook failed: {_fe}")
            _fe_code = _classify_host_failure(
                _fe, _hcfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
            from src.domains.mgmt.user.db import set_host_status as _shs
            _shs(repo_key, "webhook_missing", "query_webhook",
                 _host_error_text_for(_fe_code, _fe))
            # Issue #7632：失败后一次上游对账（带冷却）——查询失败≠hook 不存在，
            # 对账内部对异常同样不猜不清，只在拿到明确结论时覆盖状态。
            _post_failure_reconcile(repo_key, provider, owner, repo_name,
                                    webhook_token, webhook_url, str(_fe)[:_ERR_TEXT_MAX])
            # Issue #7632 复审：查询阶段的确定性失败（凭据失效 401 / 无 hooks 权限 403 /
            # 仓库不存在 404 / 限流 429）必须保留可操作文案与正确状态码；只有真正
            # 「说不清原因」的查询失败才回通用 502「请稍后重试」。
            _fe_status = _upstream_status_code(_fe)
            # Issue #5993 能力位（原 #7632 的方言分支收敛）：gitee_v5 家族的
            # 401/404 上报可操作 502 详情，读 hcfg 能力位（卡派生），不写方言二元分支。
            if _hcfg.get("webhook_query_40x_detail") and _fe_status in (401, 404):
                raise HTTPException(status_code=502,
                                    detail=_gitcode_webhook_502_detail(_fe_status, owner, repo_name))
            if _fe_code in _HOST_PERMISSION_CODES or _fe_code == "rate_limited":
                raise _host_failure_exception("query_webhook", _fe, _fe_code)
            raise HTTPException(status_code=502, detail={
                "code": 502, "error_code": "WEBHOOK_QUERY_FAILED",
                "message": "查询现有 webhook 失败，未重复创建，请稍后重试托管",
                "host_status": "webhook_missing", "missing": ["webhook"],
                "step": "query_webhook",
            })
        if existing_id:
            # Issue #5464 / Issue #5374 S1：复用判定收敛到 `resolve_webhook_reuse`（唯一实现）。
            # 这条分支是 GitHub 反复托管错位的原始缺陷面：旧的 `if _use_path_b:` 判定下
            # owner 模式（github_web）既不删旧也不重建，却在下方把新生成的密钥写库 →
            # 「库新、VCS 旧」，且复用是幂等返回，重托管永不自愈（投递全量 403）。
            # 原 `_existing_webhook_decision()`（#5464）的决策表已并入该 helper：owner 模式
            # 有库内密钥 → reuse 且不轮换；owner 模式无密钥 / 路径 A 残留 stale secret → rebuild；
            # 删旧失败 → error（loud fail，不写 secret/token）。
            _reuse = _apply_webhook_reuse(
                _hcfg, repo_key, existing_id, _owner_webhook,
                remove_args=(webhook_token, owner, repo_name),
                actor_user_id=user.get("id") or 0, mark=_mark, entry="host_repo",
                webhook_url=webhook_url)
            existing_id = _reuse["hook_id"]
            _webhook_secret = _reuse["secret"]
            _hook_rebuilt = _reuse_rebuilt(_reuse)
        if existing_id:
            # P1-2: 路径 B 成功时写空串（不写 stale 用户 token），webhook 验证依赖 webhook_secret
            _db_webhook_token = ""  # 2026-12-19: 凭据列不再写任何访问凭据
            user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=existing_id,
                                     **{_hcfg["db_token_field"]: _db_webhook_token,
                                        _hcfg["db_bot_token_field"]: _bot_db_fields(_hcfg, usable=_bot_usable)[0]},
                                     bot_username=_bot_db_fields(_hcfg, usable=_bot_usable)[1],
                                     org_id=_org_id,
                                     host_user_id=(user["id"] if (_use_path_b and _vcs_source != "rc") else 0), webhook_secret=_webhook_secret,
                                     # Issue #4241：落盘本次实际注册地址
                                     webhook_url=webhook_url)
            return _apply_credential_gate(
                repo_key, {"message": ("仓库已托管（已重建 webhook）" if _hook_rebuilt
                                       else "仓库已托管（复用已有 webhook）"),
                           "webhook_id": existing_id,
                           "webhook_verified": _reuse.get("verified")},
                _mark_fn=_mark, _finalize=_finalize_host_write)

        # 路径 B: webhook_password 用随机密钥；路径 A: 用 bot token
        try:
            hook_id = _hcfg["setup_webhook"](
                webhook_token, owner, repo_name, webhook_url,
                # Issue #5374 S1：第三参统一为 owner_webhook 语义（不再传 use_path_b）
                **_hcfg["setup_webhook_kwargs"](
                    _webhook_secret, webhook_token, _owner_webhook))
            _audit_hook_created(repo_key, provider, hook_id, user.get("id") or 0,
                                entry="host_repo", after_rebuild=_hook_rebuilt)
        except RuntimeError as _wh_err:
            # 区分 token 失效(401) / 仓库不存在于本平台(404)，给出可操作文案（host-repo-provider-routing-fix-design.md）
            import re as _re
            _msg = str(_wh_err)
            _codes = _re.findall(r"\((\d{3})\)", _msg)
            _code = int(_codes[0]) if _codes else 0
            _mark("webhook_missing", "create_webhook",
                  _host_error_text("permission_denied" if _code in (401, 403) else "repo_not_found" if _code == 404 else "webhook_failed"))
            # Issue #7632：建 hook 失败后一次上游对账（find_webhook 已确认无 hook
            # 的场景由对账复核；命中残留 hook 则复用写回，不静默丢弃本地凭据）。
            _post_failure_reconcile(repo_key, provider, owner, repo_name,
                                    webhook_token, webhook_url, _msg[:_ERR_TEXT_MAX])
            if _code in (401, 404):
                raise HTTPException(status_code=502, detail=_gitcode_webhook_502_detail(_code, owner, repo_name))
            raise
        # 清理同名旧仓库残留的 DB 数据（同上）
        from src.domains.runtime.onboarding import cleanup_stale_repo_data
        cleanup_stale_repo_data(repo_key)
        # P1-2: 路径 B 成功时写空串（不写 stale 用户 token），webhook 验证依赖 webhook_secret
        _db_webhook_token = ""  # 2026-12-19: 凭据列不再写任何访问凭据
        user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=hook_id,
                                 **{_hcfg["db_token_field"]: _db_webhook_token,
                                    _hcfg["db_bot_token_field"]: _bot_db_fields(_hcfg, usable=_bot_usable)[0]},
                                 bot_username=_bot_db_fields(_hcfg, usable=_bot_usable)[1],
                                 org_id=_org_id,
                                 host_user_id=(user["id"] if (_use_path_b and _vcs_source != "rc") else 0), webhook_secret=_webhook_secret,
                                 # Issue #4241：落盘本次实际注册地址
                                 webhook_url=webhook_url)
        return _apply_credential_gate(
            repo_key, {"message": "仓库托管成功", "webhook_id": hook_id,
                       "web_url": _repo_web_url(repo_key)},
            _mark_fn=_mark, _finalize=_finalize_host_write)
    except HTTPException:
        raise
    except Exception as e:
        # 兜底：失败但 webhook 可能已建，标记状态避免死循环，仍可进入项目
        _outer_code = _classify_host_failure(
            e, _hcfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
        try:
            _mark("partial", "host_setup", _host_error_text_for(_outer_code, e))
        except Exception:
            pass
        log.warning(f"host_repo failed (outer): {e}")
        # Issue #7632：失败即对账（带冷却）；webhook_token/webhook_url 在大 try
        # 开始前已赋值（路径 A/B 分支各自完成），此处直接复用。
        _post_failure_reconcile(repo_key, provider, owner, repo_name,
                                webhook_token, webhook_url, str(e)[:_ERR_TEXT_MAX])
        # Issue #5464：权限/凭据类 → 403 可操作；网络/5xx → 502 可重试。
        # 不再把权限文案塞进 502「托管服务暂时不可用」的混合壳里。
        raise _host_failure_exception("host_setup", e, _outer_code)


def _bot_db_fields(cfg: dict, usable: "bool | None" = None) -> tuple:
    """仓库 bot 凭据落库口径（hosting 与 repair 共用）。

    只有 bot **确实可用**时才落 token + username：
      · 有全局 bot 且已邀为协作者（usable=True）→ 写两者，回帖/推送走 bot；
      · 没有全局 bot，或邀请失败回落路径 B（usable=False）→ 两者都留空，
        让推送/回帖改走派发身份的用户 token。
    只写 username 而不写 token 是最坏形态：回帖身份会去用一个空 token 的
    「bot 账号」，把用户身份这条退路堵死。
    """
    tok = str(cfg.get("bot_token") or "")
    ok = bool(tok) if usable is None else bool(usable and tok)
    return (tok, str(cfg.get("bot_username") or "")) if ok else ("", "")


def _vcs_role_label(provider: str, result: dict) -> tuple[str, str]:
    """归一化 provider 权限结果为 (canonical role, permission)。"""
    raw = str(result.get("role") or "").strip().lower()
    try:
        level = int(result.get("access_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if raw in ("admin", "owner"):
        return "admin", "write"
    if raw in ("maintain", "maintainer"):
        return "maintainer", "write"
    if raw in ("developer", "write", "push"):
        return "developer", "write"
    if raw in ("read", "pull", "reporter", "triage"):
        return "read", "read"
    if level >= 50:
        return "admin", "write"
    if level >= 40:
        return "maintainer", "write"
    if level >= 30:
        return "developer", "write"
    if level >= 20:
        return "read", "read"
    return "none", "none"


@router.get("/{owner}/{repo}/vcs-role", operation_id="repos_vcs_role",
            summary="Get the current user's VCS role in a repository",
            description="Queries the provider with the current user's own credential. Returns canonical role plus explicit known/none/unknown state; never uses the bot token.")
def get_repo_vcs_role(owner: str, repo: str,
                      provider: str = Query("", description="平台；空则按 managed_repos 解析"),
                      user: dict = Depends(require_org_member)):
    """用户在该仓库的真实 VCS 角色；Grape 角色与 VCS 角色不混用。"""
    from src.kernel.repo_key import to_repo_key
    from src.api.deps import check_repo_access

    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    prov = str(provider or "").lower() or (repo_key.split(":", 1)[0] if ":" in repo_key else "gitcode")
    check_repo_access(user, repo_key)
    uid = str(user.get("id") or "")
    identity = None
    login = ""
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens

        for ident in get_user_identities_with_tokens(uid):
            if str(ident.get("provider") or "").lower() == prov:
                identity = ident
                login = str(ident.get("external_login") or ident.get("username") or "")
                break
    except Exception:  # noqa: BLE001
        identity = None
    token = user_db.get_user_platform_token(uid, prov)
    if not token and identity:
        token = str(identity.get("access_token") or "")
    if not token:
        # 有 provider 身份但 token 解不开（key 轮换/迁移）≠ 没授权；不能显示未授权。
        if identity:
            return {"provider": prov, "vcs_role": "unknown", "vcs_permission": "unknown",
                    "vcs_status": "unknown", "reason": "CREDENTIAL_UNREADABLE"}
        return {"provider": prov, "vcs_role": "none", "vcs_permission": "none",
                "vcs_status": "none", "reason": "NO_USER_CREDENTIAL"}
    if not login:
        try:
            from src.domains.mgmt.vcs.factory import resolve_provider

            adapter = resolve_provider(prov)
            login = str(adapter.get_user_login(token) or "") if adapter else ""
        except Exception:  # noqa: BLE001
            login = ""
    if not login:
        return {"provider": prov, "vcs_role": "unknown", "vcs_permission": "unknown",
                "vcs_status": "unknown", "reason": "NO_PROVIDER_LOGIN"}
    if owner.lower() == login.lower():
        return {"provider": prov, "vcs_role": "admin", "vcs_permission": "write",
                "vcs_status": "known", "reason": "REPO_OWNER"}
    try:
        from src.domains.mgmt.user import repo_manager as _rm

        res = _rm.vcs_user_permission_status(prov, token, owner, repo, login)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"vcs-role probe failed repo={owner}/{repo} provider={prov}: {exc}")
        return {"provider": prov, "vcs_role": "unknown", "vcs_permission": "unknown",
                "vcs_status": "unknown", "reason": "PROVIDER_ERROR"}
    state = str(res.get("state") or "unknown")
    if state == "denied":
        return {"provider": prov, "vcs_role": "none", "vcs_permission": "none",
                "vcs_status": "none", "vcs_role_raw": "", "reason": "UPSTREAM_DENIED"}
    if state != "ok":
        return {"provider": prov, "vcs_role": "unknown", "vcs_permission": "unknown",
                "vcs_status": "unknown", "reason": "PROVIDER_UNVERIFIABLE"}
    role, permission = _vcs_role_label(prov, res)
    out = {"provider": prov, "vcs_role": role, "vcs_permission": permission,
           "vcs_status": "known" if role != "none" else "none",
           "vcs_role_raw": str(res.get("role") or ""), "access_level": int(res.get("access_level") or 0)}
    if role == "none":
        out["reason"] = "ROLE_NONE"
    return out


def _can_refresh_other_user(user: dict, repo_key: str) -> bool:
    if str(user.get("token_type") or "") == "admin":
        return True
    if str(user.get("role") or "") == "admin" or bool(user.get("is_platform_admin")):
        return True
    uid = str(user.get("id") or "")
    if not uid:
        return False
    try:
        from src.domains.mgmt.user.org_db import get_member_role, get_repo_org_id
        org_id = get_repo_org_id(repo_key)
        if not org_id:
            return False
        return get_member_role(uid, org_id) in ("owner", "admin")
    except Exception:  # noqa: BLE001
        return False


class VcsRoleRefreshBody(BaseModel):
    user_id: str = ""


@router.post("/{owner}/{repo}/vcs-role/refresh", operation_id="repos_vcs_role_refresh",
             summary="Refresh VCS role binding for a repository",
             description="Probes the provider with the target user's credential, persists the snapshot and converges the repo-level authz binding. Refreshing the caller is always allowed; refreshing another user requires organization or platform admin.")
@audited
def refresh_repo_vcs_role(owner: str, repo: str,
                          body: VcsRoleRefreshBody | None = Body(default=None),
                          provider: str = Query("", description="平台；空则按 managed_repos 解析"),
                          user: dict = Depends(require_no_session_token_or_admin)):
    from src.kernel.repo_key import to_repo_key
    from src.domains.authz.vcs_role_sync import refresh_user_role

    query_provider = str(provider or "").strip().lower()
    if query_provider:
        repo_key = resolve_managed_repo_key(
            owner, repo, provider=query_provider) or to_repo_key(f"{owner}/{repo}")
    else:
        repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    prov = repo_key.split(":", 1)[0] if ":" in repo_key else "gitcode"
    is_admin = str(user.get("token_type") or "") == "admin" or bool(user.get("is_platform_admin"))
    if not is_admin:
        _require_repo_access(user, repo_key)
    caller_id = str(user.get("id") or "").strip()
    target_id = str((body.user_id if body else "") or caller_id).strip()
    if not target_id:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "USER_ID_REQUIRED", "message": "user_id is required"})
    if target_id != caller_id and not _can_refresh_other_user(user, repo_key):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "权限不足：仅本人或管理员可刷新该用户的仓库权限"})
    res = refresh_user_role(target_id, repo_key, trigger="manual")
    state = str(res.get("state") or "")
    role = str(res.get("vcs_role") or "")
    if state == "ok":
        if not role:
            role = "unknown"
        vcs_status = "known" if role != "none" else "none"
    elif state == "denied":
        role = "none"
        vcs_status = "none"
    else:
        role = "unknown"
        vcs_status = "unknown"
    out = {"provider": prov, "repo_key": repo_key, "target_user_id": target_id,
           "vcs_role": role, "vcs_status": vcs_status, **res}
    log_audit(
        "authz_vcs_role_refresh",
        user_id=target_id,
        operator_id=caller_id,
        detail={
            "repo_key": repo_key,
            "provider": prov,
            "target_user_id": target_id,
            "trigger": "manual",
            "state": str(res.get("state") or ""),
            "action": str(res.get("action") or ""),
            "granted": bool(res.get("granted")),
            "revoked": list(res.get("revoked") or []),
        },
    )
    return out


@router.get("/{owner}/{repo}/host-failure", operation_id="repos_host_failure",
            summary="Get last hosting failure", description="Returns the last hosting failure stage/reason for a repository, including unregistered repos (Issue #5472). Read-only; never returns credentials.")
def get_repo_host_failure(owner: str, repo: str,
                          provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                          user: dict = Depends(require_no_session_token)):
    """查询最近一次托管失败阶段/原因（含未注册仓库，Issue #5472）。

    注册仓读 managed_repos.host_*；未注册仓读 grape_t_repo_host_failures。只返回阶段与
    可读原因，不含 token/内部 URL。未传 provider 时对跨平台候选逐仓探测，避免
    github/gitee 的未注册失败记录被默认 gitcode 前缀遮蔽（Issue #5472 复审 minor）。
    """
    from src.kernel.repo_key import repo_key_candidates, to_repo_key
    from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
    from src.domains.mgmt.user.db import (
        get_host_detail as _get_host_detail,
        get_host_failure as _get_host_failure,
        managed_repo_exists as _managed_exists,
    )
    _rk, _cands = _resolve_rk(f"{owner}/{repo}", provider=provider)
    if provider:
        _keys = [to_repo_key(f"{owner}/{repo}", provider=provider)]
    else:
        # 保留解析结果优先，再补齐跨平台候选（未注册仓解析器只会回落 gitcode）。
        _keys = ([_rk] if _rk else []) + list(_cands or [])
        for _k in repo_key_candidates(f"{owner}/{repo}"):
            if _k not in _keys:
                _keys.append(_k)

    _managed_hits = [_k for _k in _keys if _managed_exists(_k)]
    if not provider and len(_managed_hits) > 1:
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "REPO_PLATFORM_AMBIGUOUS",
            "message": "同名仓库在多个平台都有托管，请先选择具体平台再查询",
            "candidates": _managed_hits,
        })
    if _managed_hits:
        _k = _managed_hits[0]
        _d = _get_host_detail(_k)
        return {"repo_key": _k, "registered": True,
                "host_status": _d.get("status", ""), "host_step": _d.get("step", ""),
                "host_error": _d.get("error", ""), "updated_at": _d.get("updated_at", "")}

    _failure_hits = []
    for _k in _keys:
        _f = _get_host_failure(_k)
        if _f:
            _failure_hits.append(_f)
    if not provider and len(_failure_hits) > 1:
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "REPO_PLATFORM_AMBIGUOUS",
            "message": "同名仓库在多个平台都有失败记录，请先选择具体平台再查询",
            "candidates": [f["repo_key"] for f in _failure_hits],
        })
    if _failure_hits:
        _f = _failure_hits[0]
        return {"repo_key": _f["repo_key"], "registered": False,
                "host_status": _f["status"], "host_step": _f["step"],
                "host_error": _f["error"], "updated_at": _f["updated_at"]}
    _fallback = _keys[0] if _keys else to_repo_key(f"{owner}/{repo}", provider=provider)
    return {"repo_key": _fallback, "registered": False, "host_status": "",
            "host_step": "", "host_error": "", "updated_at": ""}


@router.post("/{owner}/{repo}/repair-host", operation_id="repos_repair_host", summary="Repair hosting", description="Self-heals an unfinished hosting flow (bot not joined / webhook missing). Idempotent; uses owner-token invite + bot-token webhook, skipping the invite when the bot is already a maintainer.",
             responses={
                 403: {"description": "Permission or credential rejected by the upstream "
                                      "platform (token cannot manage hooks, or the repository "
                                      "is hosted by another account)."},
                 409: {"description": "Webhook state conflict (webhook_mismatch): the upstream "
                                      "hook differs from the recorded one."},
                 429: {"description": "Upstream platform rate limit hit; retry later."},
                 502: {"description": "Other upstream failure while repairing the webhook."},
                 503: {"description": "Hosting ownership could not be read "
                                     "(REPO_OWNERSHIP_CHECK_UNAVAILABLE); retry later."},
             })
@audited
def repair_host(owner: str, repo: str, provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                user: dict = Depends(require_no_session_token)):
    """方案 F-4：自愈未完成的托管流程（bot 未加入 / webhook 未创建），幂等。

    流程：需要 owner token 邀请 + bot token 建 webhook；判定 bot 已是维护者则跳过邀请；
    返回修复后的 host_status。

    Issue #372: 按 provider 统一分流（get_hosting_provider_config），路径 B 支持无全局 bot token。
    """
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config, _RateLimitedError
    from src.domains.mgmt.user.db import get_webhook_url, set_host_status
    from src.api.deps import get_user_token_with_refresh, get_user_github_token_with_refresh

    # B 批实弹修复（2026-11-13）：provider 必须来自已托管行的真实前缀。
    # 裸 to_repo_key 默认 gitcode → github/gitee 仓的 repair 会打错平台 API
    # （日志实锤：repair github 仓却 POST gitcode.com/.../hooks → 404 Project not found）。
    # 复用 resolve_managed_repo_key 的候选集探针（读 managed_repos 取真实前缀）。
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
    repo_key, _rk_cands = _resolve_rk(f"{owner}/{repo}", provider=provider)
    if not repo_key:
        if _rk_cands:
            # 同名仓多平台并存且调用方没声明平台 —— 拒绝猜（猜错就修另一个平台的仓）
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "error_code": "REPO_PLATFORM_AMBIGUOUS",
                "message": "同名仓库在多个平台都有托管，请先选择具体平台再修复托管",
                "candidates": _rk_cands,
            })
        repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    from src.api.deps import check_repo_write_access
    from src.domains.mgmt.user.db import managed_repo_exists

    # Issue #2126: 修复过程诊断落库助手
    _mark = _host_status_marker(repo_key, "repair_host")

    # owner token 按 provider 分流
    _provider, _, _ = parse_repo_key(repo_key)
    # B 批：token 解析零平台分支（repo_key 前缀派生 provider）
    api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=_provider)
    if not api_token:
        _mark("partial", "user_token", _host_error_text("token_missing"))
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_NOT_BOUND",
            "message": "缺少用户 API Token，请重新登录",
            "missing": ["token"], "step": "user_token"})

    # Issue #671：未注册仓（托管链路缺口）也要有修复入口——check_repo_access 依赖
    # managed_repos/user_repos，未注册仓直接 403。是否**有权**认领由下面的统一闸门判，
    # 这里只负责让缺口仓进得来（不再用「能读到仓」自证权限）。
    try:
        check_repo_write_access(user, repo_key, "repo.settings.write")
    except HTTPException:
        if managed_repo_exists(repo_key):
            raise
        log.info(f"repair_host: unregistered repo {repo_key} enters claim gate")

    # Issue #7632：修复会写 host_user_id（他人行 → 调用者 / owner 路径 → 0），等于一次
    # 归属变更，必须先过归属闸门。两个分支覆盖**全部**行状态——复审 CS3-08：原实现只在
    # 「未注册仓」的 except 分支判认领，已注册但 host_user_id 为空/0 的历史路径 A 行
    # 会被 `_row_uid not in ("0","None")` 跳过，等于仍可被任意成员认领。
    try:
        from src.domains.mgmt.user.db import get_managed_repo_owner_row_strict
        _row = get_managed_repo_owner_row_strict(repo_key) or {}
        _row_uid = str(_row.get("host_user_id") or "")
        _me = str(user.get("id") or "")
        if _row_uid in ("", "0", "None"):
            # 无托管人：未注册行，或历史路径 A 留下的 0/None。认领资格与 /host、
            # bot-token 同口径（平台管理员 / 组织 owner-admin / 该仓上游**仓库管理员或
            # 组织所有者**——40=维护者不够，见复审 F1）。
            if not _claim_allowed(user, repo_key):
                _raise_claim_forbidden(user, repo_key)
            log.info(f"repair_host: {repo_key} passed claim gate (no host recorded)")
        elif _row_uid != _me and not _repo_takeover_override(user, repo_key):
            # strict 行只带 host_user_id（不含 host_login），直接用会让文案恒回退
            # 「另一位用户」；托管人 VCS 用户名从既有 helper 取（复审补充观察 1）。
            _repair_login = str(_row.get("host_login") or "").strip() or "另一位用户"
            if _repair_login == "另一位用户":
                try:
                    from src.domains.mgmt.user.db import get_host_vcs_username
                    _repair_login = get_host_vcs_username(repo_key) or "另一位用户"
                except Exception:  # noqa: BLE001 - 文案取不到不影响判定
                    pass
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_HOSTED_BY_OTHER",
                "message": f"该仓库已由 {_repair_login} 托管，修复托管会变更归属；"
                           "需要该仓上游仓库管理员或组织所有者（admin/owner）操作",
                "host_user": _repair_login})
    except HTTPException:
        raise
    except Exception as _re:  # noqa: BLE001 - 归属不可判定即拒绝（P2/CS3-02 fail-closed）
        log.warning(f"repair_host: ownership gate lookup failed ({repo_key}): {_re}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
            "message": "暂时无法确认该仓库的托管归属，请稍后重试修复",
            "retryable": True})

    _cfg = get_hosting_provider_config(_provider)
    bot_token = _cfg["bot_token"]
    bot_username = _cfg["bot_username"]

    # Issue #5472：修复托管同样先校验仓库级 bot 凭据。否则 repair 会继续复用
    # 已被吊销/已离仓的旧令牌，重复 403。失效即清理，后续按正常邀请/webhook 修复。
    # 复审 minor（校验/修复令牌不同源）：此处校验的是**库内已存的 rc 凭据**（决定
    # 是否需要清理），修复阶段刻意改用「用户令牌邀请 + 平台配置 bot 建 webhook」——
    # 因为 repair 的目标是把托管恢复成平台标准形态，而不是继续沿用可能已失效的
    # rc 身份；rc 有效时本函数也不主动替换绑定（避免把有效显式绑定改成全局 bot）。
    # 所以两处令牌不同源是设计选择，不是遗漏：校验只负责「清旧」，修复负责「重建」。
    try:
        from src.domains.mgmt.public import repo_credential_value as _rc_read
        from src.domains.mgmt.user.db import get_managed_repo_bot_username as _rc_user_read
        _rc_token = _rc_read(repo_key, "bot") or ""
        if _rc_token:
            _rc_user = _rc_user_read(repo_key) or ""
            _rc_val = _validate_and_maybe_invalidate_rc(
                _provider, _rc_token, owner, repo, _rc_user, repo_key, "repair_host")
            if not _rc_val.get("usable"):
                _rc_state = str(_rc_val.get("state") or "")
                log.warning(f"repair_host: repo-level bot credential not usable "
                            f"repo={repo_key} state={_rc_state} "
                            f"reason={_rc_val.get('reason')} "
                            f"http={_rc_val.get('http_code')} -> repair")
                _mark("partial", "validate_rc_bot",
                      _host_error_text("credential_invalid_auto_fixable"
                                       if _rc_state == "invalid"
                                       else "upstream_unavailable"))
    except Exception as _rc_val_err:  # noqa: BLE001 - 校验失败不阻断修复主流程
        log.warning(f"repair_host: validate repo bot credential skipped: {_rc_val_err}")

    # webhook 路径：方言强制（gitlab_v4 的随机密钥）或没配 bot token 时走 B；
    # bot_token 本身继续用于邀请协作者与回帖身份（与 webhook 路径无关）
    _use_path_b = resolve_use_path_b(_cfg, bot_token)
    # GitHub 建/查 webhook 必须用仓库所有者令牌（GitHub 只允许仓库 admin 管理
    # webhook，机器人通常只有 push），该方言恒按“用户令牌 + 随机密钥”处理。
    _owner_webhook = _owner_webhook_mode(_cfg, _use_path_b)
    import secrets as _secrets
    _webhook_secret = resolve_hosting_webhook_secret(
        generate=lambda: _secrets.token_urlsafe(32))

    # webhook_url 按 provider 替换路由后缀
    webhook_url = get_webhook_url()
    if not webhook_url:
        # Issue #372 §14.2.3: 报错带结构化 guidance
        from src.domains.mgmt.user.db import get_meta_value as _gmv
        _detect_failed = _gmv("webhook_url_detect_failed") or ""
        _tried = ["server-config.json (not found)"]
        if _detect_failed:
            _tried.append("auto-detect (egress blocked or hostname loopback)")
        else:
            _tried.append("auto-detect (not yet attempted — access Web UI via public IP to trigger)")
        _mark("webhook_missing", "configure_webhook_url", _host_error_text("webhook_url_missing"))
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "WEBHOOK_URL_NOT_CONFIGURED",
            "message": "webhook_url not configured",
            "host_status": "webhook_missing",
            "missing": ["webhook_url"],
            "step": "configure_webhook_url",
            "guidance": {
                "tried": _tried,
                "action": "Access this Web UI via public IP (auto-detect will trigger on login), or set webhook_url in Settings",
                "example": "http://<public-ip>/webhook/gitcode"
            }
        })
    # 2026-11-22 修：旧写法「基址里没有该后缀就 replace」在裸基址（无 /webhook/* 段）
    # 上是空操作 → 修出来的 hook 缺平台路径。改为按平台卡重建，缺段自动补。
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider as _rebuild_wh_url
    webhook_url = _rebuild_wh_url(webhook_url, _provider)

    # 1) bot 是否已是维护者（路径 A only；路径 B 跳过）
    bot_ok = True if _use_path_b else False
    if not _use_path_b:
        # B 批（2026-11-13）：bot 权限判定走方言分派，零平台分支
        from src.domains.mgmt.user.repo_manager import bot_is_maintainer, invite_bot_collaborator
        try:
            bot_ok = bot_is_maintainer(_provider, bot_token, owner, repo, bot_username)
        except _RateLimitedError as _rl:
            _retry_after = _upstream_retry_after(_rl)
            _rl_text = _host_rate_limited_text(_rl)
            _mark("bot_missing", "check_bot", _rl_text)
            raise HTTPException(
                status_code=429,
                detail=_host_rate_limited_detail(
                    "check_bot", _rl, message=_rl_text,
                    retry_after=_retry_after, step="check_bot",
                    host_status="bot_missing", missing=["bot"]),
                headers={"Retry-After": str(_retry_after)})
        except Exception:
            bot_ok = False

        # P1-5: bot 权限不足时邀请+重试（B 批：方言分派 invite_bot_collaborator）
        if not bot_ok:
            try:
                invite_bot_collaborator(_provider, api_token, bot_token, owner, repo, bot_username)
            except Exception as _ie:
                # Issue #372 §16.2: 包 try/except，失败时降级到路径 B
                log.warning(f"repair_host {_provider}: bot invite failed: {_ie}")
                bot_ok = False
            else:
                try:
                    bot_ok = bot_is_maintainer(_provider, bot_token, owner, repo, bot_username)
                except _RateLimitedError:
                    bot_ok = False
                except Exception:
                    bot_ok = False
            if not bot_ok:
                # Issue #372 §16.2: 降级到路径 B（原 return error）
                log.warning(f"repair_host: path A bot failed, falling back to path B for {owner}/{repo}")
                _use_path_b = True
                _wh_token = api_token
                _webhook_secret = _secrets.token_urlsafe(32)
                _mark("partial", "path_b_fallback", _HOST_PATH_B_FALLBACK_TEXT)
                # 继续走 webhook 流程，不 return error

    # 2) webhook 是否存在，缺失则补建
    # 路径 A: bot token 查/建；路径 B: 用户 token 查/建 + 随机密钥
    _wh_token = api_token if _owner_webhook else bot_token
    # B 批（2026-11-13）：建 hook 的鉴权参数由 setup_webhook_kwargs 按方言派生；
    # 这里只维护 secret 值（owner 模式=随机/DB 密钥，路径 A=gitee 系 bot token 由 kw 取）
    _wh_password = _webhook_password_for_entry(_webhook_secret)

    _find_fn = _cfg["find_webhook"]
    _setup_fn = _cfg["setup_webhook"]

    hid = None
    _reuse: dict = {}
    _hook_rebuilt = False
    try:
        hid = _find_fn(_wh_token, owner, repo, webhook_url)
    except Exception as _fe:
        # 查不到 ≠ 不存在：吞成 None 会再建一条重复 hook（同 URL 挂两条、重复投递）。
        # 查询失败就如实报错，让人/重试处理，不猜。
        log.warning(f"repair_host: query existing webhook failed: {_fe}")
        _qe_code = _classify_host_error(_fe)
        if _qe_code == "rate_limited":
            # Issue #6160：限流不是「webhook 不存在」——话术与三入口一致，并给出等待
            # 秒数与 `retryable`（与 429 detail / 其它失败分支同字段集，避免契约不对称）
            _qe_result = {"status": "error", "host_status": "webhook_missing",
                          "missing": ["webhook"], "step": "query_webhook",
                          "message": _host_error_text_for(_qe_code, _fe),
                          "retryable": True,
                          "retry_after": _upstream_retry_after(_fe)}
        else:
            # P2-2 复审：缺 hooks 管理权限（403）等确定性失败要给**可操作**文案
            # （与 host_repo 的 _HOST_FAILURE 文案同源），不能一律回「请稍后重试修复」——
            # 用户重试一百次也还是 403。
            _qe_text = (_HOST_ERROR_TEXT.get(_qe_code)
                        if _qe_code in _HOST_PERMISSION_CODES
                        else "查询现有 webhook 失败，未重复创建：请稍后重试修复")
            _qe_result = {"status": "error", "host_status": "webhook_missing",
                          "missing": ["webhook"], "step": "query_webhook",
                          "message": _qe_text}
        # 落库口径（复审 Informational-2）：诊断文案按分类渲染（限流带真实分钟数），
        # 返回体在非限流分支仍用通用「查询失败，未重复创建」提示。
        _mark("webhook_missing", "query_webhook", _host_error_text_for(_qe_code, _fe))
        # Issue #7632：修复失败后一次上游对账（带冷却，吞错）。
        _post_failure_reconcile(repo_key, _provider, owner, repo, _wh_token,
                                webhook_url, str(_fe)[:_ERR_TEXT_MAX])
        # Issue #7632：失败走非 2xx——200 带 `status: error` 的体会被调用方当成修复完成。
        _raise_host_failure(_qe_result, _qe_code)
    if hid:
        # Issue #2126 / Issue #5374 S1：幂等修复——复用判定收敛到 `resolve_webhook_reuse`。
        # owner 模式库内有密钥 → 原样复用（禁止轮换）；无密钥 = 旧 hook 按「令牌即密钥」
        # 建的 → 删旧重建；路径 A 残留 secret（B→A 升级后上游仍是旧密码）→ 重建；
        # 删旧失败 → 结构化失败，不写密钥也不写令牌。
        _reuse = resolve_webhook_reuse(
            _cfg, repo_key, hid, _owner_webhook,
            remove_args=(_wh_token, owner, repo),
            actor_user_id=user.get("id") or 0, webhook_url=webhook_url)
        hid = _reuse["hook_id"]
        _webhook_secret = _reuse["secret"]
        _wh_password = _webhook_password_for_entry(_webhook_secret)
        # CS2-04：resolve 的 rebuild 已删旧 hook，本入口随后建新 hook —— 留痕记 after_rebuild
        _hook_rebuilt = _reuse_rebuilt(_reuse)
        if _reuse["action"] == WEBHOOK_REUSE_ERROR:
            _mark("webhook_mismatch", "webhook_mismatch",
                  _host_error_text("webhook_mismatch"))
            log.warning(f"repair_host: webhook reuse failed ({_reuse['reason']}) "
                        f"repo={repo_key} hook={_reuse['hook_id']}, nothing written")
            # Issue #7632：复用失败出口同样对账一次（吞错，不改变 409 失败结论）。
            _post_failure_reconcile(
                repo_key, _provider, owner, repo, _wh_token, webhook_url,
                str(_reuse.get("reason") or "webhook_mismatch")[:_ERR_TEXT_MAX])
            _raise_host_failure({"status": "error", "host_status": "webhook_mismatch",
                                 "missing": ["webhook"], "step": "webhook_mismatch",
                                 "message": _host_error_text("webhook_mismatch")},
                                "webhook_mismatch")
        if _reuse["action"] != WEBHOOK_REUSE_CREATE and _reuse["action"] != WEBHOOK_REUSE_REBUILD:
            log.info(f"repair_host: reuse existing webhook {hid} "
                     f"(reason={_reuse['reason']}, rebuilt={_hook_rebuilt}) for {owner}/{repo}")
    if not hid:
        try:
            hid = _setup_fn(_wh_token, owner, repo, webhook_url,
                            **_cfg["setup_webhook_kwargs"](_wh_password, bot_token, _owner_webhook))
            _audit_hook_created(repo_key, _provider, hid, user.get("id") or 0,
                                entry="repair_host",
                                after_rebuild=_hook_rebuilt)
        except Exception as _we:
            log.warning(f"repair_host: create webhook failed: {_we}")
            _we_code = _classify_host_failure(
                _we, _cfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
            _we_text = _host_error_text_for(_we_code, _we)
            _mark("webhook_missing", "create_webhook", _we_text)
            # Issue #7632：建 hook 失败后一次上游对账（带冷却，吞错）——确认上游
            # 无 hook 时清 webhook_id、保留 webhook_secret 为可恢复副本。
            _post_failure_reconcile(repo_key, _provider, owner, repo, _wh_token,
                                    webhook_url, str(_we)[:_ERR_TEXT_MAX])
            _we_result = {"status": "error", "host_status": "webhook_missing",
                          "missing": ["webhook"], "step": "create_webhook",
                          "message": _we_text}
            if _we_code == "rate_limited":
                # 复审 CS5-16：与 query_webhook / 创建并托管同字段集，调用方只凭
                # `retryable` 即可判定可重试，不必按 step 特判
                _we_result["retryable"] = True
                _we_result["retry_after"] = _upstream_retry_after(_we)
            _raise_host_failure(_we_result, _we_code)
    if not hid:
        _mark("webhook_missing", "create_webhook", _host_error_text("webhook_failed"))
        _post_failure_reconcile(repo_key, _provider, owner, repo, _wh_token,
                                webhook_url, "setup_webhook returned no hook id")
        _raise_host_failure({"status": "error", "host_status": "webhook_missing",
                             "missing": ["webhook"], "step": "create_webhook",
                             "message": _host_error_text("webhook_failed")},
                            "webhook_failed")

    # 3) 完成 → 回写 webhook_id → 清状态
    try:
        from src.domains.mgmt.user.db import add_managed_repo
        # owner 模式（路径 B / github_web）写空串（不写 stale 用户 token），验签依赖 webhook_secret
        _db_wh_token = ""  # 2026-12-19：平台 hook 凭据列不再写任何访问凭据
        _db_kwargs = {
            "webhook_id": hid,
            "bot_username": (bot_username if not _use_path_b else ""),
            "host_user_id": (user["id"] if _use_path_b else 0),
            "webhook_secret": _webhook_secret,
            # Issue #4241：落盘本次修复实际注册地址，修复后漂移状态即时恢复 ok
            "webhook_url": webhook_url,
            _cfg["db_token_field"]: _db_wh_token,
            _cfg["db_bot_token_field"]: (bot_token if not _use_path_b else ""),
        }
        add_managed_repo(repo_key, owner, repo, **_db_kwargs)
    except Exception as _e:
        log.warning(f"repair_host: write back webhook_id failed: {_e}")
    set_host_status(repo_key, "")
    return {"status": "ok", "host_status": "", "missing": [], "step": "done", "webhook_id": hid,
            "webhook_verified": _reuse.get("verified"),
            "message": "托管已修复（webhook 已就绪）" if _use_path_b else "托管已修复（bot 已加入成员，webhook 已就绪）"}


# 兼容入口：测试与既有调用方仍按原私有名访问（#6277 刷新链已拆出）。
_managed_meta_refreshed_at = _managed_meta_refresh_mod.refreshed_at


def _wait_managed_meta_refresh(timeout: float = 0) -> bool:
    return _managed_meta_refresh_mod.wait(timeout)


def _schedule_managed_repo_metadata_refresh(user: dict, repos: list[dict]) -> None:
    _managed_meta_refresh_mod.schedule(user, repos)


@router.get("/managed", operation_id="repos_managed", summary="List managed repositories", description="Lists repositories hosted by the platform for the current user. Issue #4962: ?q=<substring> filters rows by project name or repo key (name / full_name / <provider>:<owner>/<repo>, case-insensitive, trimmed), every row carries is_favorite/favorite_at, and favorited rows always sort first (most recently favorited first).")
def list_managed_repos(user: dict = Depends(require_org_member), q: str = ""):
    org_id = user.get("org_id", "")
    # 个人组织放宽 org 过滤（方案A）：与 /repos/member 大堂口径一致，
    # 侧边栏下拉框显示 user_repos.is_join=1 的仓库（不论托管在哪个组织）
    _personal_org = False
    if org_id:
        try:
            from src.domains.mgmt.user.org_db import is_org_personal_read
            _personal_org = bool(is_org_personal_read(org_id))
        except Exception:
            _personal_org = False
    repos = user_db.get_managed_repos(user["id"], org_id=org_id, personal_org=_personal_org,
                                      include_secrets=False)
    # Issue #6981（ORG-02）：组织成员可见本组织全部托管仓。本接口是前端仓库选择器的主来源，
    # 只读成员缺了它就连本组织仓库都选不到。并入行 is_admin=False —— 可见不授予写权限。
    from src.domains.mgmt.repo_visibility import org_managed_repos

    _seen_keys = {r["repo_key"] for r in repos}
    for _row in org_managed_repos(user["id"], "" if _personal_org else org_id):
        if _row["repo_key"] in _seen_keys:
            continue
        _seen_keys.add(_row["repo_key"])
        repos.append({**_row, "is_org_repo": bool(_row.get("is_org_repo")),
                      "vcs_status": "", "vcs_missing": False})
    # Issue #6277：进入托管列表页时按仓库最新元数据兜底刷新 name/full_name。
    # 刷新已移出请求路径：这里只登记后台任务并立即返回，列表仍读本地缓存。
    _schedule_managed_repo_metadata_refresh(user, repos)
    # Issue #4241：webhook 三态（ok/stale/absent/unknown）。权威地址取一次，
    # 逐行只做前缀比对（零远程调用，列表接口不做 VCS 查询）。
    _wh_authority = user_db.get_webhook_url()
    _wh_states = {
        r["repo_key"]: user_db.webhook_state_for_row(
            r.get("webhook_id") or 0, r.get("webhook_url") or "", _wh_authority,
            provider=user_db.webhook_authority_provider(r.get("repo_key") or ""))
        for r in repos
    }
    _favorites = user_db.get_user_repo_favorites(user["id"])
    # Issue #6425：凭据完整性批量判定（缺推送凭据 → 半截托管，列表标「缺推送凭据」）
    try:
        _cred_states = user_db.managed_repo_credential_states([r["repo_key"] for r in repos])
    except Exception as _cse:  # noqa: BLE001
        log.warning(f"list_managed_repos credential state failed: {_cse}")
        _cred_states = {}
    # Issue #6677：推送凭据健康投影（读库，零上游调用）。
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_bulk
        _health_states = push_credential_health_bulk([r["repo_key"] for r in repos])
    except Exception as _hse:  # noqa: BLE001
        log.warning(f"list_managed_repos credential health failed: {_hse}")
        _health_states = {}
    # Issue #4962 联调：只透出本人是成员的组织归属（详见 _member_org_ids）。
    _my_orgs = _member_org_ids(user["id"])
    # Issue #6425：托管完整性标志。判定不可用（rc 读失败）时回退原 webhook 口径，
    # 避免把一条真实托管记录误判成缺凭据。
    _cred_flags = {}
    _repo_keys = [r["repo_key"] for r in repos]
    _bot_cred_map = {}
    try:
        _bot_cred_map = user_db.repo_has_bot_credential_bulk(_repo_keys)
    except Exception as _bce:  # noqa: BLE001
        log.warning(f"list_managed_repos bot credential bulk failed: {_bce}")
    for r in repos:
        _st = _cred_states.get(r["repo_key"])
        if _st is not None:
            # 出参映射走 user_db.credential_state_fields（三接口单一实现）
            _flags = user_db.credential_state_fields(_st)
            _flags["host_status"] = _compose_host_status(
                _flags["credential_complete"], r.get("host_status", ""))
            _cred_flags[r["repo_key"]] = _flags
        else:
            # 判定不可用（rc 读失败）时回退到既有 webhook 口径，不用常量 true 冒充齐备。
            _cred_flags[r["repo_key"]] = {
                "is_hosted": bool(r.get("webhook_id")),
                "credential_complete": None,
                "missing": [],
                "credential_missing": False,
                "credential_missing_fields": [],
                "host_status": r.get("host_status", "") or "",
            }
    # Issue #6677：真实使用失败的两态优先于原托管诊断；健康/到期字段一并透出。
    for r in repos:
        _flags = _cred_flags[r["repo_key"]]
        _h = _health_states.get(r["repo_key"]) or {}
        _hv = _h.get("push_credential_health") or ""
        _flags["host_status"] = _apply_push_credential_health(_flags["host_status"], _hv)
        _flags["push_credential_health"] = _hv
        _flags["expires_at"] = _h.get("expires_at") or ""
        _flags["checked_at"] = _h.get("checked_at") or ""
    def _repo_scope(r):
        if str(r.get("org_id", "") or "") in _my_orgs:
            return "org"
        # 无组织归属：有管理关系的是个人仓；只有成员关系的才归外部协作仓。
        return "personal" if bool(r.get("is_admin")) else "external"

    _rows = [{
        "repo_key": r["repo_key"],
        "full_name": r["full_name"],
        "web_url": _repo_web_url(r["repo_key"]),
        # Issue #4962：补齐 name 使 /managed 的 q 过滤与 /member 同构（name 为 full_name 子串）
        "name": r.get("repo_name", "") or r["full_name"].rpartition("/")[2],
        "role": "Admin" if r["is_admin"] else "Member",
        # Issue #6425 / #7037（复审第6轮 CS2-04 更正）：
        # is_hosted = 三项凭据齐备（不是「托管行存在」）；存在性看 in_managed。
        # 全量缺项（含 webhook 未建）看 missing；兼容字段 credential_missing /
        # credential_missing_fields 只覆盖「webhook 已建但凭据不全」那一段。
        "is_hosted": _cred_flags[r["repo_key"]]["is_hosted"],
        # Issue #7037：托管存在性判定与凭据齐备拆开（本接口每行都来自托管表）
        "in_managed": True,
        "credential_complete": _cred_flags[r["repo_key"]].get("credential_complete"),
        "missing": list(_cred_flags[r["repo_key"]].get("missing") or []),
        "credential_missing": _cred_flags[r["repo_key"]]["credential_missing"],
        "credential_missing_fields": _cred_flags[r["repo_key"]]["credential_missing_fields"],
        # webhook_ok 保留 bool 兼容语义：仅「地址一致(ok)」与「无判据(unknown)」为 true，
        # 地址漂移(stale) 与未建立(absent) 为 false；新增 stale/state 供前端三态渲染。
        "webhook_ok": _wh_states[r["repo_key"]] in ("ok", "unknown"),
        "webhook_stale": _wh_states[r["repo_key"]] == "stale",
        "webhook_state": _wh_states[r["repo_key"]],
        "branch": "main",
        "status": "Active" if r["is_admin"] else "Joined",
        # P9：卡派生两路径判定（gitee 无列平台查 rc 单表；gitcode/github 查列），
        # 与 /repos/bot-token 单仓接口同一口径——修复 gitee 仓凭据有值恒 false。
        "has_bot_token": bool(_bot_cred_map.get(r["repo_key"], False)),
        "host_status": _cred_flags[r["repo_key"]]["host_status"],
        # Issue #6677：推送凭据健康与到期登记/最近校验时间（只读投影）。
        "push_credential_health": _cred_flags[r["repo_key"]].get("push_credential_health", ""),
        "expires_at": _cred_flags[r["repo_key"]].get("expires_at", ""),
        "checked_at": _cred_flags[r["repo_key"]].get("checked_at", ""),
        # Issue #2264：个人空间下拉也要能标出仓库所属组织
        # Issue #4962：非成员组织不透出（否则前端当组织上下文 → 403）
        "org_id": (r.get("org_id", "") or "") if str(r.get("org_id", "") or "") in _my_orgs else "",
        "org_name": (r.get("org_name", "") or "") if str(r.get("org_id", "") or "") in _my_orgs else "",
        # 组织自动仓库标识：前端仓库下拉需要把它单独置顶显示为「组织仓库」
        "is_org_repo": bool(r.get("is_org_repo")) and str(r.get("org_id", "") or "") in _my_orgs,
        "repo_scope": _repo_scope(r),
        # Issue #3759：孤儿仓库卡（上游 VCS 已不存在）在列表侧可见并标红；
        # 恢复入口见 POST /api/repos/{owner}/{repo}/vcs-health/reset。
        "vcs_status": r.get("vcs_status", "") or "",
        "vcs_missing": bool(r.get("vcs_missing")),
        "vcs_missing_since": r.get("vcs_missing_since", "") or "",
        "vcs_last_error_code": r.get("vcs_last_error_code", "") or "",
        "vcs_next_probe_at": r.get("vcs_next_probe_at", "") or "",
        # Issue #4962：关注状态（与「我的项目」同一 repo_key，两处一致）
        "is_favorite": r["repo_key"] in _favorites,
        "favorite_at": _favorites.get(r["repo_key"], ""),
    } for r in repos]
    # 诊断：列表异常变小（现场「明明有仓库却只显示 1 个」）时把上下文打出来，
    # 便于按 request_id 定位是组织上下文、q 过滤还是平台过滤导致的（Issue #4962）。
    # 级别为 DEBUG（架构守护 O1）：单仓账号占多数，INFO 会在每次列表请求上刷日志。
    if len(_rows) < 2:
        try:
            import logging as _lg
            _lg.getLogger("repos_managed").debug(
                "small list: user=%s org=%s personal=%s q=%r n=%s",
                user.get("id"), org_id, _personal_org, q, len(_rows))
        except Exception:
            pass
    return {"repos": _apply_favorite_order(_filter_by_query(_rows, q))}


def _favorite_repo_key_or_400(repo_key: str, user_id, existing: dict | None = None) -> str:
    """形状校验 + 存在性校验（A9/O2：不允许只凭形状写入任意仓库键、制造无界关注行）。

    存在性判据 = 该用户的 user_repos 缓存行。`/repos/member` 直接读它，`/repos/managed`
    也 JOIN 它，所以「缓存里有」== 「用户在下拉/卡片里点得到」；不可见一律 404 fail-closed。

    ``existing``（取消关注传入）放宽一条：仓库已从 user_repos 消失（上游删除/凭据失效被
    剔除）后，用户自己那条关注行仍允许删除——否则关注记录既不可见也无法通过 API 取消，
    只能等账号注销；判据是「调用者自己的关注行」，不泄露他人/不存在仓库的存在性。
    """
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key((repo_key or "").strip())
    if not rk or ":" not in rk or "/" not in rk.split(":", 1)[1]:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "INVALID_REPO_KEY",
            "message": "repo_key 必须形如 <provider>:<owner>/<repo>"})
    if user_db.has_user_repo_row(user_id, rk):
        return rk
    if existing is not None and rk in existing:
        return rk
    raise HTTPException(status_code=404, detail={
        "code": 404, "error_code": "REPO_NOT_VISIBLE",
        "message": "该仓库不在当前用户的仓库列表里，无法关注/取消关注"})


@router.put("/favorite", operation_id="repos_favorite_add",
            summary="Favorite a project",
            description="Issue #4962: idempotently marks the repository as a favorite for the current user. Repeated favorite keeps the original favorite_at, so ordering is stable. Account-level preference write: session tokens (tk_) are rejected, only user-scoped credentials (JWT / API Key) may call it; repo_key must be a repository the caller can see (404 REPO_NOT_VISIBLE otherwise).")
@audited
def add_repo_favorite(repo_key: str = Query(..., description="<provider>:<owner>/<repo> key from the project list"),
                      user: dict = Depends(require_no_session_token)):
    rk = _favorite_repo_key_or_400(repo_key, user["id"])
    before = user_db.get_user_repo_favorites(user["id"])
    result = user_db.set_user_repo_favorite(user["id"], rk, True)
    # C3（架构守护）：非查询写操作必须留痕操作者与 before/after；detail 不含凭据。
    try:
        log_audit("repos_favorite_add", user_id=user["id"], operator_id=user["id"],
                  detail=(f"repo={rk} before_is_favorite={str(rk in before).lower()} "
                          f"after_is_favorite=true after_favorite_at={result.get('favorite_at') or '-'}"))
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变写结果，但必须留痕
        log.warning(f"repos favorite add: audit write failed ({rk}): {exc}")
    return result


@router.delete("/favorite", operation_id="repos_favorite_remove",
               summary="Unfavorite a project",
               description="Issue #4962: idempotently removes the favorite mark for the current user. Removing a non-favorited repository is a no-op success. Account-level preference write: session tokens (tk_) are rejected, only user-scoped credentials (JWT / API Key) may call it; repo_key must be a repository the caller can see, or one the caller already favorited (a favorite whose upstream repository disappeared stays removable; 404 REPO_NOT_VISIBLE otherwise).")
@audited
def remove_repo_favorite(repo_key: str = Query(..., description="<provider>:<owner>/<repo> key from the project list"),
                         user: dict = Depends(require_no_session_token)):
    before = user_db.get_user_repo_favorites(user["id"])
    rk = _favorite_repo_key_or_400(repo_key, user["id"], existing=before)
    result = user_db.set_user_repo_favorite(user["id"], rk, False)
    try:
        log_audit("repos_favorite_remove", user_id=user["id"], operator_id=user["id"],
                  detail=(f"repo={rk} before_is_favorite={str(rk in before).lower()} "
                          f"after_is_favorite=false"))
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变写结果，但必须留痕
        log.warning(f"repos favorite remove: audit write failed ({rk}): {exc}")
    return result


@router.post("/{owner}/{repo}/vcs-health/reset", operation_id="repos_vcs_health_reset",
             summary="Reset repo VCS breaker", description="Issue #3759: clears the repo-level VCS missing breaker (`vcs_status`/`vcs_fail_count`/probe ledger). Use after rebinding the provider or confirming the upstream repository exists again; the next issue read re-probes upstream. Idempotent.")
@audited
def reset_repo_vcs_health(owner: str, repo: str,
                          pr_number: int = Query(0, ge=0, description="Optional PR number; 0 resets all PR read ledger rows for the repo"),
                          user: dict = Depends(require_no_session_token)):
    """运维入口：一键清除仓库级 VCS 熔断（禁用/重绑 provider 后调用）。

    孤儿仓库卡（上游 404 `Project not found`）被熔断后，逐 issue 读会短路为
    `missing`（≤1 次/小时探测），本接口清除台账，使下一次读重新探测上游——
    上游已恢复则自动回到 `ok`，确实不存在则重新熔断。
    """
    from src.api.deps import check_repo_write_access
    from src.domains.mgmt.public import get_repo_vcs_health, set_repo_vcs_health
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    from src.kernel.repo_key import to_repo_key

    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    check_repo_write_access(user, repo_key, "repo.settings.write")
    # QA 复审 Nit：写台账由**归属域**（mgmt）自己完成，不再让 mgmt 路由调 runtime 熔断
    # 模块回写 mgmt 表（跨域成环）；runtime 侧只需清进程缓存，写语义单向。
    before = get_repo_vcs_health(repo_key) or {}
    cleared = {
        "vcs_status": "ok",
        "vcs_missing_since": "",
        "vcs_last_error_code": "",
        "vcs_last_error_at": "",
        "vcs_probe_result": "",
        "vcs_probe_at": "",
        "vcs_next_probe_at": "",
        "vcs_fail_count": 0,
    }
    set_repo_vcs_health(repo_key, cleared)
    try:
        from src.domains.runtime.vcs.issue_poll_breaker import drop_cache
        drop_cache(repo_key)
    except Exception as exc:  # noqa: BLE001 - 缓存清理失败只是延迟 30s 生效，不影响写结果
        log.debug(f"vcs-health reset: runtime cache not dropped ({repo_key}): {exc}")
    pr_ledger_reset = {"removed": 0}
    ledger_keys = [repo_key]
    try:
        from src.kernel.repo_key import repo_key_candidates
        ledger_keys += [k for k in repo_key_candidates(f"{owner}/{repo}")
                        if k not in ledger_keys]
    except Exception as exc:
        log.debug(f"vcs-health reset: ledger key candidates unavailable ({repo_key}): {exc}")
    try:
        from src.domains.runtime.vcs.pr_read_ledger import reset_pr_read_ledger
        removed = 0
        for _ledger_key in ledger_keys:
            removed += int(reset_pr_read_ledger(
                _ledger_key, pr_number=pr_number or None,
                reason=f"repos_vcs_health_reset:{user['id']}").get("removed") or 0)
        pr_ledger_reset = {"removed": removed, "keys": ledger_keys}
    except Exception as exc:
        log.warning(f"vcs-health reset: PR read ledger not cleared ({repo_key}): {exc}")
        pr_ledger_reset = {"removed": 0, "keys": ledger_keys,
                           "error": str(exc)[:200]}
    after = {**cleared, **dict(get_repo_vcs_health(repo_key) or {})}
    # C3（PR #2157 架构守护）：运维写操作必须可追溯操作者与 before/after；
    # detail 只放状态字段，不含任何 token/凭据。
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repos_vcs_health_reset", user_id=user["id"], operator_id=user["id"],
                  detail=(f"repo={repo_key} before_status={before.get('vcs_status') or '-'} "
                          f"before_fail={int(before.get('vcs_fail_count') or 0)} "
                          f"after_status={after.get('vcs_status') or '-'} "
                          f"after_fail={int(after.get('vcs_fail_count') or 0)}"))
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变运维操作结果，但必须留痕
        log.warning(f"vcs-health reset: audit write failed ({repo_key}): {exc}")
    return {
        "repo_key": repo_key,
        "before": {"vcs_status": before.get("vcs_status") or "",
                   "vcs_missing_since": before.get("vcs_missing_since") or "",
                   "vcs_last_error_code": before.get("vcs_last_error_code") or ""},
        "after": {"vcs_status": after.get("vcs_status") or "",
                  "vcs_fail_count": int(after.get("vcs_fail_count") or 0)},
        "pr_ledger_reset": pr_ledger_reset,
        "message": "VCS 熔断台账已清除；下一次 issue 读取会重新探测上游仓库。",
    }


class RepoConnectionBody(BaseModel):
    """Issue #3580/R11：实例 PAT 连接（只落 user_credentials kind=pat）。"""
    token: str = ""
    login: str = ""


class BotTokenBody(BaseModel):
    full_name: str
    # Issue #6174 复审 Required 3：``None`` = 字段未提供（只切开关时不得触发 R15.5
    # 清除分支），显式 ``""`` 才表示「清除仓库 bot 令牌」——以此把开关写入与 bot
    # 令牌生命周期解耦。
    bot_token: "str | None" = None
    # Issue #6174：仓库级「本仓任务需要推送 workflow 文件」开关（按需启用，默认不改动）。
    # None = 不动；True = 打开（换券/推送预检对未知能力 fail-closed）；
    # False = 关闭（删除该 rc 行，等价默认）。与 workflows_write 同门径，零 DDL。
    requires_workflow_write: "bool | None" = None


def _provider_card_or_404(provider: str):
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(provider)
    if card is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": f"未注册的平台: {provider}"})
    return card


@router.get("/{provider}/connection", operation_id="repos_connection_get",
            summary="Get platform PAT connection",
            description="Issue #3580: returns whether the current user has a PAT for this platform instance. Never returns the token value.")
def get_repo_connection(provider: str, user: dict = Depends(get_current_user_or_api_key)):
    _provider_card_or_404(provider)
    cfg = user_db.get_credential(user["id"], provider, kind="pat") or {}
    return {
        "provider": provider,
        "configured": bool(str(cfg.get("token") or "")),
        "login": str(cfg.get("login") or ""),
        "source": "pat" if str(cfg.get("token") or "") else "",
    }


@router.put("/{provider}/connection", operation_id="repos_connection_put",
            summary="Set platform PAT connection",
            description="Issue #3580: validates the token against that platform instance and stores it as user_credentials(kind=pat). PAT is a repo-execution credential: no login identity / external_identities row is created.")
@audited
def set_repo_connection(provider: str, body: RepoConnectionBody,
                        user: dict = Depends(require_no_session_token)):
    _provider_card_or_404(provider)
    token = str(body.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "token required"})
    try:
        from src.domains.mgmt.vcs import create_provider
        info = create_provider(provider).verify_token(token)
    except Exception as e:
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": f"{provider} token 验证失败: {e}"})
    if not isinstance(info, dict) or not info.get("id"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_INVALID",
            "message": f"{provider} token 校验失败（无用户信息）"})
    login = str(info.get("username") or info.get("login") or body.login or "")
    cfg = {"token": token, "login": login}
    if not user_db.set_credential(user["id"], provider, cfg, kind="pat"):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "凭据保存失败"})
    # PAT 是仓库执行凭据，不产生登录身份（R11）：这里刻意不写 external_identities。
    try:
        user_db.invalidate_user_repos(user["id"])
    except Exception:
        pass
    log.info(f"repos connection: {provider} PAT bound for user={user['id']} login={login}")
    log_audit("repos_connection_bind", user_id=user["id"], operator_id=user["id"],
              detail={"provider": provider, "login": login, "source": "pat"})
    return {"provider": provider, "configured": True, "login": login, "source": "pat"}


@router.delete("/{provider}/connection", operation_id="repos_connection_delete",
               summary="Clear platform PAT connection",
               description="Issue #3580: clears user_credentials(kind=pat) for the platform instance; login identities are untouched.")
@audited
def delete_repo_connection(provider: str, user: dict = Depends(require_no_session_token)):
    _provider_card_or_404(provider)
    user_db.set_credential(user["id"], provider, {}, kind="pat")
    try:
        user_db.invalidate_user_repos(user["id"])
    except Exception:
        pass
    log_audit("repos_connection_clear", user_id=user["id"], operator_id=user["id"],
              detail={"provider": provider, "source": "pat"})
    return {"provider": provider, "configured": False}


@router.get("/bot-token/{owner}/{repo_name}", operation_id="repos_bot_token_get", summary="Get repository bot token", description="Returns whether the repository has a bound DevOps bot token.")
def get_repo_bot_token(owner: str, repo_name: str, user: dict = Depends(require_no_session_token)):
    """获取仓库绑定的 DevOps Bot Token 是否存在（P9：卡派生两路径，与 /repos/managed 同一判定口径）。

    Issue #3589：增量返回 ``bot_token_status``（ok / invalid / unknown），
    ``has_bot_token`` 保持原语义不变。
    """
    from src.api.deps import check_repo_access as _check_repo_read
    repo_key = resolve_managed_repo_key(owner, repo_name)
    from src.domains.mgmt.repo_hosting import is_repo_hosted
    if not is_repo_hosted(repo_key):
        from src.domains.mgmt import repo_bot_status as _rbs
        return {"has_bot_token": False, "bot_token_status": _rbs.public_status(repo_key, False)}
    if str(user.get("auth_type") or "") == "api_key":
        from src.api.authz_pep_guard import guard_repo
        from src.kernel.repo_key import split_owner_repo
        _o, _r = split_owner_repo(repo_key)
        guard_repo(user, "repo.settings.read", _o, _r)
    else:
        _check_repo_read(user, repo_key)
    _has = bool(repo_has_bot_credential(repo_key))
    from src.domains.mgmt import repo_bot_status as _rbs
    return {
        "has_bot_token": _has,
        "bot_token_status": _rbs.public_status(repo_key, _has),
    }


def _require_repo_bot_token_owner(user: dict, repo_key: str, verb: str = "配置") -> None:
    """Issue #3427：仓库级 bot token 写接口的统一鉴权口径（防水平越权）。

    与存量 set_repo_bot_token / 新 PUT /{owner}/{repo}/bot-token 共用：
    1. check_repo_access（托管人/成员权限）；
    2. 非 admin 只能是该仓库 host_user 本人（路径 B 防越权）；
       Issue #7632：同组织 owner/admin 放行（组织仓托管人失联后其他管理员可接管
       修复），跨组织与普通成员仍拦。

    Issue #7037 D3：403 文案分层——有托管人时点名「本仓托管人为 X，需 X 本人或平台
    管理员处理」并回 ``host_user_login``；无托管人时说明「尚未指定托管人」。``error_code``
    保持 ``NOT_REPO_OWNER``（下游依赖），只补面向结果的话术与申请入口 ``host-request``。
    """
    from src.api.deps import check_repo_write_access
    from src.domains.mgmt.user.db import get_host_user_id, get_host_vcs_username
    check_repo_write_access(user, repo_key, "repo.settings.write")
    # Issue #7632 A9：只有真平台管理员（admin 令牌 / is_platform_admin）能越过归属。
    # ``is_worker_or_api_key`` 不再是管理员身份——tk_ 会话令牌与 api_key 是**服务凭据**，
    # 任何持有者都能自称，拿它免检等于「任意 API Key 可给他人托管的仓换长期凭据」。
    # 与 ``_host_owner_conflict`` 的同口径修正保持一致：通道身份不等于权限身份。
    _is_admin = (str(user.get("role") or "") == "admin"
                 or bool(user.get("is_platform_admin")))
    if not _is_admin:
        # D105 后 host_user_id 是 UUID TEXT 域，按 ''/'0' 判未配置（勿用 > 0）。
        _host_uid = str(get_host_user_id(repo_key) or "")
        if _host_uid not in ("", "0") and _host_uid != str(user.get("id") or "") \
                and not _repo_takeover_override(user, repo_key,
                                                allow_vcs_tier=False):
            try:
                _host_login = get_host_vcs_username(repo_key) or ""
            except Exception:  # noqa: BLE001 - 登录名只用于文案
                _host_login = ""
            _who = _host_login or "另一账号"
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "NOT_REPO_OWNER",
                "message": f"本仓托管人为 {_who}，需其本人或平台管理员处理（{verb} Bot Token）",
                "host_user_id": _host_uid,
                "host_user_login": _host_login,
                "host_request": ("POST /repos/{owner}/{repo}/host-request"
                                 " 可通知托管人处理"),
            })
        # Issue #7632 越权收口：无托管人的仓原来直接放行 —— 该仓任意成员（含只读
        # 协作者）都能写一个长期 bot token 进来。写长期凭据属「认领」，同样要求
        # 该仓上游仓库管理员/组织所有者（admin/owner）。
        if _host_uid in ("", "0") and not _claim_allowed(user, repo_key):
            _raise_claim_forbidden(user, repo_key)


@router.put("/bot-token", operation_id="repos_bot_token_set", summary="Set repository bot token", description="Sets the repository DevOps bot token and automatically adds the repo bot as a maintainer.")
@audited
def set_repo_bot_token(body: BotTokenBody, user: dict = Depends(require_no_session_token)):
    """设置仓库绑定的 DevOps Bot Token。

    R15 七步流程：
    1. 检查仓库存在（不存在 → 404）
    2. 验证 token 有效性（无效 → 400 TOKEN_INVALID）
    3. 获取 bot username
    4. 邀 bot 为协作者（用用户 token / host 用户 token，失败记日志继续）
    5. 重建 webhook（删旧 + 建新，部分失败保护）
    6. 写 DB（bot_token + 清 host_user_id + 清 webhook_secret + 写 webhook_id + 清 bot_token_status）
    7. 返回 200 + bot_username

    R15.5: 传空串 bot_token 时清除仓库级 bot token（不重建 webhook，清除 bot_token_status）。
    """
    from src.kernel.repo_key import to_repo_key, parse_repo_key, split_owner_repo
    from src.kernel.session_manager import db, db_lock

    parts = body.full_name.split("/", 1)
    if len(parts) != 2:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    owner, repo_name = parts
    owner = _strip_provider_prefix(owner)
    # B 批实弹修复（2026-11-13）：裸 to_repo_key 默认 gitcode 前缀 → github/gitee 仓查错行。
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(owner, repo_name)
    # R21.8.2: 只有托管人或 admin 可配置仓库级 bot token（防水平越权）
    _require_repo_bot_token_owner(user, repo_key, "配置")

    # 确定 provider（B 批：bot token 列名走平台卡派生，零平台分支）
    _provider_str, _, _ = parse_repo_key(repo_key)
    from src.domains.runtime.public import get_platform_card as _get_pc
    _pc = _get_pc(_provider_str)
    _bot_col = getattr(_pc, "token_storage_field", "") if _pc is not None else ""
    _bot_col = _bot_col or f"bot_{_provider_str}_token"
    if not __import__("re").match(r"^[A-Za-z0-9_]+$", _bot_col):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "bot token 列名非法（平台卡配置）"})

    # Issue #6174：仓库级 workflow 需求开关（按需启用）。与 bot 令牌生命周期解耦——
    # 放在清除/绑定分支之前，两条路径都能改；未带（None）不动，默认关闭。
    _wf_req = getattr(body, "requires_workflow_write", None)
    _wf_req_ok = None
    if _wf_req is not None:
        try:
            from src.domains.mgmt.user.repo_manager import (
                set_repo_requires_workflow_write as _set_wf_req,
            )
            _wf_req_ok = _set_wf_req(repo_key, bool(_wf_req))
            if _wf_req_ok:
                # 开关改变「换券/推送是否确定性阻断」，属策略变更 → 独立审计行。
                from src.domains.mgmt.auth.audit import log_audit as _log_audit2
                _log_audit2("repo_workflow_write_requirement_set",
                            user_id=str((user or {}).get("id") or ""),
                            operator_id=str((user or {}).get("id") or ""),
                            detail={"repo_key": repo_key,
                                    "cred_type": "requires_workflow_write",
                                    "required": bool(_wf_req),
                                    "source": "repos_bot_token"})
        except Exception as _wfqe:
            _wf_req_ok = False
            log.warning(f"set_repo_bot_token: persist requires_workflow_write failed: {_wfqe}")

    # Issue #6174 复审：开关写入失败必须在两条路径同口径显式失败——绑定路径此前只
    # log.warning 后继续，响应 200 且不回显开关状态，维护者以为「双保险」已落库而实际没有。
    if _wf_req is not None and not _wf_req_ok:
        raise HTTPException(status_code=500, detail={
            "code": 500,
            "error_code": "WORKFLOW_REQUIREMENT_PERSIST_FAILED",
            "message": "workflow 需求开关写入失败；仓库 Bot Token 未被改动，请重试",
        })

    # Issue #6174 复审 Required 3：只提交开关（bot_token 字段未提供）时提前返回，
    # 不得落入 R15.5 清除分支——否则维护者仅切换开关就会销毁仓库 bot 凭据。
    # 显式传空串 "" 仍按 R15.5 清除（既有语义保持不变）。
    if _wf_req is not None and body.bot_token is None:
        return {
            "message": "workflow 需求开关已更新，仓库 Bot Token 未改动",
            "repo_key": repo_key,
            "requires_workflow_write": bool(_wf_req),
        }

    # R15.5: 传空串时清除仓库级 bot token
    if not body.bot_token:
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"UPDATE managed_repos SET {_bot_col}='', bot_token_status='' WHERE repo_key=?",
                    (repo_key,),
                )
                if c.rowcount == 0:
                    raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未找到"})
                db.commit()
        except HTTPException:
            raise
        except Exception as e:
            log.warning(f"set_repo_bot_token: clear bot_token failed: {e}")
            raise HTTPException(status_code=500, detail={"code": 500, "message": "清除 Bot Token 失败"})
        # R15.5.5: best-effort 移除旧 bot 协作者身份
        _remove_old_bot_collaborator(repo_key, owner, repo_name, _provider_str, user)
        # Issue #4301: the bot is gone, so its capability row goes too - otherwise the diagnosis
        # keeps judging by a capability whose bot no longer exists.
        try:
            from src.domains.insight.public import delete_repo_credential_value as _rc_del
            _rc_del(repo_key, "workflows_write")
        except Exception as _cfe:
            log.warning(f"set_repo_bot_token: clear workflows_write failed: {_cfe}")
        return {"message": "Bot Token 已清除", "bot_username": ""}

    # === R15 七步流程 ===

    # 步骤 1: 检查仓库存在
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            if not c.fetchone():
                raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未找到"})
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"set_repo_bot_token: check existence failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "仓库查询失败"})

    # 步骤 2: 验证 token 有效性（通过 VCSProvider 接口）
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    _vcs_provider = create_provider_from_repo_key(repo_key)
    _bot_headers: dict = {}
    try:
        # Issue #4301 / #3386: reuse the baseline per-call header capture instead of
        # a second /user round-trip (verify_token_with_headers is the single API).
        verify = getattr(_vcs_provider, "verify_token_with_headers", None)
        if callable(verify):
            user_data, _bot_headers = verify(body.bot_token)
        else:
            user_data = _vcs_provider.verify_token(body.bot_token)
    except Exception:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_INVALID",
            "message": "Bot Token 无效，请检查后重试"
        })

    # Issue #4301, second batch (owner decision 2026-11-25): the repo-level bot is the FIRST
    # credential in the push chain, so binding must precheck workflow write capability -
    # otherwise the refusal happens upstream with nothing shown here. Known capability lands
    # in the rc table (cred_type='workflows_write', data row, no DDL); unknown persists nothing.
    _wf_cap = None
    _wf_warnings: list[str] = []
    from src.domains.mgmt.user.repo_manager import (
        parse_x_oauth_scopes as _parse_scopes,
        workflows_probe_supported as _wf_probe_ok,
    )
    _bot_scopes = _parse_scopes(_bot_headers) if _bot_headers else None
    if _wf_probe_ok(_provider_str):
        _wf_cap = None if _bot_scopes is None else ("workflow" in _bot_scopes)
        if _wf_cap is False:
            _wf_warnings.append(
                "该 Bot Token 缺少 workflow 权限：涉及 .github/workflows 的推送会被 GitHub "
                "拒绝。请用含 workflow 权限的令牌重新绑定（经典 PAT 勾选 workflow；"
                "细粒度 PAT 把 Workflows 设为 Read and write）。")
        elif _wf_cap is None:
            _wf_warnings.append(
                "未能从令牌确认 workflow 权限（通常为细粒度 PAT）：请确认 Workflows 权限为 "
                "Read and write，否则涉及 .github/workflows 的推送会被拒绝。")

    # 步骤 3: 获取 bot username
    repo_bot_username = (user_data.get("login") or "") if isinstance(user_data, dict) else ""
    if not repo_bot_username:
        # Issue #6100：basic_password 平台（gitee）克隆用户名必须由令牌派生，
        # 解析不出 login 就无法安全克隆 → 保存期直接拒绝（附 repo_key），
        # 而不是入库后在克隆时被上游 403 且归因成网络/工作区问题。
        from src.domains.mgmt.user.repo_manager import (
            credential_username_mismatch_detail as _cu_mismatch,
            repo_bot_clone_username_required as _cu_required,
        )
        if _cu_required(repo_key, _provider_str, repo_bot_username):
            _detail = _cu_mismatch(
                repo_key, _provider_str,
                "令牌验证成功但无法解析所属账号 login，克隆用户名无法派生")
            raise HTTPException(status_code=_detail["code"], detail=_detail)
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_INVALID",
            "message": "Token 验证成功但未返回用户名，请检查 Token 有效性"
        })

    # 步骤 4: 邀 bot 为协作者
    # 路径 B 仓库用 host 用户 token 邀请；路径 A 仓库如果新 bot 与旧 bot_username 不同也需邀请
    _old_bot_username = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT bot_username FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            _row = c.fetchone()
            if _row and _row[0]:
                _old_bot_username = _row[0]
    except Exception:
        pass

    # 判断是否需要邀请（新 bot 与旧 bot 不同，或无旧 bot）
    _need_invite = (repo_bot_username != _old_bot_username)
    if _need_invite:
        # 获取邀请用 token：路径 B 用 host 用户 token，路径 A 用当前用户 token
        _invite_token = ""
        from src.domains.mgmt.user.db import get_host_user_id
        _host_uid = get_host_user_id(repo_key)
        # D105 后 id 域为 uuid 字符串：get_host_user_id 返回 str|0（哨兵），
        # 用统一口径判定（docstring 约定），不能拿 uuid 与 0 比大小
        if str(_host_uid or "") not in ("", "0"):
            # 路径 B: 用 host 用户 token 邀请
            try:
                from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
                _host_acc = get_grape_account_by_id(_host_uid)
                if _host_acc and _host_acc.get("username"):
                    _invite_token = get_user_token_for(
                        _host_acc["username"], user_id=str(_host_uid or ""), provider=_provider_str) or ""
            except Exception:
                pass
            if not _invite_token:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "HOST_TOKEN_EXPIRED",
                    "message": "托管用户 Token 已过期，请重新绑定后再配置 Bot Token"
                })
        else:
            # 路径 A: 用当前用户 token 邀请
            _invite_token = get_user_token_for(
                user["username"], user_id=str(user.get("id") or ""), provider=_provider_str) or ""

        if _invite_token:
            try:
                from src.domains.mgmt.user.repo_manager import invite_permission_for as _inv_perm_for
                _permission = _inv_perm_for(_provider_str)
                _vcs_provider.add_collaborator(_invite_token, owner, repo_name, repo_bot_username, _permission)
            except Exception as _ae:
                # R15.2.3: 邀请失败记日志继续（邀请幂等，bot 可能已是协作者）
                log.warning(f"set_repo_bot_token: add_collaborator failed (continuing): {_ae}")

    # R15.6: best-effort 移除旧 bot 协作者身份（如果有旧 bot 且与新 bot 不同）
    if _old_bot_username and _old_bot_username != repo_bot_username:
        _remove_old_bot_collaborator(repo_key, owner, repo_name, _provider_str, user, _old_bot_username)

    # 步骤 5-6: 重建 webhook + 写 DB（委托 update_managed_repo_bot_token）
    _token_result = update_managed_repo_bot_token(repo_key, body.bot_token)
    if not _token_result.get("ok"):
        raise HTTPException(status_code=500, detail={
            "code": 500, "error_code": "WEBHOOK_REBUILD_FAILED",
            "message": "Webhook 重建失败，请检查 Bot Token 权限后重试，或使用 repair_host 恢复"
        })

    # 更新 bot_username
    if repo_bot_username:
        update_managed_repo_bot_username(repo_key, repo_bot_username)

    # Issue #4301: persist the capability in the rc table (known state only;
    # unknown persists nothing = no blocking, re-probed on the next bind); write failures log only.
    if _wf_cap is not None:
        try:
            from datetime import datetime, timezone
            from src.domains.insight.public import upsert_repo_credential_value as _rc_upsert
            _rc_upsert(repo_key, "workflows_write", "true" if _wf_cap else "false",
                       datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
            # Issue #4301 review F1/C3: the capability decides whether a later template push
            # keeps or deletes .github/workflows, so the change needs an audit row of its own
            # (the bind audit sits on the other endpoint). Token value never logged.
            from src.domains.mgmt.auth.audit import log_audit as _log_audit
            _log_audit("repo_workflows_capability_set",
                       user_id=str((user or {}).get("id") or ""),
                       operator_id=str((user or {}).get("id") or ""),
                       detail={"repo_key": repo_key, "cred_type": "workflows_write",
                               "capability": bool(_wf_cap), "source": "repos_bot_token"})
        except Exception as _wfe:
            log.warning(f"set_repo_bot_token: persist workflows_write failed: {_wfe}")

    # R17.1.3: PAT 无续期提示
    _resp = {
        "message": "Bot Token 已更新",
        "bot_username": repo_bot_username,
        "scope_warnings": _wf_warnings,
        "pat_no_refresh_hint": "此 Token 为 PAT 类型，不会自动续期，过期后需手动重新配置",
    }
    # Issue #6174 复审：绑定路径同请求带开关时回显落库结果，避免「以为开了实际没开」。
    # 未带该字段（None）不改变既有响应形态（零回归）。
    if _wf_req is not None:
        _resp["requires_workflow_write"] = bool(_wf_req)
    return _resp


class BotTokenBindBody(BaseModel):
    """Issue #3427：显式绑定接口请求体（PUT /{owner}/{repo}/bot-token）。"""
    bot_token: str


@router.put("/{owner}/{repo_name}/bot-token",
            operation_id="repos_bot_token_bind",
            summary="Bind repository bot token (explicit)",
            description="Explicitly binds a repository-level bot token: validates it "
                        "against the upstream platform (GET /user) first, then stores it "
                        "encrypted in grape_t_repo_credentials (cred_type=bot).")
@audited
def bind_repo_bot_token(owner: str, repo_name: str, body: BotTokenBindBody,
                        provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                        repo_key: str = Query("", description="目标仓库键 <provider>:<owner>/<repo>（同名仓跨平台精确匹配，可空）"),
                        user: dict = Depends(require_no_session_token)):
    """Issue #3427：仓库级 bot token 显式绑定（写入即校验）。

    与存量 PUT /api/repos/bot-token（R15 全流程：邀请协作者+重建 webhook）互补，
    本端点聚焦凭据读写侧可诊断性：
    1. 仓库存在（不在册 → 404，复用 managed_repo_exists）
    2. 权限校验（复用 _require_repo_bot_token_owner；非托管人/admin → 403）
    3. 上游校验：verify_token（GET /user）；401 → 401 TOKEN_REJECTED_UPSTREAM
    4. 加密写 grape_t_repo_credentials(cred_type='bot') + 清 bot_token_status
       + 清 managed_repos.host_user_id（转路径 A，绑定后解析器即可命中 rc）
    """
    from src.domains.mgmt.user.db import resolve_managed_repo_key, managed_repo_exists
    from src.kernel.repo_key import parse_repo_key
    from src.kernel.credential_errors import credential_error_detail

    owner = _strip_provider_prefix(owner or "")
    if not owner or not repo_name:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    if provider or repo_key:
        repo_key = resolve_managed_repo_key(owner, repo_name,
                                            provider=provider, repo_key=repo_key)
    else:
        repo_key = resolve_managed_repo_key(owner, repo_name)
    # resolve_managed_repo_key 对未注册仓也返回构造 key——必须显式判存在
    if not managed_repo_exists(repo_key):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND",
            "message": f"仓库 {owner}/{repo_name} 未在平台托管，请先托管后再绑定 Bot Token"})
    _require_repo_bot_token_owner(user, repo_key, "绑定")

    _provider_str, _, _ = parse_repo_key(repo_key)
    _token = (body.bot_token or "").strip()
    if not _token:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_MISSING",
            "message": "bot_token 不能为空；如需清除请使用 PUT /api/repos/bot-token 传空串"
        })

    # 写入即校验：调上游 GET /user 验证有效性（spec：显式绑定必须立即校验）
    from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
    try:
        from src.kernel.token_resolver import create_provider_from_repo_key
        _vcs_provider = create_provider_from_repo_key(repo_key)
        user_data = _vcs_provider.verify_token(_token)
    except Exception as e:
        _http_code = extract_http_status_from_exc(e)
        if _http_code == 401:
            # Spec：TOKEN_REJECTED_UPSTREAM → HTTP 401（status 取 detail["code"]）
            _detail = credential_error_detail("TOKEN_REJECTED_UPSTREAM", _provider_str)
            raise HTTPException(status_code=_detail["code"], detail=_detail)
        if not _http_code:
            # provider 构造失败/通道异常：结构化 502，避免裸 500 无 error_code
            log.warning(f"bind_repo_bot_token: provider/verify failed: {type(e).__name__}")
            raise HTTPException(status_code=502, detail=credential_error_detail(
                "TOKEN_VERIFY_UNAVAILABLE", _provider_str))
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_INVALID",
            "message": "Bot Token 校验失败（无法通过上游验证），请检查 Token 有效性与网络后重试"
        })

    repo_bot_username = (user_data.get("login") or "") if isinstance(user_data, dict) else ""
    if not repo_bot_username:
        # Issue #6100：basic_password 平台凭据必须能派生 clone 用户名，否则拒绝入库。
        from src.domains.mgmt.user.repo_manager import (
            credential_username_mismatch_detail as _cu_mismatch,
            repo_bot_clone_username_required as _cu_required,
        )
        if _cu_required(repo_key, _provider_str, repo_bot_username):
            _detail = _cu_mismatch(
                repo_key, _provider_str,
                "令牌验证成功但无法解析所属账号 login，克隆用户名无法派生")
            raise HTTPException(status_code=_detail["code"], detail=_detail)

    # 加密写 rc（唯一权威）+ 清过期标记
    from src.domains.mgmt.user.db import set_repo_bot_credential_encrypted, update_managed_repo_bot_username
    try:
        set_repo_bot_credential_encrypted(repo_key, _token)
    except Exception as e:
        log.warning(f"bind_repo_bot_token: write rc failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "Bot Token 写入失败"})
    if repo_bot_username:
        try:
            update_managed_repo_bot_username(repo_key, repo_bot_username)
        except Exception as e:
            log.warning(f"bind_repo_bot_token: update bot_username failed: {e}")

    log.info(f"bind_repo_bot_token: repo={repo_key} verified login={repo_bot_username}")
    # 架构闸 C3：凭据写端点必须留审计（加密写 rc + 改 host_user_id 都属凭据面变更）
    log_audit("repos_bot_token_bind", user_id=user["id"], operator_id=user["id"],
              detail={"repo_key": repo_key, "bot_username": repo_bot_username,
                      "source": "explicit_bind", "verified": True})
    # Issue #6425：补绑后重算托管状态，credential_missing → 完整时清除标记。
    _bind_state = {}
    try:
        from src.domains.mgmt.user.db import reconcile_credential_host_status as _recon
        _bind_state = _recon(repo_key) or {}
    except Exception as _re:
        log.warning(f"bind_repo_bot_token: reconcile host status failed: {_re}")
    return {
        "message": "Bot Token 绑定成功（已通过上游校验）",
        "bot_username": repo_bot_username,
        "repo_key": repo_key,
        "verified": True,
        "is_hosted": bool(_bind_state.get("complete")),
        "credential_complete": bool(_bind_state.get("complete")),
        "missing": _bind_state.get("missing", []),
        "pat_no_refresh_hint": "此 Token 为 PAT 类型，不会自动续期，过期后需手动重新绑定",
    }


class HostUserBindBody(BaseModel):
    """Issue #6425：补绑托管人请求体（缺省 = 当前登录账号）。"""
    host_user_id: str = ""


@router.put("/{owner}/{repo_name}/host-user",
            operation_id="repos_host_user_bind",
            summary="Bind repository host user (credential repair)",
            description="Binds a user (default: current account) as the repository host after "
                        "verifying the account has a usable user credential for the platform. "
                        "Repairs a credential_missing (half-hosted) repo without re-hosting.")
@audited
def bind_repo_host_user(owner: str, repo_name: str, body: HostUserBindBody | None = None,
                        provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                        repo_key: str = Query("", description="目标仓库键 <provider>:<owner>/<repo>（同名仓跨平台精确匹配，可空）"),
                        user: dict = Depends(require_no_session_token)):
    """Issue #6425：为半截托管仓库指定托管人（补绑入口）。

    校验当前账号在该平台有可用用户凭据后写 ``managed_repos.host_user_id``：
    路径 B 的推送凭据来自托管人的用户凭据，写之前必须确认凭据可用，否则
    解析器会跳过仓库级 bot token，任务仍无凭据。
    """
    from src.domains.mgmt.user.db import (
        resolve_managed_repo_key, managed_repo_exists,
        set_managed_repo_host_user, reconcile_credential_host_status,
        get_host_status,
    )
    from src.kernel.repo_key import parse_repo_key

    owner = _strip_provider_prefix(owner or "")
    if not owner or not repo_name:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    if provider or repo_key:
        repo_key = resolve_managed_repo_key(owner, repo_name,
                                            provider=provider, repo_key=repo_key)
    else:
        repo_key = resolve_managed_repo_key(owner, repo_name)
    if not managed_repo_exists(repo_key):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND",
            "message": f"仓库 {owner}/{repo_name} 未在平台托管，请先托管后再补绑托管人"})
    _require_repo_bot_token_owner(user, repo_key, "补绑")
    _provider, _, _ = parse_repo_key(repo_key)
    _me = str(user.get("id") or "")
    _target = (body.host_user_id.strip() if body and body.host_user_id else _me) or _me
    if _target != _me and str(user.get("role") or "") != "admin":
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "只有管理员可指定他人为托管人；普通成员只能把当前账号设为托管人"})
    if _target == _me:
        _target_username = str(user.get("username") or "")
    else:
        # 管理员指定他人：凭据必须按目标账号身份查。若沿用发起者用户名，
        # get_user_token_for 的 OAuth 兜底会命中发起者令牌 → 目标无凭据也判「可用」。
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
        _target_acc = get_grape_account_by_id(_target) or {}
        _target_username = str(_target_acc.get("username") or "")
        if not _target_username:
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "USER_NOT_FOUND",
                "message": "指定的托管人账号不存在"})
    _tok = get_user_token_for(_target_username,
                              user_id=_target, provider=_provider)
    if not _tok:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_NOT_BOUND",
            "message": "当前账号缺少该平台的用户凭据，请先在设置中绑定 PAT 后再补绑托管人"})
    # Issue #6677 验收第 1 条：写库前用上游校验「这份 PAT 此刻可用」，过期/被撤销
    # （401）或无该仓权限（403）直接拒绝——不写 host_user_id，不制造「已托管」假象。
    try:
        from src.domains.mgmt.vcs import create_provider
        create_provider(_provider).verify_token(_tok)
    except HTTPException:
        raise
    except Exception as _ve:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        _code = extract_http_status_from_exc(_ve)
        if _code in (401, 403):
            try:
                from src.domains.mgmt.public import set_credential_health_any
                from src.domains.mgmt.user.credential_health import health_from_http_status
                set_credential_health_any(
                    _target, _provider, "pat", health_from_http_status(_code),
                    "绑定校验上游拒绝该凭据",
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
            except Exception as _he:  # noqa: BLE001 - 健康落库失败不改变拒绝结论
                log.warning(f"bind_repo_host_user: mark credential health failed: {_he}")
        if _code == 401:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "CREDENTIAL_TOKEN_REJECTED_UPSTREAM",
                "message": "该账号绑定的 PAT 已过期或被撤销，请先在设置中重新绑定有效 PAT"})
        if _code == 403:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "CREDENTIAL_PERMISSION_DENIED",
                "message": "该账号绑定的 PAT 无权访问此仓库，请重新授权或加回协作者后重试"})
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "CREDENTIAL_VERIFY_FAILED",
            "message": "暂时无法校验该账号的凭据（上游不可达），请稍后重试"})
    if not set_managed_repo_host_user(repo_key, _target):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND", "message": "仓库未找到"})
    # 补绑前已通过上游校验：该凭据恢复有效，清掉旧的失效投影（Issue #6677）。
    # 托管人凭据是「一份凭据服务多个仓」的单一状态源，必须整批清——只清当前仓会把
    # 同凭据名下的兄弟仓留在 credential_expired/denied。只接管凭据态，webhook/bot
    # 诊断不被冲掉。
    try:
        from src.domains.mgmt.public import set_credential_health_any
        set_credential_health_any(
            _target, _provider, "pat", "valid", "",
            time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
        from src.domains.mgmt.user.db import set_host_status_for_host_credential
        set_host_status_for_host_credential(
            _target, _provider, "",
            only_from=("credential_expired", "credential_denied"))
    except Exception as _che:  # noqa: BLE001 - 清除投影失败不阻断补绑
        log.warning(f"bind_repo_host_user: clear credential health failed: {_che}")
    state = reconcile_credential_host_status(repo_key) or {}
    log_audit("repos_host_user_bind", user_id=user["id"], operator_id=user["id"],
              detail={"repo_key": repo_key, "host_user_id": _target,
                      "verified_credential": True})
    return {
        "message": "托管人已补绑",
        "repo_key": repo_key,
        "host_user_id": _target,
        "is_hosted": bool(state.get("complete")),
        "credential_complete": bool(state.get("complete")),
        "missing": state.get("missing", []),
        # F3：help/api/02-repos.md 出参声明 host_status，补绑后回读托管状态，消除文档-实现漂移。
        # CS1-11：与列表/设置页同一份投影，不能直出库里的原始值。
        # CS3-08：入参保留三态（None=判定不可用，compose 不改写原始诊断），出参才收成 bool。
        "host_status": _compose_host_status(state.get("complete"),
                                            get_host_status(repo_key) or ""),
    }


class HostRequestBody(BaseModel):
    """Issue #7037 D3：申请托管人处理的说明（可选）。"""
    message: str = ""


@router.post("/{owner}/{repo_name}/host-request",
             operation_id="repos_host_request",
             summary="Request the repository host to repair credentials",
             description="Notifies the repository host (managed_repos.host_user_id) that a "
                         "member cannot complete a credential write. Reuses the existing "
                         "notification channel and writes an audit row; no new table. The "
                         "caller must be able to open the repository (user_repos row exists), "
                         "and cannot request themselves.")
@audited
def request_repo_host(owner: str, repo_name: str,
                      body: HostRequestBody | None = None,
                      provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                      repo_key: str = Query("", description="目标仓库键（可空）"),
                      user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import (
        get_host_user_id, get_host_vcs_username, get_user_repos,
    )
    from src.kernel.repo_key import repo_key_candidates, repo_key_casefold

    _rk = _resolve_repo_action_key(owner, repo_name, provider, repo_key)
    # Issue #6915 可见性口径：user_repos 有行即可打开仓库（不筛 is_join），
    # 与列表/工作区入口同判据——能看见的仓就能发起申请。
    if not is_worker_or_api_key(user):
        _visible = {repo_key_casefold(r.get("repo_key") or "")
                    for r in (get_user_repos(str(user.get("id") or "")) or [])}
        _targets = {repo_key_casefold(c) for c in repo_key_candidates(_rk)}
        if not (_visible & _targets):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "NOT_REPO_VISIBLE",
                "message": "无权对该仓库发起托管申请"})
    _host_uid = str(get_host_user_id(_rk) or "")
    if _host_uid in ("", "0"):
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "REPO_NO_HOST",
            "message": "该仓库尚未指定托管人，需平台管理员或仓库管理员先完成托管",
            "host_user_id": "", "host_user_login": ""})
    if _host_uid == str(user.get("id") or ""):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "ALREADY_REPO_HOST",
            "message": "本仓托管人就是当前账号，无需申请"})
    try:
        _host_login = get_host_vcs_username(_rk) or ""
    except Exception:  # noqa: BLE001 - 登录名只用于文案
        _host_login = ""
    _note = (body.message if body else "") or "有成员请求补齐该仓库的托管凭据"
    try:
        from src.domains.runtime.public import notify_repo_group
        notify_repo_group(_rk, "repo_host_request",
                          f"{_note}\n仓库：{_rk}\n托管人：{_host_login or _host_uid}\n"
                          f"申请人：{user.get('username') or user.get('id') or ''}")
    except Exception as _ne:  # noqa: BLE001 - 通知通道不可用不阻断审计与回执
        log.warning(f"request_repo_host: notify failed {_rk}: {_ne}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repo_host_requested", user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  detail={"repo_key": _rk, "host_user_id": _host_uid,
                          "host_user_login": _host_login})
    except Exception as _ae:  # noqa: BLE001
        log.warning(f"request_repo_host: audit failed {_rk}: {_ae}")
    return {"status": "ok", "repo_key": _rk, "host_user_id": _host_uid,
            "host_user_login": _host_login,
            "message": f"已通知本仓托管人 {_host_login or _host_uid} 处理"}


def _resolve_repo_action_key(owner: str, repo_name: str, provider: str,
                             repo_key: str) -> str:
    """Issue #7037：设置页动作接口共用的仓库定位（同名仓跨平台精确匹配）。"""
    from src.domains.mgmt.user.db import resolve_managed_repo_key, managed_repo_exists

    _owner = _strip_provider_prefix(owner or "")
    if not _owner or not repo_name:
        # 与兄弟路径（rehost / webhook 动作）同一契约：400 必须带 error_code，
        # 前端才有键可本地化，否则英文界面回退成后端中文原文。
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID", "message": "无效的仓库标识"})
    if provider or repo_key:
        _rk = resolve_managed_repo_key(_owner, repo_name,
                                       provider=provider, repo_key=repo_key)
    else:
        _rk = resolve_managed_repo_key(_owner, repo_name)
    if not managed_repo_exists(_rk):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND",
            "message": f"仓库 {_owner}/{repo_name} 未在平台托管"})
    return _rk


def _webhook_action_error(err: Exception) -> HTTPException:
    """动作失败转结果导向文案（不暴露上游 404 / 接口名）。

    对齐侧抛 ``WebhookAlignError`` 时按 ``error_code`` 分支（文案是给人看的，
    会改；分类必须由码承担）。非结构化异常（含上游 HTTP 失败）才走文案/状态码归因。
    """
    _msg = str(err or "")
    _code = str(getattr(err, "error_code", "") or "")
    if _code in ("REPO_ADMIN_REQUIRED", "WEBHOOK_NO_CREDENTIAL"):
        return HTTPException(status_code=403, detail={
            "code": 403, "error_code": "REPO_ADMIN_REQUIRED",
            "message": "平台账号不是该仓库管理员，需用仓库管理员的账号重新托管后再试"})
    if _code == "WEBHOOK_SECRET_NOT_APPLICABLE":
        return HTTPException(status_code=400, detail={
            "code": 400, "error_code": "WEBHOOK_SECRET_NOT_APPLICABLE",
            "message": "该平台的验签密钥由推送凭据承担，请先绑定推送凭据或重新托管"})
    if _code == "WEBHOOK_URL_NOT_CONFIGURED":
        return HTTPException(status_code=400, detail={
            "code": 400, "error_code": "WEBHOOK_URL_NOT_CONFIGURED",
            "message": "服务地址尚未配置，暂时无法重建 webhook，请联系管理员"})
    # Issue #7037 D4：上游 403/404/401 归四类结果语义，回结果导向文案，
    # 不把 ``POST .../hooks failed (404)`` 原文透给前端。
    from src.domains.mgmt.routes import _vcs_error_map as _vem
    _classified = _vem.classify_repo_failure(_vem.upstream_status_code(err), _msg)
    if _classified:
        _result = _classified["result"]
        if _result == _vem.RESULT_NO_ADMIN:
            return HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_ADMIN_REQUIRED",
                "result": _result, "message": _classified["message"]})
        if _result == _vem.RESULT_CREDENTIAL_REJECTED:
            return HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_CREDENTIAL_REJECTED",
                "result": _result, "message": _classified["message"]})
        # 码取结果名本身（repo_moved → REPO_MOVED），与前端映射表逐字对齐。
        return HTTPException(status_code=409, detail={
            "code": 409, "error_code": _result.upper(),
            "result": _result, "message": _classified["message"]})
    return HTTPException(status_code=502, detail={
        "code": 502, "error_code": "WEBHOOK_ACTION_FAILED",
        "message": "本次操作未完成，请稍后重试；如仍失败请用仓库管理员账号重新托管"})


def _run_webhook_action(repo_key: str, action: str, user: dict) -> dict:
    """重建 webhook / 生成验签密钥的共同实现（登录用户需为托管人或管理员）。

    调用方的用户令牌置顶候选链：GitHub 无托管人的仓正是靠仓库管理员这次主动操作
    补建 hook，不能只依赖库内（缺失的）托管人令牌；链尾仍保留库内候选。
    """
    from src.domains.mgmt.user.db import (
        get_host_status, reconcile_credential_host_status,
    )
    from src.domains.mgmt.user.webhook_alignment import (
        ADMIN_REQUIRED_STATUS, candidates_with_caller_token, rebuild_managed_webhook,
    )
    from src.kernel.repo_key import parse_repo_key
    _provider, _, _ = parse_repo_key(repo_key)
    _caller_token = ""
    try:
        from src.api.deps import get_user_token_for
        _caller_token = get_user_token_for(
            str(user.get("username") or ""), user_id=str(user.get("id") or ""),
            provider=_provider) or ""
    except Exception as _te:  # noqa: BLE001 - 取不到令牌回落库内候选链
        log.warning(f"repos webhook {action}: caller token lookup failed "
                    f"repo={repo_key}: {_te}")
    # 调用方令牌置顶、默认候选链兜底：代他人仓操作的管理员令牌未必是该仓 admin，
    # 替换整条链会把「可回落到托管人令牌」修复的仓打成 502。
    _resolver = ((lambda _rk, _t=_caller_token: candidates_with_caller_token(_rk, _t))
                 if _caller_token else None)
    try:
        built = rebuild_managed_webhook(
            repo_key, token_resolver=_resolver,
            operator=str(user.get("id") or "") or str(user.get("username") or ""))
    except Exception as e:  # noqa: BLE001 - 上游失败统一转结果导向文案
        if str(get_host_status(repo_key) or "") == ADMIN_REQUIRED_STATUS:
            from src.domains.mgmt.user.webhook_alignment import (
                WEBHOOK_ADMIN_REQUIRED, WebhookAlignError,
            )
            raise _webhook_action_error(
                WebhookAlignError(WEBHOOK_ADMIN_REQUIRED,
                                  "repository admin authorization required"))
        _err = _webhook_action_error(e)
        # 日志只写结果语义文案，不落上游原文（Issue #7037 D4）。
        log.warning(f"repos webhook {action} failed repo={repo_key}: "
                    f"{(_err.detail or {}).get('message') if isinstance(_err.detail, dict) else ''}")
        raise _err
    state = reconcile_credential_host_status(repo_key) or {}
    return {
        "message": "验签密钥已生成并同步到仓库" if action == "generate_secret"
                   else "webhook 已重建",
        "repo_key": repo_key,
        "webhook_id": int((built or {}).get("webhook_id") or 0),
        "is_hosted": bool(state.get("complete")),
        "credential_complete": bool(state.get("complete")),
        "missing": state.get("missing", []),
        "host_status": str(get_host_status(repo_key) or ""),
    }


@router.post("/{owner}/{repo_name}/webhook/rebuild",
             operation_id="repos_webhook_rebuild",
             include_in_schema=False,
             summary="Rebuild repository webhook",
             description="Rebuilds the managed webhook (delete old + create new with a "
                         "fresh signing secret). Reuses the hosting ownership permission "
                         "check; never falls back to a bot token when the platform only "
                         "accepts a repository admin.")
@audited
def rebuild_repo_webhook_action(owner: str, repo_name: str,
                                provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                                repo_key: str = Query("", description="目标仓库键 <provider>:<owner>/<repo>（同名仓跨平台精确匹配，可空）"),
                                user: dict = Depends(require_no_session_token)):
    _rk = _resolve_repo_action_key(owner, repo_name, provider, repo_key)
    _require_repo_bot_token_owner(user, _rk, "重建 webhook")
    return _run_webhook_action(_rk, "rebuild", user)


@router.post("/{owner}/{repo_name}/webhook/secret",
             operation_id="repos_webhook_secret_generate",
             include_in_schema=False,
             summary="Generate repository webhook signing secret",
             description="Generates a fresh signing secret for the managed webhook and "
                         "applies it upstream by rebuilding the hook. Same ownership "
                         "permission check as the other hosting actions.")
@audited
def generate_repo_webhook_secret_action(owner: str, repo_name: str,
                                        provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                                        repo_key: str = Query("", description="目标仓库键 <provider>:<owner>/<repo>（同名仓跨平台精确匹配，可空）"),
                                        user: dict = Depends(require_no_session_token)):
    _rk = _resolve_repo_action_key(owner, repo_name, provider, repo_key)
    _require_repo_bot_token_owner(user, _rk, "生成验签密钥")
    return _run_webhook_action(_rk, "generate_secret", user)


@router.post("/{owner}/{repo_name}/rehost",
             operation_id="repos_rehost_self",
             summary="Re-host repository with current account",
             description="Binds the current account as host (same ownership + credential "
                         "verification as the host-user bind action), then repairs hosting "
                         "immediately so the missing webhook / signing secret are rebuilt "
                         "within the same request.")
@audited
def rehost_repo_with_current_user(owner: str, repo_name: str,
                                  provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                                  repo_key: str = Query("", description="目标仓库键 <provider>:<owner>/<repo>（同名仓跨平台精确匹配，可空）"),
                                  user: dict = Depends(require_no_session_token)):
    # 复用既有补绑入口：归属校验 + 当前账号凭据上游校验都在其中完成。
    _bound = bind_repo_host_user(owner, repo_name, None, provider, repo_key, user)
    _rk = str((_bound or {}).get("repo_key") or "")
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(_rk)
    from src.domains.mgmt.user.webhook_alignment import rebuild_managed_webhook
    try:
        # 托管人已写入 → 默认候选链首位即该账号令牌，立即建 hook（不等 15min 对齐）。
        rebuild_managed_webhook(
            _rk, operator=str(user.get("id") or "") or str(user.get("username") or ""))
    except Exception as e:  # noqa: BLE001 - owner 模式不可用时回落到通用修复
        # REQ-D16：只认结构化 error_code，不再匹配上游/内部文案（措辞一变就静默退回 502）。
        if getattr(e, "error_code", "") == "WEBHOOK_SECRET_NOT_APPLICABLE":
            try:
                repair_host(_owner, _name, provider=_provider, user=user)
                # repair_host 在路径 A 会把 host_user_id 写回 0；本次动作语义是
                # 「用我的账号重新托管」，修复后再落一次托管人，避免被覆盖。
                from src.domains.mgmt.user.db import set_managed_repo_host_user
                set_managed_repo_host_user(_rk, str(user.get("id") or ""))
            except HTTPException:
                raise
            except Exception as _re:  # noqa: BLE001
                log.warning(f"repos rehost repair failed repo={_rk}: {_re}")
                raise HTTPException(status_code=502, detail={
                    "code": 502, "error_code": "REHOST_REPAIR_FAILED",
                    "message": "托管人已切换，但 webhook 重建未完成，请稍后重试或检查仓库管理员权限"})
        else:
            raise _webhook_action_error(e)
    from src.domains.mgmt.user.db import (
        get_host_status, reconcile_credential_host_status,
    )
    state = reconcile_credential_host_status(_rk) or {}
    from src.domains.mgmt.user.webhook_alignment import ADMIN_REQUIRED_STATUS
    # CS4-23：投影只算一次（此前同一入参连调两次，改一处漏一处就会不一致）。
    # CS3-08：入参保留三态，判定不可用时不改写原始诊断。
    _composed = _compose_host_status(state.get("complete"), str(get_host_status(_rk) or ""))
    return {
        "message": "已用当前账号重新托管",
        "repo_key": _rk,
        "host_user_id": str((_bound or {}).get("host_user_id") or ""),
        "is_hosted": bool(state.get("complete")),
        "credential_complete": bool(state.get("complete")),
        "missing": state.get("missing", []),
        # CS1-11：同一行在列表/设置页/补绑/rehost 四个出参上必须给同一个答案。
        "host_status": _composed,
        "admin_required": _composed == ADMIN_REQUIRED_STATUS,
    }


def _remove_old_bot_collaborator(repo_key: str, owner: str, repo_name: str,
                                  provider: str, user: dict, old_bot_username: str = ""):
    """R15.6: best-effort 移除旧 bot 协作者身份。

    只移除该仓库的旧 bot 协作者（R15.6.1），不移除其他仓库的旧 bot（R15.6.2）。
    移除失败不影响新 token 写入（R15.6.3 best-effort）。
    """
    if not old_bot_username:
        # 查 DB 获取旧 bot_username
        try:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                c.execute("SELECT bot_username FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
                _row = c.fetchone()
                if _row and _row[0]:
                    old_bot_username = _row[0]
        except Exception:
            return
    if not old_bot_username:
        return
    try:
        from src.domains.mgmt.vcs import create_provider_from_repo_key
        _provider = create_provider_from_repo_key(repo_key)
        # 移除旧 bot 需要用 owner token（有仓库管理权限的 token）
        _remove_token = get_user_token_for(
            user["username"], user_id=str(user.get("id") or ""), provider=provider) or ""
        if _remove_token:
            _provider.remove_collaborator(_remove_token, owner, repo_name, old_bot_username)
    except Exception as _re:
        log.warning(f"_remove_old_bot_collaborator: failed (best-effort): {_re}")


class DeployUrlBody(BaseModel):
    full_name: str
    deploy_url: str = ""


def _validate_deploy_url(url: str) -> str:
    """校验 deploy_url：空串允许（清除），非空必须以 http:// 或 https:// 开头，长度 ≤512。"""
    url = (url or "").strip()
    if not url:
        return ""
    if len(url) > 512:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "部署 URL 长度不能超过 512 字符"})
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "部署 URL 必须以 http:// 或 https:// 开头"})
    return url


@router.put("/deploy-url", operation_id="repos_deploy_url_set", summary="Set deployment URL", description="Registers the deployed access URL of the business system.")
@audited
def set_deploy_url(body: DeployUrlBody, user: dict = Depends(require_no_session_token)):
    """登记业务系统部署后的访问 URL"""
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    deploy_url = _validate_deploy_url(body.deploy_url)
    # B 批实弹修复：前缀按 managed_repos 真实行解析（裸 to_repo_key 恒默认 gitcode）
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    _dn_parts = body.full_name.split("/", 1)
    repo_key = resolve_managed_repo_key(_strip_provider_prefix(_dn_parts[0]), _dn_parts[-1])
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.settings.write")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET deploy_url=? WHERE repo_key=?", (deploy_url, repo_key))
        if c.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未找到"})
        db.commit()
    return {"message": "部署 URL 已更新", "deploy_url": deploy_url}


@router.get("/deploy-url/{owner}/{repo_name}", operation_id="repos_deploy_url", summary="Get repository deployment URL", description="Returns the repository deployment access URL.")
def get_deploy_url(owner: str, repo_name: str, user: dict = Depends(require_no_session_token)):
    """获取仓库的部署访问 URL"""
    from src.kernel.session_manager import db, db_lock
    # QA N1（2026-11-13）：与 set_deploy_url 同口径——裸 to_repo_key 恒默认 gitcode，
    # github/gitee 仓 PUT 成功后再 GET 会读回空串。按 managed_repos 真实前缀解析。
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(_strip_provider_prefix(owner), repo_name)
    with db_lock:
        c = db.cursor()
        c.execute("SELECT deploy_url FROM managed_repos WHERE repo_key=?", (repo_key,))
        row = c.fetchone()
    return {"deploy_url": (row[0] if row else "") or ""}


def _ensure_vcs_maintainer(user: dict, provider: str, owner: str, repo_name: str,
                           scope: str, rate_msg: str) -> None:
    """VCS 侧 maintainer 及以上校验（B 批：卡驱动 login + 方言分派权限归一）。

    规则与归属接管同口径，共用 ``_probe_vcs_maintainer`` 的三态结果：GitHub role in
    (admin, maintain)；Gitee 系 access_level>=40 或 permission=="admin"；仓库所有者
    天然通过。失败不兜底：token 缺失 / API 不可达 / 无法判定都不放行。
    本函数只负责把三态翻成 HTTP 语义——deny → 403，限流 → 429，其余无法判定 → 502。
    """
    _probe = _probe_vcs_maintainer(user, provider, owner, repo_name)
    if _probe["state"] == _VCS_PASS:
        return
    _pname = _probe["provider_name"] or provider or ""
    if _probe.get("exc") is not None:
        # 令牌/身份类异常保持原状态码透传（与旧实现一致，不改变调用方语义）。
        raise _probe["exc"]
    if _probe["reason"] == "rate_limited":
        raise HTTPException(status_code=429, detail={"code": 429, "message": rate_msg})
    if _probe["state"] == _VCS_DENY:
        _role = _probe["role"] or "未知"
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": f"{scope}需要 {_pname} maintainer 及以上权限（当前角色：{_role}）"})
    raise HTTPException(status_code=502, detail={
        "code": 502, "message": f"无法获取当前用户 {_pname} 身份"})


def _check_unmanage_vcs_permission(user: dict, owner: str, repo_name: str, repo_provider: str) -> None:
    """解除托管前的 VCS 侧 maintainer 复核（B 批：方言分派，零平台分支）。

    读权限（能看到）≠ 写权限（能解除），本闸门在 VCS 侧独立复核；失败不兜底。
    """
    _ensure_vcs_maintainer(user, repo_provider, owner, repo_name,
                           scope="解除托管",
                           rate_msg="权限校验被限流，请稍后重试（未解除任何托管）")


def _cleanup_repo_data(repo_key: str, owner: str, repo: str) -> dict:
    """解除托管时的同步清理：关联数据表 + 仓库 skill 目录 + workspace 目录。

    Issue #340：升级为级联清理（issue/issue_state/agent_tasks/devops_pipeline_scene 等
    全量关联数据 + 事务化 + 审计日志），统一入口见 src/repo_cleanup.py。
    本函数保留为兼容包装（历史调用方/测试）；DB 事务失败时降级为旧行为（记日志不抛出）。

    repo_key 为 owner/repo（无前缀）；兼容历史可能存在的 gitcode: 前缀数据。
    用户维度数据（workspaces/chat/{user_id}、workspaces/{owner} 根）不清理。
    返回清理统计。
    """
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data, RepoCleanupError
    try:
        return cascade_cleanup_repo_data(repo_key, owner, repo, trigger="legacy")
    except RepoCleanupError:
        # 事务已回滚：返回空统计（与旧行为一致，不产生半清理）
        return {"tables": 0, "skill_dirs": 0, "workspace_dirs": 0,
                "dry_run": False, "trigger": "legacy"}


@router.get("/migrate-orgs", operation_id="repos_migrate_orgs",
            summary="List current user's Grape orgs for repo migration",
            description="Returns the Grape organizations the current user belongs to, used to populate the target-org dropdown on the migrate dialog (Issue #543).")
def list_migrate_orgs(user: dict = Depends(require_no_session_token)):
    """迁移目标组织下拉框数据源（Issue #543）。

    返回当前登录用户在 Grape 平台所属的组织列表 + 用户个人登录名（仓库可迁到个人名下）。
    鉴权：require_no_session_token（与 /migrate 同口径）；未登录 401。
    """
    from src.kernel.session_manager import db, db_lock

    orgs = []
    personal_login = user.get("username") or ""

    try:
        with db_lock:
            c = db.cursor()
            # 查用户所属组织（含个人组织），与 /orgs 端点同源
            c.execute(
                "SELECT o.id, o.name, o.slug, o.is_personal, o.owner_id, m.role "
                "FROM organization o "
                "JOIN org_member m ON m.org_id = o.id "
                "WHERE m.user_id = ? "
                "ORDER BY o.is_personal DESC, o.name ASC",
                (user["id"],))
            rows = c.fetchall()
        for r in rows:
            # Issue #593：个人组织由 personal 字段独立返回，orgs 列表跳过 is_personal 条目，
            # 避免迁移目标组织下拉框出现重复的"个人"项（与右上角"我的组织"口径保持一致）。
            if r[3]:  # is_personal=True
                continue
            orgs.append({
                "login": r[2] or "",  # slug 作为迁移目标 owner
                "name": r[1] or r[2] or "",
                "avatar_url": "",
                "is_personal": bool(r[3]),
                "role": r[5] or "member",
            })
    except Exception as e:
        log.warning(f"list_migrate_orgs: query failed for user={user.get('id', 0)}: {e}")
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "无法获取组织列表，请稍后重试"})

    return {"orgs": orgs, "personal": personal_login}


@router.post("/migrate", operation_id="repos_migrate", summary="Migrate repo to another Grape org", description="Rebinds a repo from one Grape organization to another. The repo's VCS location (owner/repo) does not change — only the Grape-internal org_id association is updated.")
@audited
def migrate_repo(body: MigrateRepoBody, user: dict = Depends(require_no_session_token)):
    """仓库迁移（Issue #540）：在 Grape 平台内将仓库从源组织改绑到目标组织。

    与 VCS 侧的仓库转移无关——仓库在 GitCode/GitHub 的实际位置不变，
    只更新 Grape managed_repos.org_id 及关联数据的组织归属。

    - webhook/bot token 沿用原配置，不重建；
    - 场景配置 / Issue 关联随 org_id 改写跟随；
    - 工作区目录不迁移（按 repo_key 定位，org_id 变更不影响路径）。

    前置校验（失败返回明确错误，不破坏现有托管）：
    1. 源 repo_key 存在于 managed_repos（404）
    2. 当前用户是源仓库的 admin/owner（403）
    3. 目标组织存在且当前用户是目标组织成员（403）
    """
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    from src.api.deps import check_repo_write_access

    repo_key = to_repo_key(body.repo_key)
    target_owner = (body.target_owner or "").strip()
    target_repo = (body.target_repo or "").strip()
    if not target_owner:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "目标组织不能为空"})

    # 校验 1：源 repo_key 存在于 managed_repos
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT COALESCE(org_id, 0), COALESCE(is_org_repo, 0) "
                "FROM managed_repos WHERE repo_key=?",
                (repo_key,),
            )
            row = c.fetchone()
    except Exception as e:
        log.warning(f"migrate_repo: managed_repos lookup failed: {e}")
        row = None

    if not row:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "源仓库未托管，无法迁移"})
    src_org_id = row[0] or ""

    # 校验 2：当前用户对源仓库有访问权
    check_repo_write_access(user, repo_key, "repo.settings.write")
    if int(row[1] or 0):
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "ORG_REPO_PROTECTED",
            "message": "组织自动仓库禁止迁移",
        })

    # 校验 3：目标组织存在且当前用户是成员
    # target_owner 是 Grape organization.slug
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT o.id, o.is_personal, o.max_repos, m.role "
                "FROM organization o "
                "JOIN org_member m ON m.org_id = o.id "
                "WHERE o.slug = ? AND m.user_id = ?",
                (target_owner, user["id"]))
            org_row = c.fetchone()
    except Exception as e:
        log.warning(f"migrate_repo: target org lookup failed: {e}")
        org_row = None

    if not org_row:
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": f"目标组织 '{target_owner}' 不存在或您不是该组织成员"})
    target_org_id = org_row[0]
    target_max_repos = int(org_row[2] or 0)

    if target_org_id == src_org_id:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "目标组织与源组织相同，无需迁移"})

    transfer_result, updated = transfer_managed_repo_to_org(
        repo_key,
        src_org_id,
        target_org_id,
        user["id"],
        max_repos=target_max_repos,
        include_rows=True,
    )
    if transfer_result == "quota":
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "ORG_REPO_QUOTA_EXCEEDED",
            "message": "组织仓库数量已达上限",
        })
    if transfer_result == "busy":
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "ORG_REPO_BUSY",
            "message": "组织仓库绑定繁忙，请稍后重试",
        })
    if transfer_result == "protected":
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "ORG_REPO_PROTECTED",
            "message": "组织自动仓库禁止迁移",
        })
    if transfer_result != "transferred":
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "REPO_ALREADY_BOUND",
            "message": "仓库迁移条件已变化，请刷新后重试",
        })

    log_audit(
        "org_repo_transfer",
        user_id=user["id"],
        operator_id=user["id"],
        detail={
            "repo_key": repo_key,
            "source_org_id": src_org_id,
            "target_org_id": target_org_id,
            "via": "repos_migrate",
        },
    )

    log.info(f"repos/migrate: {repo_key} org {src_org_id}->{target_org_id} by user={user.get('id', 0)}, {updated} rows updated")
    return {
        "message": "仓库迁移成功",
        "old_repo_key": repo_key,
        "new_repo_key": repo_key,
        "old_org_id": src_org_id,
        "new_org_id": target_org_id,
        "rows_updated": updated,
    }


def _check_migrate_vcs_permission(user: dict, owner: str, repo_name: str, repo_provider: str) -> None:
    """迁移目标仓库的 VCS 侧 maintainer 复核（B 批：方言分派，零平台分支）。

    规则与托管侧同口径；失败不兜底（token 缺失 / API 不可达 / 无法判定 → 403）。
    """
    _ensure_vcs_maintainer(user, repo_provider, owner, repo_name,
                           scope="迁移目标仓库",
                           rate_msg="权限校验被限流，请稍后重试（未执行迁移）")


@router.post("/remove", operation_id="repos_remove", summary="Remove hosting", description="Removes hosting for a repository (unregisters webhook/bot bindings).")
@audited
def remove_managed_repo(body: RepoAction, user: dict = Depends(require_no_session_token)):
    from src.kernel.repo_key import to_repo_key
    parts = body.full_name.split("/", 1)
    if len(parts) != 2:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    owner, repo_name = parts
    # 前端可能带平台前缀（github:owner/demo）——VCS 调用必须用裸 owner，
    # 否则上游 URL 变成 /repos/github:owner/demo/... → 404（实弹 2026-11-13）。
    owner = _strip_provider_prefix(owner)

    # 真实前缀解析：只认「用户/前端声明的那个平台」，不再从全部平台候选里取第一行。
    # 旧实现 `repo_key IN (全部平台候选) LIMIT 1` 在 GitHub/GitCode 同名仓并存时会挑中
    # 库里先返回的那一行 → 点「解除托管」可能把另一个平台的同名仓解掉。多候选且无平台线索时直接 409。
    from src.kernel.repo_key import parse_repo_key
    from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
    _hint_key = (getattr(body, "repo_key", "") or "").strip()
    _hint_prov = (getattr(body, "provider", "") or "").strip()
    repo_key, _cands = _resolve_rk(_hint_key or f"{owner}/{repo_name}", provider=_hint_prov)
    if not repo_key:
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "REPO_PLATFORM_AMBIGUOUS",
            "message": "同名仓库在多个平台都有托管，请先选择具体平台再解除托管",
            "candidates": _cands,
        })
    _repo_exists = False
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c0 = db.cursor()
            c0.execute("SELECT repo_key FROM managed_repos WHERE repo_key=?", (repo_key,))
            row0 = c0.fetchone()
        if row0 and row0[0]:
            _repo_exists = True
    except Exception as _pk_err:
        # 读库失败不能折叠成 404「仓库未找到」（否则用户以为无事可做）。
        _raise_unbind_precheck_failed(user, repo_key, _pk_err)

    # 不存在的仓库直接 404（避免对未托管仓库做无意义的 VCS 权限调用）
    if not _repo_exists:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未找到"})

    repo_provider, _pk_owner, _pk_repo = parse_repo_key(repo_key)
    if _pk_owner:
        owner = _pk_owner
    if _pk_repo:
        repo_name = _pk_repo

    # 救火闸门（docs/weekly-08/unmanage-permission-guard-design.md）：
    # 解除托管前校验发起人在 VCS 侧的仓库权限，maintainer 及以上才放行。
    # 必须放在 token 分流/删 webhook 等任何副作用之前。
    _check_unmanage_vcs_permission(user, owner, repo_name, repo_provider)

    # B 批（2026-11-13）：token 与全局 bot 回落都按 provider 派生，零平台分支
    from src.domains.mgmt.user.db import get_global_bot_token_for, get_host_user_id
    owner_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=repo_provider)
    api_token = owner_token
    if not api_token:
        api_token = get_bot_token(repo_owner=owner, repo_name=repo_name)
    global_bot_token = get_global_bot_token_for(repo_provider)
    if not api_token:
        api_token = global_bot_token

    # 先读取该仓库的 repo bot 身份/凭据（后面删 managed_repos 就取不到了）
    repo_bot_token = ""
    repo_bot_username = ""
    for _r in user_db.get_managed_repos(user["id"]):
        if _r["repo_key"] == repo_key:
            repo_bot_token = _r.get("bot_gitcode_token", "") or _r.get("bot_github_token", "") or ""
            repo_bot_username = _r.get("bot_username", "") or ""
            break
    try:
        # S82 起凭据权威在 grape_t_repo_credentials，旧列可能已被置空
        repo_bot_token = user_db.get_repo_credential_value(repo_key, "bot") or repo_bot_token
    except Exception as _rc_e:
        log.warning(f"remove_managed_repo: read repo bot credential failed: {_rc_e}")

    # 删除远端 webhook：必须成功（或确认远端已不存在），才允许删本地托管行，
    # 避免「DB 已删、远端 webhook 仍在」分叉（Issue #5464）。
    from src.domains.mgmt.user.repo_manager import (
        _get_managed_webhook, get_hosting_provider_config,
    )
    wh_id = _get_managed_webhook(repo_key)
    if wh_id:
        _cfg_del = get_hosting_provider_config(repo_provider)
        _candidates = []
        for _t in (owner_token, repo_bot_token, global_bot_token, api_token):
            if _t and _t not in _candidates:
                _candidates.append(_t)
        _last_err = None
        _removed_ok = False
        _del_codes = []
        for _t in _candidates:
            try:
                _cfg_del["remove_webhook"](_t, owner, repo_name, wh_id)
                _removed_ok = True
                break
            except Exception as _we:
                _last_err = _we
                _del_codes.append(_upstream_status_code(_we))
                if _upstream_status_code(_we) == 404:
                    # 复审 CS3-08：404 只有对「已确认有管理权限的候选」才算幂等成功。
                    # 所有者令牌是解绑前经过 _check_unmanage_vcs_permission 校验的；
                    # 其它候选（bot / 解析令牌）在 GitHub 等平台对「无仓权限」也回 404，
                    # 若一律当「远端已不存在」，会在 hook 仍在时删掉本地托管行。
                    if owner_token and _t == owner_token:
                        _removed_ok = True
                        break
                    log.warning(f"remove_managed_repo: candidate returned 404 for "
                                f"{repo_key} but is not the verified owner token; trying next")
                    continue
                log.warning(f"remove_managed_repo: delete webhook {wh_id} failed "
                            f"(token candidate): {_we}")
        if not _removed_ok:
            log.warning(f"remove_managed_repo: webhook {wh_id} still present for "
                        f"{repo_key}: {_last_err}")
            # Issue #5464（复审 Required-3）：与托管侧同口径分层——权限类不可盲重试，
            # 网络/5xx 才是可重试。**全部候选**都是 401/403 才判权限类（复审
            # Informational-2：混合态如 owner 500 + bot 403 不应被判成「换凭据也没用」）。
            _del_code = _upstream_status_code(_last_err)
            log_audit("repos_unmanage", user_id=user["id"], operator_id=user["id"],
                      detail={"repo_key": repo_key, "webhook_id": wh_id,
                              "result": "remote_webhook_failed",
                              "upstream_status": _del_code or None})
            if _del_codes and all(c in (401, 403) for c in _del_codes):
                raise HTTPException(status_code=403, detail=_unbind_cleanup_detail(
                    403, upstream_status=_del_code,
                    message="无权删除远端 webhook：请使用仓库管理员/所有者凭据后重试",
                    retryable=False,
                    retry_hint="请用对该仓库有管理权限的账号重新登录或绑定凭据；权限类失败重试无效"))
            raise HTTPException(status_code=502, detail=_unbind_cleanup_detail(
                502, upstream_status=_del_code,
                message="远端 webhook 删除失败，已保留托管记录；请稍后重试",
                retryable=True,
                retry_hint="上游暂时不可用时可稍后重试；也可使用「修复托管」重建 webhook"))

    # 解除托管：移除 bot 协作者身份（失败仅记日志——bot 残留不影响重托管，
    # 重托管会幂等邀请/复用；webhook 才是重托管的关键残留物）
    try:
        # 全局 bot 用户名（B 批：统一来源链 resolve_bot_username，卡驱动 + 存量族派生）
        from src.domains.mgmt.user.repo_manager import resolve_bot_username as _resolve_bot
        try:
            global_bot_username = _resolve_bot(repo_provider) or ""
        except Exception as _rb_e:
            log.warning(f"remove_managed_repo: resolve_bot_username({repo_provider}) failed: {_rb_e}")
            global_bot_username = ""
        # Issue #372: 路径 B 仓库（无 bot token）跳过 bot 协作者移除——托管时未邀请 bot
        _is_path_b = (not repo_bot_token and not global_bot_username and get_host_user_id(repo_key) > 0)
        # B 批：协作者函数对按卡方言解析一次，两个 bot 分支共用（解析失败仅降级不做移除）
        _remove_f = None
        try:
            from src.domains.mgmt.user.repo_manager import get_collaborator_funcs
            _, _remove_f = get_collaborator_funcs(repo_provider)
        except Exception as _cf_e:
            log.warning(f"remove_managed_repo: collaborator funcs unavailable ({repo_provider}): {_cf_e}")
        if not _is_path_b:
            if owner_token and global_bot_username and _remove_f:
                try:
                    # B 批：协作者移除走卡驱动函数对（webhook_dialect 同轴分派）
                    _rm_ok = _remove_f(owner_token, owner, repo_name, global_bot_username)
                    if not _rm_ok:
                        log.warning(f"Remove global bot collaborator failed (perm?): {global_bot_username} @ {owner}/{repo_name}")
                except Exception as e:
                    log.warning(f"Remove global bot collaborator error: {e}")
            # repo bot（若配置且非全局 bot）
            if owner_token and repo_bot_username and repo_bot_username != global_bot_username and _remove_f:
                try:
                    # B 批：repo bot 移除同走卡驱动函数对（复用上面已解析的 _remove_f）
                    _rm_ok2 = _remove_f(owner_token, owner, repo_name, repo_bot_username)
                    if not _rm_ok2:
                        log.warning(f"Remove repo bot collaborator failed (perm?): {repo_bot_username} @ {owner}/{repo_name}")
                except Exception as e:
                    log.warning(f"Remove repo bot collaborator error: {e}")
    except Exception:
        pass

    from src.domains.mgmt.user.db import (RepoCredentialCleanupError,
                                          RepoManagedRowDeleteError, RepoPrecheckError)
    try:
        removed = user_db.remove_managed_repo(repo_key)
    except RepoPrecheckError as _pk_e:
        _raise_unbind_precheck_failed(user, repo_key, _pk_e)
    except RepoManagedRowDeleteError as _mr_e:
        # 凭据已清、托管行删除失败（复审 Informational-1）：是可重试的部分失败，不是 404。
        log.warning(f"repos/remove: managed row delete failed repo={repo_key}: {_mr_e}")
        log_audit("repos_unmanage", user_id=user["id"], operator_id=user["id"],
                  detail={"repo_key": repo_key, "webhook_id": wh_id,
                          "result": "managed_row_delete_failed",
                          "error": str(_mr_e)[:200]})
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "UNBIND_MANAGED_ROW_DELETE_FAILED",
            "message": "托管记录删除失败（仓库凭据已清理）；请稍后重试",
            "host_status": "partial", "missing": [], "step": "delete_managed_row",
            "retryable": True,
        })
    except RepoCredentialCleanupError as _cc_e:
        # 凭据没清干净 → 托管行保留，用户可重试（fail-closed，不留半清状态）
        log.warning(f"repos/remove: credential cleanup failed repo={repo_key}: {_cc_e}")
        log_audit("repos_unmanage", user_id=user["id"], operator_id=user["id"],
                  detail={"repo_key": repo_key, "webhook_id": wh_id,
                          "result": "credential_cleanup_failed",
                          "error": str(_cc_e)[:200]})
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "UNBIND_CREDENTIAL_CLEANUP_FAILED",
            "message": "仓库级凭据清理失败，已保留托管记录；请稍后重试",
            "host_status": "partial", "step": "remove_credentials", "retryable": True,
        })
    if not removed:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未找到"})
    # 写后联想：解除托管后立即失效 user_repos 缓存，仓库马上落进「未托管」表
    user_db.invalidate_user_repos(user["id"])
    # Issue #340 级联清理：需求中心 Issue 卡片、流水线/事件、知识基线、场景关联、
    # 会话/技能/IM 绑定等全部关联数据，事务化 + 审计日志；失败可重试且无半清理。
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data, RepoCleanupError
    try:
        _stats = cascade_cleanup_repo_data(repo_key, owner, repo_name,
                                           trigger="platform",
                                           operator_id=user.get("id", 0) or 0)
        log.info(f"repos/remove: cascade cleanup {repo_key} done: {_stats}")
    except RepoCleanupError as e:
        # DB 事务已回滚（managed_repos 移除独立提交，可重试：再次解除托管会 404，
        # 故返回明确错误提示用户重试清理）
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": f"关联数据清理失败（已回滚，无半清理），请重试: {e}"})
    log_audit("repos_unmanage", user_id=user["id"], operator_id=user["id"],
              detail={"repo_key": repo_key, "webhook_id": wh_id,
                      "credentials": ["bot", "webhook"], "result": "ok"})
    return {"message": "已移除仓库，并已清空全部相关数据"}


class ProjectInfoFileEntry(BaseModel):
    path: str
    bytes: int
    available: bool
    reason_code: str


class ProjectInfoDegradedReason(BaseModel):
    code: str | None = None
    detail: str | None = None
    stage: str | None = None


class ProjectInfoFallbackEntry(BaseModel):
    source: str | None = None
    command: str | None = None


class ProjectInfoMeta(BaseModel):
    """meta 的已知字段显式入契约；其余构建期字段（build_ms 等）透传。"""
    model_config = ConfigDict(extra="allow")
    engine_version: str | None = None
    degraded: bool | None = None
    note: str | None = None
    degraded_reason: ProjectInfoDegradedReason | None = None
    fallback: list[ProjectInfoFallbackEntry] | None = None
    sections_available: dict[str, bool] | None = None


class ProjectInfoResponse(BaseModel):
    repo_key: str
    files: dict[str, str] = Field(default_factory=dict)
    files_index: list[ProjectInfoFileEntry] = Field(default_factory=list)
    meta: ProjectInfoMeta = Field(default_factory=ProjectInfoMeta)


@router.get("/{owner}/{repo}/project-info", operation_id="repos_project_info", summary="Get project knowledge", response_model=ProjectInfoResponse, response_model_exclude_none=True, description="Reads the authoritative project-knowledge baseline for a repository. `files` is a path->content dictionary (map<string,string>, authoritative); `files_index` is the ordered list projection of the same data (path/bytes/available/reason_code) for list-style consumers. `meta` carries commit/branches/updated/degraded; when degraded=true it also carries `degraded_reason` (code/detail/stage) and `fallback` (source + executable command with `<owner>/<repo>/<branch>` placeholders, e.g. `grape git-repo tree --owner <owner> --repo <repo> --ref <branch> --depth single`) so callers get a machine-readable reason and a fallback way to fetch data. `meta.sections_available` flags section content availability (do not string-match the literal N/A). Dual: user (JWT/API key) and session token (tk_, repo scope must match).")
def get_repo_project_info(owner: str, repo: str, user: dict = Depends(get_current_user_or_api_key)):
    """读取仓库的权威项目知识基线（repo 全局，多机共享，见 multi-issue-isolation-design.md §2.4）。

    返回 files（path->content 字典）+ files_index（列表投影）+ meta（commit/branches/updated/degraded）。无基线 → 空 files + meta。

    #219 按需获取：支持会话 token（tk_）——要求仓库作用域匹配（防绑 A 读 B）；
    JWT / API Key 用户维持现状（依赖 x-token-scope 的 user 通道）。
    """
    from src.kernel.repo_key import split_owner_repo, to_repo_key
    from src.domains.runtime.public import (
        build_project_info_files_index,
        load_project_info,
        normalize_project_info_response,
    )
    # 前缀必须解析真实平台：裸 to_repo_key 默认 gitcode:，gitee/github 托管仓会读错 key
    # （2026-11-14 实锤：gitee:<ACCOUNT>/... 的 project-info 返回 gitcode: 前缀 + 空基线）
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    from src.api.deps import check_repo_access as _check_repo_read
    _check_repo_read(user, repo_key)
    if is_worker_session(user):
        # 场景化作用域（src/kernel/scene_policy.py）：PROJECT_INFO = repo_bound
        from src.kernel.scene_policy import Scene as _Scene, decide as _decide_scene

        _d = _decide_scene(_Scene.PROJECT_INFO, user.get("repo_key") or "", repo_key)
        if not _d.ok:
            # Issue #4246：作用域不匹配单独错误码，不得与「未托管」混淆。
            raise HTTPException(status_code=403, detail={
                "code": "scope_mismatch", "error_code": _d.code,
                "message": f"无权读取该项目知识（{_d.message}）"})
    # Issue #4246：鉴权/作用域校验通过后，再判定仓库是否已托管（未托管统一 403 unhosted）。
    from src.domains.mgmt.repo_hosting import ensure_repo_hosted
    ensure_repo_hosted(owner, repo)
    files, meta = load_project_info(repo_key)
    files, meta = normalize_project_info_response(files, meta)
    files_index = build_project_info_files_index(files, meta)
    return {"repo_key": repo_key, "files": files, "files_index": files_index, "meta": meta}


class SceneRecommendConfigBody(BaseModel):
    fallback_scene: str = ""
    rules: list = []  # [{"scene_id": "", "condition": ""}]
    # 默认场景开关：开启后未显式指定场景的新 issue 直接落 fallback_scene，跳过智能推荐。
    use_fallback_as_default: bool = False


def _resolve_scene_recommend_repo_key(owner: str, repo: str, provider: str = "") -> str:
    """按 managed_repos 实际前缀解析 repo_key（Issue #487）。

    固定 to_repo_key（默认 gitcode: 前缀）在 github: 托管仓上读写错 key，
    导致保存假成功。与 /scenes/with-pipeline 同源：裸名查 DB 解析真实前缀，
    已带前缀幂等返回。

    同名仓跨平台隔离：调用方给了 provider / 请求上下文已声明平台就按那个平台走；
    多平台并存且无线索时不再"取第一行"，退回默认前缀（读路径不阻断，写路径由
    save_scene_recommend_config 的落库自检兜底）。
    """
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
    owner_repo = f"{owner}/{repo}"
    if ":" in owner or ":" in repo:
        return to_repo_key(owner_repo)
    _rk, _cands = _resolve_rk(owner_repo, provider=provider)
    if _rk:
        return _rk
    if _cands:
        log.warning(f"scene-recommend-config: 同名仓多平台并存且无平台线索，按默认前缀处理: {_cands}")
    return to_repo_key(owner_repo)


@router.get("/{owner}/{repo}/scene-recommend-config", operation_id="repos_scene_recommend_config_get", summary="Get scene recommend config", description="Reads the repository smart scene-recommend config (fallback scene + routing rules).")
def get_scene_recommend_config(owner: str, repo: str,
                               provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                               user: dict = Depends(require_no_session_token)):
    """读取仓库智能推荐配置（兜底场景 + 路由规则）。"""
    from src.domains.mgmt.user.db import get_scene_recommend_config
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)
    _require_repo_access(user, repo_key)
    return get_scene_recommend_config(repo_key)


@router.put("/{owner}/{repo}/scene-recommend-config", operation_id="repos_scene_recommend_config_set", summary="Save scene recommend config", description="Saves the repository scene-recommend config. Self-checks on write: filters out rules whose scene_id is not in the current scene list; fallback_scene is required.")
@audited
def save_scene_recommend_config(owner: str, repo: str, body: SceneRecommendConfigBody,
                                provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                                user: dict = Depends(require_no_session_token)):
    """保存仓库智能推荐配置（兜底场景 + 路由规则）。

    写入时自检：过滤 scene_id 不在当前场景列表中的规则。
    fallback_scene 必填，空则报错。
    #487：repo_key 按 managed_repos 实际前缀解析；场景列表为空 / 落库失败
    返回明确 400，不再假成功。
    """
    from src.domains.mgmt.user.db import set_scene_recommend_config
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)

    # 校验 fallback_scene 非空
    if not body.fallback_scene or not body.fallback_scene.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "兜底场景不能为空"})

    # 校验规则 key 不重复
    seen = set()
    for r in (body.rules or []):
        sid = (r.get("scene_id") or "").strip() if isinstance(r, dict) else ""
        if sid in seen:
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"场景 '{sid}' 重复"})
        seen.add(sid)

    _require_repo_access(user, repo_key, "repo.settings.write")

    try:
        saved = set_scene_recommend_config(
            repo_key, body.fallback_scene.strip(), body.rules or [],
            use_fallback_as_default=body.use_fallback_as_default)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    if not saved:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "智能推荐配置保存失败（仓库行不存在或写入不满足），请稍后重试"})
    log_audit(
        "repos_scene_recommend_config_set",
        user_id=user.get("id", 0),
        operator_id=user.get("id", 0),
        detail={"repo_key": repo_key, "fallback_scene": body.fallback_scene.strip(),
                "use_fallback_as_default": bool(body.use_fallback_as_default)},
    )
    return {"message": "智能推荐规则已保存"}


def _require_repo_access(user: dict, repo_key: str, write_capability: str = "") -> None:
    """仓库级端点统一鉴权（A9 水平越权防护）。

    任意已登录用户不得读改他人托管仓的开关；与 default-scene 等同类端点同口径。
    ``write_capability`` 非空 = 该端点是写动作（开关落库）：只读可见（组织成员）不足以
    放行，再走仓库写闸门（Issue #6981）。
    """
    from src.api.deps import check_repo_access, check_repo_write_access
    check_repo_access(user, repo_key)
    if write_capability:
        check_repo_write_access(user, repo_key, write_capability)


class IssueClosedAutocloseBody(BaseModel):
    """Issue #6020：源 Issue 关闭自动收口开关。

    ``scene_id`` 非空 = 写场景级开关；为空 = 写仓库级开关。默认关闭。
    """
    enabled: bool = False
    scene_id: str = ""


@router.get("/{owner}/{repo}/issue-closed-autoclose",
            operation_id="repos_issue_closed_autoclose_get",
            summary="Get issue-closed autoclose switch",
            description="Reads the repo/scene level optional switch controlling whether a requirement card is auto-cancelled when its source Issue is closed (default off).")
def get_issue_closed_autoclose(owner: str, repo: str,
                               provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                               scene_id: str = Query("", description="场景级开关的场景 ID（可空=只看仓库级）"),
                               user: dict = Depends(require_no_session_token)):
    from src.domains.runtime import meta_switch
    from src.domains.runtime.issue_closed_autoclose import _SWITCH_PREFIX as _prefix
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)
    _require_repo_access(user, repo_key)
    # 自动收口默认关闭：生效值与 issue_closed_autoclose.is_enabled 同口径。
    return meta_switch.snapshot(_prefix, repo_key, scene_id, default=False)


@router.put("/{owner}/{repo}/issue-closed-autoclose",
            operation_id="repos_issue_closed_autoclose_set",
            summary="Set issue-closed autoclose switch",
            description="Sets the repo-level (scene_id empty) or scene-level (scene_id given) optional switch; default off preserves existing behavior.")
@audited
def set_issue_closed_autoclose(owner: str, repo: str, body: IssueClosedAutocloseBody,
                               provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                               user: dict = Depends(require_no_session_token)):
    from src.domains.runtime import meta_switch
    from src.domains.runtime.issue_closed_autoclose import _SWITCH_PREFIX as _prefix
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)
    _require_repo_access(user, repo_key, "repo.settings.write")
    try:
        out = meta_switch.save(_prefix, repo_key, body.scene_id, body.enabled, "自动收口")
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    log_audit(
        "repos_issue_closed_autoclose_set",
        user_id=user.get("id", 0),
        operator_id=user.get("id", 0),
        detail={"repo_key": repo_key, "scene_id": out.get("scene_id", ""),
                "enabled": out["enabled"]},
    )
    return out


class SreMergeExemptBody(BaseModel):
    """合入后 sre 关闭态豁免开关：``scene_id`` 非空写场景级，为空写仓库级。默认开启。"""
    enabled: bool = True
    scene_id: str = ""


@router.get("/{owner}/{repo}/sre-merge-exempt",
            operation_id="repos_sre_merge_exempt_get",
            summary="Get sre merge-exempt switch",
            description="Reads the repo/scene level switch for allowing sre to start from a merge event even when the linked Issue is already closed (default on).")
def get_sre_merge_exempt(owner: str, repo: str,
                         provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                         scene_id: str = Query("", description="场景级开关的场景 ID（可空=只看仓库级）"),
                         user: dict = Depends(require_no_session_token)):
    from src.domains.runtime import meta_switch
    from src.domains.runtime.sre_merge_exempt import SWITCH_PREFIX as _prefix
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)
    _require_repo_access(user, repo_key)
    return meta_switch.snapshot(_prefix, repo_key, scene_id, default=True)


@router.put("/{owner}/{repo}/sre-merge-exempt",
            operation_id="repos_sre_merge_exempt_set",
            summary="Set sre merge-exempt switch",
            description="Sets the repo-level (scene_id empty) or scene-level (scene_id given) switch; default on keeps the exemption active, off restores the closed-issue gate for that repo or scene.")
@audited
def set_sre_merge_exempt(owner: str, repo: str, body: SreMergeExemptBody,
                         provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                         user: dict = Depends(require_no_session_token)):
    from src.domains.runtime import meta_switch
    from src.domains.runtime.sre_merge_exempt import SWITCH_PREFIX as _prefix
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)
    _require_repo_access(user, repo_key, "repo.settings.write")
    try:
        out = meta_switch.save(_prefix, repo_key, body.scene_id, body.enabled, "sre 豁免")
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    log_audit(
        "repos_sre_merge_exempt_set",
        user_id=user.get("id", 0),
        operator_id=user.get("id", 0),
        detail={"repo_key": repo_key, "scene_id": out.get("scene_id", ""),
                "enabled": out["enabled"]},
    )
    return out


class SetDefaultSceneBody(BaseModel):
    """scene_id 为空串 = 清空默认场景（回到智能推荐）。"""
    scene_id: str = ""


@router.put("/{owner}/{repo}/default-scene", operation_id="repos_default_scene_set",
            summary="Set repo default scene",
            description=("Binds the repository default pipeline scene (managed_repos.dev_scene): new issues "
                         "without an explicit scene_id use it. scene_id must be a scene under this repo "
                         "(market apply creates one) or '' to clear. Read back after write; returns dev_scene."))
@audited
def set_default_scene(owner: str, repo: str, body: SetDefaultSceneBody,
                      user: dict = Depends(require_no_session_token)):
    """把仓库默认场景（managed_repos.dev_scene）设为指定场景副本（grape-kit 测试报告 P3/P5）。

    此前没有任何通用端点能改 dev_scene：模板建仓/组织供给/悬空清理会写它，
    但「应用市场场景」（只创建副本）和「scenes/apply」（只写节点技能+引擎绑定）
    都不写。结果 WebUI 与各宿主工具都只能靠猜——应用了场景，新单却仍走旧场景。
    语义定死三条：
    1. 只接受本仓库内已存在的场景副本（scene_exists_in_repo），否则 404 并列可用 id；
       空串 = 清空（回落智能推荐），与 set_repo_scene 的幂等语义一致。
    2. 写后回读校验，返回真实 dev_scene（不信接口回执）。
    3. 只影响「新建 issue 的默认场景」，不改已存在 issue 的 scene_id 快照。
    """
    from src.domains.mgmt.user.db import set_repo_scene, get_repo_scene
    from src.domains.mgmt.pipeline_config import scene_exists_in_repo, get_scenes
    # QA round-7 F1（A9）：仓库级写端点必须做仓库访问鉴权（水平越权防护）——
    # 任意已登录用户不得改他人托管仓的默认场景。复用 deps.check_repo_access。
    from src.api.deps import check_repo_write_access
    from src.kernel.repo_key import to_repo_key as _rk_for_access
    check_repo_write_access(user, _rk_for_access(f"{owner}/{repo}"), "repo.settings.write")

    repo_key = _resolve_scene_recommend_repo_key(owner, repo)
    sid = (body.scene_id or "").strip()
    if sid and not scene_exists_in_repo(sid, repo_key):
        try:
            _valid = [s.get("id", "") for s in get_scenes(repo_key=repo_key)]
        except Exception:
            _valid = []
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": (f"场景 '{sid}' 不在仓库 {owner}/{repo} 下。先应用市场场景（会创建仓库副本），"
                        f"再把它设为默认；数字 market id 不能直接当 scene_id 用。"),
            "scene_ids": _valid,
        })

    set_repo_scene(repo_key, sid)
    readback = get_repo_scene(repo_key) or ""
    if readback != sid:
        raise HTTPException(status_code=500, detail={
            "code": 500,
            "message": f"默认场景写入未生效（期望 '{sid}'，回读 '{readback}'）——请查 managed_repos 行是否存在",
            "repo_key": repo_key, "dev_scene": readback,
        })
    log_audit(
        "repo_default_scene_set",
        user_id=user.get("id", 0),
        operator_id=user.get("id", 0),
        detail={"repo_key": repo_key, "scene_id": sid, "dev_scene": readback},
    )
    return {
        "message": (f"仓库默认场景已设为 '{readback}'" if readback
                    else "仓库默认场景已清空（新建 issue 回落智能推荐）"),
        "repo_key": repo_key,
        "dev_scene": readback,
        "scope_note": "只影响后续新建且未显式选场景的 issue；已存在的 issue 保留其 scene_id 快照",
    }


# ===================== git 传输支撑（方案③，grape 平台私有能力）=====================
# git-credential / workspace 是 grape 自身能力（非 gitcode/github/gitlab 平台原生），
# 故置于 /api/repos（grape 平台业务）而非 /api/git-repo（平台透传）。

# git 传输可用平台 = 在册平台卡目录（2026-11-12 卡驱动；此前硬编码 {"gitcode","github"}
# 导致 gitee/gitlab 仓的 agent 会话一律 403「Git provider 未接入」，换不到 git 凭据）。
_GITCODE_API_BASE = "https://gitcode.com/api/v5"
_GITHUB_API_BASE = "https://api.github.com"


def _transport_providers() -> frozenset:
    return frozenset(_repo_listable_providers())


def _provider_display(provider: str) -> str:
    """平台展示名（卡 name；无卡回退 provider key）。"""
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(provider)
    return ((card.name if card and card.name else "") or provider or "").strip()


def _provider_from_path(path: str) -> str:
    """从 /api/repos/{owner}/{repo}/... 请求路径解析目标仓 repo_key 前缀 provider。

    Issue #466 断点一：跨平台联合开发（GitHub 主仓 + GitCode 关联仓）下，会话 token
    的 repo_key 按主仓签发；关联仓换券请求须按路径中目标仓前缀（gitcode:/github:）
    解析 provider，否则把 ghp_ token 发给 gitcode.com。仅识别已接入前缀（小写归一），
    未知前缀（如 gitlab:）返回空由调用方回退。
    """
    for seg in str(path or "").split("/"):
        if not seg:
            continue
        low = seg.lower()
        for p in _transport_providers():
            if low.startswith(f"{p}:"):
                return p
    return ""


def _repo_provider(request: Request, user: dict = Depends(get_current_user_or_api_key)) -> str:
    """Git provider（gitcode/github）。

    优先按请求路径目标仓 repo_key 前缀解析（Issue #466 跨平台关联仓换券）；
    路径无前缀时回退认证 token 的 repo_key 前缀（会话主仓，见
    git-repo-provider-from-token-design.md），保持同平台/无前缀调用向后兼容。
    """
    from src.kernel.repo_key import parse_repo_key
    _path_provider = _provider_from_path(request.url.path)
    p = _path_provider \
        or parse_repo_key(user.get("repo_key") or "")[0] or "gitcode"
    if not _path_provider and has_capability(user, CRITERIA_REPO_WRITE):
        # Issue #5980：用户级 API Key 没有会话 repo_key 可回退平台，判据仓名单是
        # provider 的唯一来源（`github:o/r` 的判据仓不能被默认 gitcode 吞掉）。
        from src.kernel.criteria_repo import providers_for_bare_repo
        _bare = _bare_owner_repo_from_path(request.url.path)
        _cr_p_s = providers_for_bare_repo(_bare)
        if len(_cr_p_s) > 1:
            # QA Required（#5980 复审）：同名 owner/repo 在多个平台登记时**不猜**。
            # 此前歧义返回空串被当成「无覆盖」→ 回落 gitcode：若名单恰含 gitcode:o/r，
            # 白名单照样命中，于是把 gitcode PAT 下发/注入到 github 远端。必须显式拒绝，
            # 由调用方补 provider: 前缀。
            from src.kernel.credential_errors import CredentialErrorCode, credential_error_detail
            _detail = credential_error_detail(
                CredentialErrorCode.CRITERIA_REPO_PROVIDER_AMBIGUOUS.value)
            _detail.update({"repo": _bare, "providers": list(_cr_p_s)})
            log.warning("criteria_repo_provider_ambiguous", extra={
                "event": "criteria_repo_provider_ambiguous",
                "repo": _bare,
                "providers": list(_cr_p_s),
                "auth_type": user.get("auth_type", ""),
                "user_id": str(user.get("id") or ""),
            })
            raise HTTPException(status_code=int(_detail["code"]), detail=_detail)
        if _cr_p_s:
            p = _cr_p_s[0]
    if p not in _transport_providers():
        raise HTTPException(status_code=403, detail={"code": 403, "message": f"Git provider 未接入: {p}"})
    return p


def _strip_provider_prefix(owner: str) -> str:
    """剥离 owner 段的 provider 前缀（gitcode:/github:），供 URL/workspace 拼接。

    Issue #466：带前缀路径（/api/repos/gitcode:owner/repo/...）的 owner path 段
    含前缀；token 解析需要带前缀 repo_key（幂等），但 clone_url / workspace
    路径须用裸 owner/repo。未知前缀原样返回。
    """
    s = str(owner or "")
    low = s.lower()
    for p in _transport_providers():
        if low.startswith(f"{p}:"):
            return s[len(p) + 1:]
    return s


def _issue_implementation_repo_key(user: dict) -> str:
    """Issue 声明的实现仓库（Issue #4996），失败返回空且不放宽授权。"""
    try:
        session_key = str(user.get("session_key") or "").strip()
        if session_key.startswith("takeover:"):
            session_key = session_key[len("takeover:"):]
        if not session_key:
            return ""
        from src.domains.runtime import public as _rt_public
        row = _rt_public.task_issue_repo(session_key)
        if not row:
            return ""
        issue_id = str(row[0] or "")
        repo_key = str(row[1] or "")
        # CS2-01：只读 carried_context 这一列（具名查询），不用 card[10] 位置索引。
        card = _rt_public.read_one_any("issue_carried_context_row", (repo_key, issue_id.lstrip("#")))
        if not card or not card[0]:
            return ""
        from src.kernel.carried_repo import parse_implementation_repo
        return str(parse_implementation_repo(card[0]).get("repo_key") or "")
    except Exception as e:
        log.debug(f"issue implementation repo resolve skipped: {e}")
        return ""


def _session_scene_linked_repo_keys(user: dict, carried: str = "") -> dict:
    """会话的换券授权集合：``{repo_key: 来源}``（Issue #4393/#6471/#6853）。

    链路：session_key → agent_tasks(issue_id, repo_key) → issue 绑定场景 →
    devops_pipeline_scene.linked_repos（独立列优先，advanced_options 回退）+ 场景
    声明的目标实现仓（``target_repo`` / role=target 的 linked_repos，Issue #6101）
    + Issue 上下文声明的目标内容仓（A2A carried_context / Issue 正文，Issue #6853）。
    值是该成员进入集合的来源，随签发日志与 403 诊断下发，供审计追溯。

    容错口径：解析失败的放宽面仅限任务行的 Issue 归属仓——无会话/无任务行返回空集合
    （换券按原「仅本仓」作用域拒绝）；有任务行即纳入其 ``repo_key``，``scene_id`` 缺失
    或场景仓库读取异常时仍保留该归属仓，绝不因场景解析失败而丢弃它。takeover 会话 key
    带 `takeover:` 前缀，先剥离再查任务。``scene_id`` 缺失时不解析场景/上下文目标仓
    （无场景即无其来源），避免认证热路径为无关会话同步读 Issue 正文。
    """
    try:
        session_key = str(user.get("session_key") or "").strip()
        if session_key.startswith("takeover:"):
            session_key = session_key[len("takeover:"):]
        if not session_key:
            return {}
        from src.domains.runtime import public as _rt_public
        row = _rt_public.task_issue_repo(session_key)
        if not row:
            return {}
        issue_id = str(row[0] or "")
        repo_key = str(user.get("repo_key") or row[1] or "")
        if not repo_key:
            return {}
        from src.kernel.repo_key import to_repo_key
        members: dict[str, str] = {}
        # Issue #6471：任务行的 repo_key 是 Issue 实际归属仓（跨仓实现时会话仓 ≠ 归属仓）。
        # 归属仓必须可换券，否则 agent 只能在会话仓开工、目标仓仅 patch 降级。
        _task_repo = str(row[1] or "").strip()
        if _task_repo:
            members.setdefault(to_repo_key(_task_repo), "task_repo")
        from src.api.session_store import resolve_scene_id
        scene_id = resolve_scene_id(repo_key, issue_id)
        # 无场景即无场景关联仓、也无场景内 Issue 目标仓的来源，且换券是认证热路径：
        # 直接返回任务归属仓，避免对无关会话做同步正文网络读（目标仓解析只在场景内
        # 未显式声明时才回退正文）。读取失败另有短 TTL 负缓存，热路径不重复付费。
        if not scene_id:
            return members
        from src.domains.mgmt import public as _mgmt_public
        scene_row = _mgmt_public.scene_linked_repos_any(scene_id, repo_key)
        if scene_row:
            import json as _json
            raw = scene_row[0]
            if not raw and len(scene_row) > 1 and scene_row[1]:
                try:
                    raw = (_json.loads(scene_row[1]) or {}).get("linked_repos") or "[]"
                except Exception:
                    raw = "[]"
            try:
                items = _json.loads(raw) if isinstance(raw, str) else (raw or [])
            except Exception:
                items = []
            for item in items or []:
                rk = (item.get("repo_key") if isinstance(item, dict) else item) or ""
                rk = str(rk).strip()
                if rk:
                    members.setdefault(to_repo_key(rk), "scene_linked_repos")
        # Issue #6471/#6853：场景目标仓与 Issue 声明目标仓也在换券授权面内。跨仓任务
        # （target_repo ≠ 会话仓）需要目标仓换券才能 clone/push，否则恒 403「仓库作用域
        # 不匹配」、只能只读。目标仓与 linked 一样受限：仅按本仓凭据写。carried_context
        # 优先于正文声明，故随目标仓解析一并传入。
        _carried = str(carried or "").strip() or _issue_implementation_repo_key(user)
        _target = _rt_public.resolve_target_repo_any(
            repo_key, issue_id, scene_id,
            carried={"repo_key": _carried} if _carried else None) or {}
        _trk = str(_target.get("repo_key") or "").strip()
        if _trk:
            members.setdefault(
                to_repo_key(_trk), str(_target.get("source") or "scene_target_repo"))
        return members
    except Exception as e:
        log.debug(f"scene linked repos resolve skipped: {e}")
        return {}
def _bare_owner_repo_from_path(path: str) -> str:
    """从 `/api/repos/{owner}/{repo}/...` 取 `owner/repo`（去掉 provider 前缀）。

    Issue #5980：用户级 API Key 无会话 repo_key，目标仓身份只存在于请求路径；
    判据仓名单反解 provider 需要裸 owner/repo 做匹配。
    """
    segs = [s for s in str(path or "").split("/") if s]
    try:
        i = segs.index("repos")
    except ValueError:
        return ""
    rest = segs[i + 1:]
    if len(rest) < 2:
        return ""
    return f"{_strip_provider_prefix(rest[0])}/{rest[1]}"


GIT_CREDENTIAL_ERROR_CODE = "GIT_CREDENTIAL_UNAVAILABLE"
GIT_CREDENTIAL_RETRY_AFTER_S = 15

# 凭据解析失败阶段：三个分支各自独立，供 CLI/运维区分故障来源（Issue #1063）
_GIT_CREDENTIAL_STAGE_BOT = "bot_token_lookup"
_GIT_CREDENTIAL_STAGE_USER = "user_token_lookup"
_GIT_CREDENTIAL_STAGE_UNEXPECTED = "credential_resolve"


def _takeover_session_status(task_id: str) -> str | None:
    """接管会话的最近状态（走 runtime owner 原语，任意拓扑；Issue #3620）。

    与 `src/api/git_repo_api._tk_session_status` 同一事实源：表 `takeover_sessions`
    归运行域，mgmt 侧不持该表 SQL，只保留「active 才放行」的状态机判定。
    """
    from src.domains.runtime import public as _rt_public
    return _rt_public.takeover_session_status_any(task_id)


def _ensure_takeover_repo_scope(user: dict, repo_key: str) -> None:
    """tko_ 仓级严格校验（Issue #3620）。

    - repo_key 必须存在且与本次请求目标仓严格相等（跨仓 / 未绑定仓库一律 403）；
    - 接管会话必须仍 active：finish/abort 会吊销 token，这里按 DB 二次校验。
    口径与 `git_repo_api._repo_token` 的 takeover 分支一致，避免两处端点判定脱节。
    """
    from src.kernel.repo_key import to_repo_key
    # tko_ 签发侧统一带 provider 前缀；此处再做一次幂等归一，避免兼容期无前缀
    # 存量 token 被误判跨仓（to_repo_key 已带前缀则原值返回）。
    tk_repo = to_repo_key(str(user.get("repo_key") or ""))
    if not tk_repo:
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "该接管 token 未绑定仓库，不能获取仓库凭据"})
    if tk_repo != repo_key:
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": f"该接管 token 仅限其任务仓库（{tk_repo}），不能操作 {repo_key}",
        })
    try:
        task_id = str(user.get("session_key") or "").replace("takeover:", "")
        if _takeover_session_status(task_id) != "active":
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "接管会话已结束，仓库操作被拒绝"})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": f"接管会话校验失败：{e}"})


def _criteria_repo_platform_token(owner: str, repo: str, user: dict, provider: str,
                                  rk: str, with_source: bool = False):
    """受控判据仓的 git 写凭据（Issue #5980；用户级 API Key 专用）。

    与传统 repo 会话换券的区别（不要合并，也不要绕过）：

    1. 判定单一源 = `auth_caps.criteria_repo_write_denial`（能力位 + 白名单，fail-closed）；
    2. 下发的是**该用户自己绑定的平台 PAT**，不是仓库 bot token —— 判据仓不在任务仓域内，
       用 bot 代签会把「用户意图写判据」变成「机器身份写」，审计与署名都失真；
    3. 失败一律 `credential_error_detail()` 稳定 error_code + 可行动文案，
       调用方（CLI）据此显式失败，不再回落无凭据 native git。
    """
    from src.api.auth_caps import criteria_repo_write_denial
    from src.kernel.credential_errors import CredentialErrorCode, credential_error_detail
    from src.kernel.user_ids import has_user_id

    _display = _provider_display(provider)
    _denial = criteria_repo_write_denial(user, rk)
    if _denial:
        _detail = credential_error_detail(_denial, _display)
        _detail.update({
            "capability": "criteria_repo_write",
            "auth_type": user.get("auth_type", ""),
            "repo_key": rk,
        })
        log.warning("criteria_repo_git_write_denied", extra={
            "event": "criteria_repo_git_write_denied",
            "provider": provider,
            "repo_key": rk,
            "auth_type": user.get("auth_type", ""),
            "user_id": str(user.get("id") or ""),
            "error_code": _denial,
        })
        raise HTTPException(status_code=int(_detail["code"]), detail=_detail)

    username = user.get("username") or ""
    uid = user.get("id") or 0
    if not username and has_user_id(uid):
        try:
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
            username = (get_grape_account_by_id(str(uid)) or {}).get("username", "")
        except Exception as _e:  # noqa: BLE001 - 账号读取失败按「无用户 PAT」处理
            log.debug(f"criteria repo username lookup failed: {_e}")
    try:
        from src.api.deps import get_user_token_for as _get_user_token_for
        token = _get_user_token_for(username, user_id=str(uid), provider=provider) or ""
    except Exception as e:
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "CREDENTIAL_RESOLVE_FAILED",
            "stage": _GIT_CREDENTIAL_STAGE_USER,
            "message": f"{_display} 用户凭据解析失败（{type(e).__name__}）",
        })
    if not token:
        _detail = credential_error_detail(
            CredentialErrorCode.CRITERIA_REPO_USER_PAT_MISSING.value, _display)
        _detail["repo_key"] = rk
        raise HTTPException(status_code=int(_detail["code"]), detail=_detail)

    # 审计：长期凭据进入判据仓写通道必须留痕（Spec「名单 + 审计」）。
    log.warning("criteria_repo_git_write", extra={
        "event": "criteria_repo_git_write",
        "provider": provider,
        "repo_key": rk,
        "auth_type": user.get("auth_type", ""),
        "user_id": str(uid),
    })
    if with_source:
        # `_tok_source != "bot"` → 端点不会套用 bot 失效记忆/主动探测（正确：这是用户 PAT）。
        return token, "criteria_user"
    return token


def _repo_platform_token(owner: str, repo: str, user: dict, provider: str = "gitcode",
                         with_source: bool = False):
    """平台 token 解析（repo 域会话凭据 tk_/tko_；受控判据仓走 API Key 白名单通道）。

    身份判定由能力位 `repo_session` 驱动（`src/api/auth_caps.CAPABILITIES`）：
    worker 会话（tk_）与接管会话（tko_）均为 True，API Key / JWT / internal 为 False。
    API Key 不再一律 403：无 `repo_session` 时交给 `_criteria_repo_platform_token`
    （能力位 `criteria_repo_write` + `GRAPE_CRITERIA_REPOS` 白名单，Issue #5980）。
    Issue #3620：tko_ 额外做 repo_key 仓级严格校验 + 接管会话 active 校验。
    chat agent → 用户 token；devops 事件 agent → 仓库 bot token；一种缺失交叉回退；
    均缺失且无解析异常 → 424（配置问题），链上异常 → 502（服务端故障）。
    Issue #1063：分别记录 bot 读取异常 / user 刷新异常 / 两者均空，失败响应带 stage 与错误码。
    """
    from src.api.auth_caps import REPO_SESSION, has_capability
    from src.kernel.repo_key import to_repo_key

    # Issue #466: owner 段可带 provider 前缀（跨平台关联仓换券）；to_repo_key 幂等，
    # 禁止再手工拼前缀，否则会得到双前缀导致 managed_repos 精确匹配不到 → 502。
    rk = to_repo_key(f"{owner}/{repo}", provider=provider)
    if not has_capability(user, REPO_SESSION):
        # Issue #5980：受控判据仓写通道（用户级 API Key，白名单 + 审计）。不在名单 /
        # 凭据类型无能力位 → 稳定 error_code，不回落无凭据执行。
        return _criteria_repo_platform_token(owner, repo, user, provider, rk, with_source)
    from src.domains.mgmt.user.repo_manager import repo_token_getters
    # QA C2（2026-11-13）：has_user_id 在 base 就只有使用没有 import（既有缺陷），
    # 本批把 outlet 从 else 分支扩散到 _getters 主路径 → NameError 被 except 吞成
    # 空 token（用户凭据解析全线失效）。这里显式绑定。
    from src.kernel.user_ids import has_user_id
    # Issue #5407：仓库改名后 managed_repos 会迁到新键，旧 URL 换券必须能回落到新键，
    # 否则 `grape git push` 对新旧 URL 行为不一致（旧名 424、新名 200）。
    # 只作用于**凭据查找**：作用域/接管仓级校验仍用调用方原始键，避免越权面变化。
    _rk_rename_fallback = ""
    try:
        from src.kernel.repo_rename import canonical_repo_key as _canonical_repo_key

        _rk_rename_fallback = _canonical_repo_key(rk)
    except Exception as _cr_err:  # noqa: BLE001 - 映射不可用即无回落（零回归）
        log.debug(f"git_credential rename fallback skipped: {_cr_err}")
    if is_takeover_session(user):
        # Issue #3620 复审（2026-11-23）：tko_ 仓级严格校验必须先于场景策略判定——
        # 同是拒绝也由更具体的仓级口径出「仅限其任务仓库」消息，此前被前置场景
        # 策略遮蔽（交叉仓/换平台返回通用「仓库作用域不匹配/平台不匹配」），2 条
        # #3620 用例红。语义不变：校验内容与顺序仅在 takeover 分支内前移。
        _ensure_takeover_repo_scope(user, rk)
    # 作用域判定统一收敛到场景策略（src/kernel/scene_policy.py，2026-11-22）：
    # 场景 = GIT_CREDENTIAL（repo_bound + 同平台；`chat:<uid>`/空作用域直接拒绝并给
    # SESSION_NOT_REPO_BOUND，提示调用方先绑仓）。策略表是唯一真源，调用点只声明场景。
    from src.kernel.repo_key import to_repo_key as _trk
    from src.kernel.scene_policy import Scene as _Scene, decide as _decide_scene

    _target_rk = _trk(f"{provider}:{_strip_provider_prefix(owner)}/{repo}")
    # Issue #4393/#4996/#6853：换券授权 = 本仓 ∪ 场景 linked_repos ∪ 场景目标仓 ∪
    # Issue 上下文声明的实现仓（takeover 会话已做仓级严格校验，这里只对 worker
    # 会话生效）。集合成员带来源，随签发日志与 403 诊断下发，供审计追溯。
    _linked_repo_keys: set = set()
    _scope_members: dict = {}
    _implementation_repo = ""
    if user.get("auth_type") != "takeover":
        _implementation_repo = _issue_implementation_repo_key(user)
        _scope_members = dict(
            _session_scene_linked_repo_keys(user) or {})
        _linked_repo_keys = set(_scope_members)
        if _implementation_repo:
            _implementation_repo = _trk(_implementation_repo)
            _scope_members.setdefault(_implementation_repo, "carried_context")
            _linked_repo_keys.add(_implementation_repo)
    _session_repo_key = str(user.get("repo_key") or "").strip()
    _scope = _decide_scene(_Scene.GIT_CREDENTIAL, user.get("repo_key") or "", _target_rk,
                           target_provider=provider, linked_repos=sorted(_linked_repo_keys))
    _scope_audit = [{"repo_key": k, "source": v}
                    for k, v in sorted(_scope_members.items())]
    _issued_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if not _scope.ok:
        _authorized_scope = "linked_repos" if _linked_repo_keys else "repo_bound"
        log.warning("git_credential_scope_denied", extra={
            "event": "git_credential_scope_denied",
            "target_repo_key": _target_rk,
            "session_repo_key": _session_repo_key,
            "error_code": _scope.code,
            "scope_members": _scope_audit,
            "issued_at": _issued_at,
        })
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": _scope.code,
            "target_repo_key": _target_rk,
            "session_repo_key": _session_repo_key,
            "authorized_scope": _authorized_scope,
            "missing": list(_scope.missing or ()),
            "scope_members": _scope_audit,
            "issued_at": _issued_at,
            "message": f"无权使用该仓库的 git 凭据（{_scope.message}）"})
    log.info("git_credential_scope_granted", extra={
        "event": "git_credential_scope_granted",
        "target_repo_key": _target_rk,
        "session_repo_key": _session_repo_key,
        "scope_members": _scope_audit,
        "issued_at": _issued_at,
    })
    _start = time.monotonic()

    def _fail(stage: str, exc: Exception):
        return "", stage, exc

    _getters = repo_token_getters(provider)
    # 内部契约：_bot()/_user() 必须返回 (token, stage, exc) —— 下面按 3 元组解包。
    # B7 曾把这两个函数写成裸字符串，端点每次调用都会 ValueError（500）；
    # 2026-11-13 附带的用例 test_repo_token_getters_provider_keyed 现在锁住该契约。
    if _getters:
        # 存量直读器（按 provider 登记：GitHub / GitCode 的存量四级 fallback）
        _rk = (to_repo_key(f"{owner}/{repo}", provider=provider)
               if _getters.get("use_provider_key") else to_repo_key(f"{owner}/{repo}"))

        def _bot():
            try:
                import importlib
                _mod, _fn = _getters["bot"]
                _getter = getattr(importlib.import_module(_mod), _fn)
                _t = _getter(repo_key=_rk) or ""
                if not _t and _rk_rename_fallback:
                    # Issue #5407：旧名键下已无凭据（改名迁移）→ 回落规范名一次
                    _t = _getter(repo_key=_rk_rename_fallback) or ""
                return _t, "", None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_BOT, e)

        def _user(**_kw):
            """存量平台的用户档：**devops 先归属者，再会话用户**。

            2026-11-21 P0 修复：此前这里只看会话身份，而 devops 任务的会话是仓库
            身份（`agent_tasks.user_id=0`）→ `_getter("", user_id=0)` 恒空，于是
            gitcode/github 的 path-B 仓（bot 档被 db 层守卫按设计挡掉）整条链断，
            表现为 git-credential 502/424。owner 回落是 path-B 的原始语义（R2.1），
            gitee/gitlab 的 generic 分支早就这么做，这里补齐。
            chat 分支不走 owner（否则非 owner 会话会拿 owner 的 PAT → 权限放大）。
            """
            try:
                import importlib
                _mod, _fn = _getters["user"]
                _getter = getattr(importlib.import_module(_mod), _fn)
                if user.get("agent_type") != "chat":
                    from src.domains.mgmt.user.db import get_host_user_id, get_host_vcs_username
                    try:
                        _huid = str(get_host_user_id(_rk) or "")
                    except Exception:
                        _huid = ""
                    if _huid and _huid != "0":
                        _huser = get_host_vcs_username(_rk) or ""
                        if not _huser:
                            # OAuth 档按 username 匹配；空 username 取不到，回落 owner 段
                            _huser = (_rk.split(":", 1)[-1].split("/") or [""])[0]
                        _t = _getter(_huser, user_id=_huid) or ""
                        if _t:
                            return _t, "owner_user", None
                uid = user.get("id") or 0
                username = user.get("username") or ""
                if not username and has_user_id(uid):
                    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
                    username = (get_grape_account_by_id(uid) or {}).get("username", "")
                _t = _getter(username, user_id=uid) or ""
                return _t, ("session_user" if _t else ""), None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_USER, e)
    else:
        # 其余在册平台（gitee/gitlab…）：仓库级 bot token 与用户 token 都由
        # **同一个执行凭据选择器**回答（`TokenResolver.resolve_exec_token`），零平台分支。
        #
        # ── Issue #3713：这里曾自己直读 rc 行并做三段判定（empty/undecryptable/expired），
        # 与策略链是两套实现 → 同一份 rc 行两条链给出两种答案：
        #   换券链看得见 rc 行（守卫之外直读），建树链的 RepoBotToken._fetch 在 rc 读取
        #   之前就按 path-B 返回空 → 私有 path-B 仓换券 200 / 建树 token 空 / refs=0。
        # 现在三段判定只存在于选择器里（链首 `ExplicitRepoBotToken`），本路由只做渲染：
        #   stage == "" → 用返回的 token；stage ∈ CREDENTIAL_STAGES → 424 + code + stage。
        # bypass_path_b 仍然一行都不许出现：它会同时解锁 RepoBot 与 GlobalBot 两级，
        # 把「仓库无 bot、平台有全局 bot」的 path-B 私仓推到全局 bot 身份上（403 且难查）。
        def _bot():
            try:
                from src.kernel.token_resolver import TokenResolver
                from src.domains.mgmt.vcs import create_provider
                _sel = TokenResolver(create_provider(provider)).resolve_exec_token(rk)
                if not (_sel.token or "") and _rk_rename_fallback:
                    # Issue #5407：改名后旧名键下已无凭据 → 回落规范名一次
                    _sel = TokenResolver(create_provider(provider)).resolve_exec_token(
                        _rk_rename_fallback)
                return _sel.token, (_sel.stage or ""), None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_BOT, e)

        def _owner_user():
            """仓库归属者（host_user_id）的凭据。"""
            try:
                from src.api.deps import get_user_token_for
                from src.domains.mgmt.user.db import get_host_user_id, get_host_vcs_username
                _huid = str(get_host_user_id(rk) or "").strip()
                if not _huid or _huid in ("0", "None"):
                    return "", "", None
                _huser = get_host_vcs_username(rk) or ""
                if not _huser:
                    # host_vcs_username 可能为空（本环境实测为空）：PAT 档按 user_id 命中，
                    # 但 OAuth 档按 username 匹配 —— 回落仓库 owner 段，避免 OAuth-only 取不到。
                    from src.kernel.repo_key import parse_repo_key
                    _huser = (parse_repo_key(rk)[1:2] or [""])[0] or ""
                _t = get_user_token_for(_huser, user_id=_huid, provider=provider) or ""
                return _t, ("owner_user" if _t else ""), None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_USER, e)

        def _session_user():
            """当前会话用户的凭据。"""
            try:
                from src.api.deps import get_user_token_for
                username = user.get("username") or ""
                uid = user.get("id") or 0
                if not username and has_user_id(uid):
                    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
                    username = (get_grape_account_by_id(uid) or {}).get("username", "")
                _t = get_user_token_for(username, user_id=str(uid), provider=provider) or ""
                return _t, ("session_user" if _t else ""), None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_USER, e)

        def _user(chat_first: bool = False):
            """用户档组合。

            chat_first=True（chat / Web 会话）：**只取会话用户** —— 聊天里操作仓库的
              身份必须是发起人。此前第二档回落到归属者（`_owner_user`），非 owner 的
              chat 会话在自己没有凭据时就会拿到 owner 的 PAT，等于代签 + 权限放大
              （QA A9，2026-11-21）。现在取不到就走外层：bot → 424 可判定码。
            chat_first=False（devops 事件）：归属者优先 —— 路径 B 的原始语义。
            """
            if chat_first:
                return _session_user()
            tok, st, ex = _owner_user()
            if tok:
                return tok, st, ex
            tok2, st2, ex2 = _session_user()
            return tok2, st2, (ex2 or ex)

    def _raise_explicit_bot_unusable(stage: str):
        """渲染选择器给的分类（Issue #3713：分类统一、措辞在本面）。

        只在 `exc is None` 时调用——选择器**分类**（empty/undecryptable/expired）是
        「显式配的凭据不能用」，必须显式失败；而 `_bot()` 抛异常（读库/造 provider 失败）
        是另一回事，保持原语义：交给后面的 502 分支带 stage 上报（#1063）。
        """
        _why = ("密文无法解密（密钥不匹配或行被破坏）" if stage == "undecryptable"
                else "已标记过期" if stage == "expired"
                else "值为空或被撤销")
        raise HTTPException(status_code=424, detail={
            "code": "BOT_CREDENTIAL_INVALID",
            "stage": stage,
            "message": f"{_provider_display(provider)} 该仓库 bot 凭据不可用（{_why}），请轮换",
        })

    _tok_from = ""
    if user.get("agent_type") == "chat":
        tok, stage, exc = _user(chat_first=True)
        # Issue #6174 复审：透传选择器给出的细档位（session_user），不得压成粗档 ``user``
        # ——下游能力位读取按档位选用户 id（会话用户 vs 归属者），压平会误读他人能力位。
        _tok_from = stage or "user"
        if not tok:
            alt, alt_stage, alt_exc = _bot()
            tok = alt
            _tok_from = "bot" if alt else _tok_from
            if not tok and not stage:
                stage, exc = alt_stage, alt_exc
    else:
        tok, stage, exc = _bot()
        _tok_from = "bot" if tok else ""
        if not tok and stage and exc is None:
            # 选择器判定「显式 rc 行存在但不可用」→ 显式失败，不降级到用户身份
            # （机器身份与用户身份混一根链，审计与提交署名都会失真）。
            _raise_explicit_bot_unusable(stage)
        if not tok:
            alt, alt_stage, alt_exc = _user()
            tok = alt
            # Issue #6174 复审：owner_user / session_user 细档位必须透传（见 chat 分支）。
            _tok_from = (alt_stage or "user") if alt else _tok_from
            if not tok and not stage:
                stage, exc = alt_stage, alt_exc
    if not tok and stage and exc is None:
        # chat 面优先会话用户（QA A9：聊天里必须是发起人身份），但会话用户也没有时，
        # 「显式配的 rc 行不可用」比「未配置任何凭据」更准确——分类由选择器给。
        _raise_explicit_bot_unusable(stage)
    if tok:
        log.debug("git_credential_ok", extra={
            "event": "git_credential_ok",
            "provider": provider,
            "repo_key": rk,
            "auth_type": user.get("auth_type", ""),
            "agent_type": user.get("agent_type", ""),
            "token_stage": stage or "",
            "duration_ms": round((time.monotonic() - _start) * 1000),
        })
        if with_source:
            # Issue #3589：source 标识本次实际所用档位——bot 链（repo bot）或 user 链
            #（owner_user/session_user），供 git-credential 只对 bot 档套用失效记忆。
            _src = _tok_from or "user"
            return tok, _src
        return tok
    # 不再用 502 表达配置问题（2026-11-21）：全空且无异常 = 该仓没配任何凭据，
    # 这是可判定、可自助修复的状态；只有 stage/exc 记录了具体异常才是上游故障。
    if exc:
        raise HTTPException(status_code=502, detail={
            "code": 502,
            # Issue #4351 复审：符号码统一进 `error_code`，与 /api/git-repo 写失败回执
            # 同名同值（客户端只认这一个字段判档位）；`code` 保留各端既有形态。
            "error_code": "CREDENTIAL_RESOLVE_FAILED",
            "stage": stage or "",
            "message": f"{_provider_display(provider)} 仓库 token 解析失败（{type(exc).__name__}）",
        })
    if _scope.linked_repo:
        # Issue #4393：关联仓库在场景白名单内但未托管凭据——区分于「作用域不匹配」。
        raise HTTPException(status_code=424, detail={
            "code": "CREDENTIAL_NOT_CONFIGURED",
            "message": (f"{_provider_display(provider)} 授权仓库未托管 git 凭据（{rk} "
                        "在任务授权范围内，但无 bot、归属者或会话用户凭据），请先在平台托管该仓库凭据"),
        })
    raise HTTPException(status_code=424, detail={
        "code": "CREDENTIAL_NOT_CONFIGURED",
        # Issue #4351 复审：`error_code` 与 /api/git-repo 的 424 同值 —— 两个 424 端点
        # 的「同一个码」落在这个字段上（既有 `code` 断言保持不变）。
        "error_code": "CREDENTIAL_NOT_CONFIGURED",
        "message": (f"{_provider_display(provider)} 该仓库未配置任何可用凭据（无 bot，也无归属者/会话用户凭据）"
                    if not _scope.cross_repo else
                    f"{_provider_display(provider)} 授权仓库未托管 git 凭据（{rk} 在任务授权范围内）"),
    })


# ---- Issue #6174：workflow 写能力的换券面回执与 fail-fast -------------------
# 声明来源（枚举值，进回执不泄露任何凭据内容）：
#   repo_switch  = 仓库级 rc 开关 requires_workflow_write=true
#   task_header  = 任务级换券头 X-Grape-Requires-Workflow-Write=1
_WORKFLOW_REQ_HEADER = "x-grape-requires-workflow-write"
_WORKFLOW_TRUTHY = ("1", "true", "yes", "on")


def _workflow_write_required(repo_key: str, request=None) -> str:
    """本次换券是否声明「需要推送 workflow 文件」，返回声明来源（"" = 未声明）。"""
    try:
        from src.domains.mgmt.user.repo_manager import (
            repo_requires_workflow_write as _rrw,
        )
        if _rrw(repo_key):
            return "repo_switch"
    except Exception as _e:  # noqa: BLE001 - 读失败按未声明（默认关）处理
        log.debug(f"workflow requirement read failed {repo_key}: {_e}")
    try:
        raw = (request.headers.get(_WORKFLOW_REQ_HEADER) if request is not None else "") or ""
        if str(raw).strip().lower() in _WORKFLOW_TRUTHY:
            return "task_header"
    except Exception:  # noqa: BLE001 - 无请求上下文/无该头 → 未声明
        pass
    return ""


def _workflow_write_state(repo_key: str, provider: str, credential_source: str,
                          user_id: str = "") -> dict:
    """按本次换发的凭据档位读 workflow 写能力（三态）；读失败=未知，不阻断默认路径。

    ``user_id`` 仅 session_user 档透传到能力读取侧（读会话用户自己的能力位），
    避免归属者与会话用户不同档时 false-pass（#6174 复审）。
    """
    try:
        from src.domains.mgmt.user.repo_manager import (
            workflows_capability_for_credential as _wf_cap,
        )
        state = _wf_cap(repo_key, provider, credential_source, user_id=user_id) or {}
    except Exception as _e:  # noqa: BLE001 - 能力读取失败→未知
        log.debug(f"workflow capability read failed {repo_key}: {_e}")
        state = {}
    return {
        "capability": state.get("capability"),
        "source": state.get("source") or (credential_source or "unknown"),
        "capability_key": state.get("capability_key") or WORKFLOW_CAPABILITY_KEY,
    }


def _workflow_gate_on(provider: str) -> bool:
    """该平台的 workflow 文件写是否受凭据能力门禁（读平台卡，无平台名分支）。"""
    try:
        from src.domains.runtime.public import platform_gates_workflow_write
        return bool(platform_gates_workflow_write(provider))
    except Exception as _e:  # noqa: BLE001 - 读卡故障=不门禁（不误报阻断）
        log.debug(f"workflow gate read failed {provider}: {_e}")
        return False


def _workflow_gate_exchange(repo_key: str, provider: str, credential_source: str,
                            request=None, user_id: str = "") -> "tuple[str, dict, dict]":
    """门禁平台才读「需求 + 能力」并生成回执字段。

    未门禁平台（卡 workflows_write=True，如 gitcode/gitee）零额外读取、零新增回执字段
    ——与既有换券响应完全一致（零回归）；门禁平台返回
    ``(requirement, state, exchange_fields)``。
    """
    if not _workflow_gate_on(provider):
        return "", {"capability": None, "source": "not_gated",
                    "capability_key": WORKFLOW_CAPABILITY_KEY}, {}
    requirement = _workflow_write_required(repo_key, request)
    state = _workflow_write_state(repo_key, provider, credential_source, user_id=user_id)
    return requirement, state, _workflow_exchange_fields(state, requirement)


def _workflow_exchange_fields(state: dict, requirement: str) -> dict:
    """换券回执里的 workflow 能力四件（CLI 判定档位；旧 CLI 忽略即零回归）。"""
    return {
        "workflow_write": state.get("capability"),
        "workflow_write_source": state.get("source") or "unknown",
        "workflow_write_required": bool(requirement),
        "workflow_capability_key": state.get("capability_key") or WORKFLOW_CAPABILITY_KEY,
    }


@router.get("/{owner}/{repo}/git-credential", operation_id="repos_git_credential",
            summary="Git platform credential for CLI local git (TTL advisory by default; fresh proxy grant per call with one_shot)",
            description="Returns the credential the CLI injects into local git. Two modes, both described truthfully: "
                        "(1) default/direct — the upstream platform token itself; `expires_in` is an advisory client refresh hint "
                        "(600s), the upstream git host does NOT reject the value after expiry, so callers must re-issue before "
                        "the window instead of treating it as a server-enforced TTL, and the value is stable within a session; "
                        "(2) one_shot=true — a fresh random `gcred_` grant is issued on every call, valid only at "
                        "/api/git-proxy with a server-enforced TTL and repo binding; requires GRAPE_GIT_PROXY_BASE and the "
                        "caller must push/fetch against the returned clone_url (the upstream platform token is never exposed). "
                        "`one_shot` means 'fresh grant per call', NOT 'consumed on first use': a single grant stays valid for "
                        "the same repo for multiple git HTTP requests until its TTL expires (a push alone is info/refs + "
                        "receive-pack), and the grant is revoked immediately when its session/task reaches a terminal state. "
                        "tko_ takeover always returns GRAPE_GIT_PROXY_BASE + tko_ itself (never the upstream bot PAT). "
                        "Repo-session-only for platform tokens (tk_ worker / tko_ takeover); user API keys are accepted only for "
                        "criteria repos registered in GRAPE_CRITERIA_REPOS (Issue #5980), with stable error_code otherwise. "
                        "Issue #6331: resolution is cached per repo+identity (server-side session cache, TTL configurable); "
                        "refresh=true bypasses the cache and forces a fresh resolution. one_shot grants are never cached: "
                        "every one_shot call issues a fresh grant from the cached direct resolution.")
def get_repo_git_credential(owner: str, repo: str, user: dict = Depends(get_current_user_or_api_key),
                            p: str = Depends(_repo_provider), refresh: bool = False,
                            one_shot: bool = Query(False, description="每次调用签发一枚新的 gcred_ 代理券；单枚券在 TTL 内可复用于同一仓库的多次 git HTTP 请求（不是首次使用即作废），过期/任务终态后由代理拒绝。需 GRAPE_GIT_PROXY_BASE 且调用方使用返回的 clone_url"),
                            request: Request = None):
    """返回 CLI 本地执行 git 所需的平台凭据。

    gitcode：Basic 用 username=`x-access-token`、password=配置的 gitcode token。
    Issue #466：owner 段可带 provider 前缀（跨平台关联仓换券）；clone_url 用裸 owner/repo。
    Issue #1063：未预期异常记录 stage 后交给全局 handler（500 + request_id）。
    Issue #4430：默认路径返回上游平台 token，`expires_in` 只是刷新提示（契约文案如实
    标注）；`one_shot=true` 返回本服务签发的 `gcred_` 券，由 /api/git-proxy 在鉴权层
    校验 TTL 与仓库绑定——这是本仓能真正落实「新券 + 超时拒绝」的唯一位置。
    Issue #6331（reland #3504）：解析全链按「仓库 + 身份」会话级缓存（TTL 可配，
    refresh=true 强制重取，同键并发 single-flight + 有界等待）；失效记忆（#3589）
    与接管只读闸仍逐请求实时判定，不被缓存稀释。one_shot 的代理券每次调用重新签发，
    不进入直取缓存。

    安全取舍：未预期异常同样只记录异常类名（不打 traceback），避免异常原文中的
    token/凭据 URL 落日志；现场由 request_id 关联全局 handler 的 500 记录。

    Issue #6174：门禁平台（平台卡 workflows_write=False，如 GitHub）的响应额外回执
    ``workflow_write`` / ``workflow_write_source`` / ``workflow_write_required`` /
    ``workflow_capability_key``；若本次换券声明了 ``requires_workflow_write``
    （仓库级开关或请求头 X-Grape-Requires-Workflow-Write），而推送凭据的能力**不是**
    确定具备（False/未知），则直接 424 ``WORKFLOW_SCOPE_REQUIRED`` 且不下发凭据，
    避免 CLI 推送后才拿到远端裸拒绝。未门禁平台与未声明任务的响应保持不变。
    """
    # P0-1：tko_ 不再换上游 bot PAT；直接返回代理地址 + tko_ 本身。
    # 代理在服务端换 bot PAT 并转发；未配置代理地址则 fail-closed，绝不回落旧 PAT。
    if is_takeover_session(user):
        from src.kernel.repo_key import to_repo_key as _rk_tko
        _rk_t = _rk_tko(f"{p}:{_strip_provider_prefix(owner)}/{repo}")
        _ensure_takeover_repo_scope(user, _rk_t)
        # S-4：finish 申请后只读，连代理凭据也不再换发。
        try:
            from src.domains.runtime import public as _rt_finish
            _task_id = str(user.get("session_key") or "").replace("takeover:", "")
            if _rt_finish.takeover_finish_requested_any(_task_id):
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "takeover_finish_pending_read_only",
                    "message": "接管已申请 finish，等待用户确认；确认前不再下发 git 凭据"})
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 - 判定失败不阻断正常换券
            log.warning("git_credential finish check failed: %s", e)
        _proxy_base = str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip()
        if not _proxy_base:
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "GIT_PROXY_NOT_CONFIGURED",
                "message": "接管 token 只能走 Git 代理；未配置 GRAPE_GIT_PROXY_BASE，"
                           "已拒绝下发 bot PAT"})
        from src.domains.runtime import public as _rt_proxy
        # Issue #6174：代理档在服务端换 bot PAT 转发，推送凭据始终是那一枚 bot 令牌，
        # 因此能力位按 bot 档读取；声明必需且能力非 True → 424（不下发代理地址）。
        _wf_req_tko, _wf_state_tko, _wf_extra_tko = _workflow_gate_exchange(
            _rk_t, p, "bot", request)
        if _wf_req_tko and _wf_state_tko.get("capability") is not True:
            log.warning("git_credential_workflow_scope_required", extra={
                "event": "git_credential_workflow_scope_required", "provider": p,
                "repo_key": _rk_t, "auth_mode": "git_proxy",
                "requirement": _wf_req_tko,
                "capability_source": _wf_state_tko.get("source") or "unknown"})
            raise HTTPException(status_code=424, detail=_workflow_scope_required_detail(
                _provider_display(p),
                capability_source=_wf_state_tko.get("source") or "git_proxy",
                requirement=_wf_req_tko))
        return {
            "provider": p,
            "username": "tko",
            "username_source": "git_proxy",
            "password": str(user.get("token") or ""),
            "clone_url": _rt_proxy.proxy_clone_url(_rk_t, _proxy_base),
            "expires_in": _CREDENTIAL_TTL,
            "has_bot_token": False,
            "bot_token_status": "not_used",
            "auth_mode": "git_proxy",
            # tko_ 是带 TTL 的会话 token，代理逐次校验有效性；单券可在 TTL 内复用于多个
            # git HTTP 请求，故 one_shot=False、ttl_enforced=True（如实标注）。
            "one_shot": False,
            "ttl_enforced": True,
            # Issue #6174：workflow 写能力三态（仅门禁平台回执，未门禁平台为空）
            **_wf_extra_tko,
        }

    # Issue #4430 review：one_shot 的前置判定必须在解析上游 token / bot 探测之前。
    # 无会话身份、受控判据仓（用户 API Key）、未配置代理的请求，本身就不可能签发
    # 可被代理强制 TTL 的券；先解析上游 PAT 只会让失效 bot 仓以 401 冒充，
    # 而这里应直接给出 400/503。判定只读 user/env，与 `_repo_platform_token` 无关。
    _session_key = str(user.get("session_key") or "").strip()
    _proxy_base = ""
    if one_shot is True:
        if has_capability(user, CRITERIA_REPO_WRITE):
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "ONE_SHOT_NOT_APPLICABLE",
                "message": "受控判据仓通道（用户 API Key）不支持一次性代理券；请使用会话 token"})
        if not _session_key:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "ONE_SHOT_REQUIRES_SESSION",
                "message": "一次性代理券需要会话 token（tk_），当前身份无 session_key"})
        _proxy_base = str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip()
        if not _proxy_base:
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "GIT_PROXY_NOT_CONFIGURED",
                "message": "一次性券只能由 Git 代理校验 TTL；未配置 GRAPE_GIT_PROXY_BASE，"
                           "已拒绝签发无法在鉴权层失效的券"})

    from src.domains.mgmt import git_credential_cache
    from src.domains.mgmt import repo_bot_status as _rbs
    # Issue #3589：失效记忆命中时直接拒绝——不返回死凭据，也避免 TokenResolver 误报 502
    from src.domains.mgmt.user.db import repo_has_bot_credential
    from src.kernel.repo_key import to_repo_key as _rk_ctor
    _rk_c = _rk_ctor(f"{p}:{_strip_provider_prefix(owner)}/{repo}")
    _has_bot = bool(repo_has_bot_credential(_rk_c))
    _cache_key = git_credential_cache.cache_key(p, _rk_c, user)
    # Issue #5980：受控判据仓通道下发的是用户 PAT，与仓库 bot 健康状态无关——
    # 不能因为该仓 bot 失效就阻断用户写判据（bot 闸只对 bot 档有意义）。
    _criteria_user = has_capability(user, CRITERIA_REPO_WRITE)
    if user.get("agent_type") != "chat" and _has_bot and _rbs.is_invalid(_rk_c) and not _criteria_user:
        log.warning("git_credential_bot_token_invalid", extra={
            "event": "git_credential_bot_token_invalid", "provider": p, "repo_key": _rk_c})
        # 缓存里若有「解析当时还活着」的好凭据，失效记忆存续期内不得继续外发
        # （#3589 语义不因 #6331 缓存稀释）——作废后必须重新解析才能再次下发。
        git_credential_cache.invalidate(_cache_key, provider=p, repo_key=_rk_c,
                                        auth_type=user.get("auth_type", ""),
                                        agent_type=user.get("agent_type", ""),
                                        reason="bot_token_invalid")
        record_auth_failure_safe("cli_session", 401)
        raise HTTPException(status_code=401, detail=_rbs.rebind_detail(
            "仓库 Bot Token 已失效，不再返回失效凭据；请重新绑定 Bot Token 后重试",
            provider=p, has_bot_token=_has_bot))
    # Issue #6174：workflow 写能力回执 + 声明必需时 fail-fast（不外发凭据）。
    # 默认（未声明）只回执不改行为——未声明任务与既有实现完全一致（零回归）。
    # 能力位按本次直取解析的凭据档位读取；先于缓存签发完成判定，避免 424 路径落缓存。
    _wf_req, _wf_state, _wf_extra = "", {}, {}
    if _workflow_gate_on(p):
        _wf_cred_source = _repo_platform_token(
            owner, repo, user, p, with_source=True)[1]
        _wf_req, _wf_state, _wf_extra = _workflow_gate_exchange(
            _rk_c, p, _wf_cred_source, request,
            user_id=str((user or {}).get("id") or ""))
    if _wf_req and _wf_state.get("capability") is not True:
        # 424 = 可自助修复的凭据能力缺失；换券点即阻断，避免 CLI 推送后拿到裸拒绝。
        log.warning("git_credential_workflow_scope_required", extra={
            "event": "git_credential_workflow_scope_required", "provider": p,
            "repo_key": _rk_c, "requirement": _wf_req,
            "capability_source": _wf_state.get("source") or "unknown"})
        raise HTTPException(status_code=424, detail=_workflow_scope_required_detail(
            _provider_display(p),
            capability_source=_wf_state.get("source") or "unknown",
            requirement=_wf_req))

    def _resolve() -> dict:
        """凭据解析全链（token 解析 + bot 探活 + clone 参数派生）——#6331 缓存单元。

        作为一个整体缓存：同会话同身份复用，探活/派生在命中路径内不重复执行。
        """
        token, _tok_source = _repo_platform_token(owner, repo, user, p, with_source=True)
        # Issue #3589：只有实际使用仓库 bot token 时才套用失效记忆/主动探测；
        # chat agent 使用用户 token 时仅回填仓库 bot 状态（不影响本次换券）。
        if _tok_source == "bot":
            _bt_status = _rbs.probe_bot_token(p, token, _rk_c)
            if _bt_status == _rbs.STATUS_INVALID:
                log.warning("git_credential_bot_token_invalid", extra={
                    "event": "git_credential_bot_token_invalid", "provider": p, "repo_key": _rk_c})
                record_auth_failure_safe("cli_session", 401)
                raise HTTPException(status_code=401, detail=_rbs.rebind_detail(
                    "仓库 Bot Token 在线验证失效，不再返回失效凭据；请重新绑定 Bot Token 后重试",
                    provider=p, has_bot_token=_has_bot))
        else:
            _bt_status = _rbs.public_status(_rk_c, _has_bot)
        _o = _strip_provider_prefix(owner)
        # 用户名按平台卡 clone_auth 派生、地址同源——过去 username 恒 "x-access-token"，
        # 与 gitee 卡的 clone_auth=basic_password（真实账号 + 令牌当密码）不符，clone 必被拒。
        from src.kernel.repo_key import to_repo_key as _to_repo_key
        from src.domains.runtime import public as _runtime_public

        CloneEndpointError = _runtime_public.CloneEndpointError
        clone_params = _runtime_public.clone_params

        _repo_key_obj = _to_repo_key(f"{p}:{_o}/{repo}")
        # Issue #6100：basic_password 平台的用户名只能由本次令牌派生；失败显式拒绝换券，
        # 不再回退卡 bot_username / owner（猜出来的用户名必然被上游拒）。
        # Issue #5407：改名后登记/凭据在规范名下——clone 地址同步取新名，返回给 CLI 的
        # 新旧 URL 行为一致（旧名 push 不再落到已失效的旧地址）。
        try:
            from src.kernel.repo_rename import canonical_repo_key as _canon_clone_key

            _repo_key_obj = _canon_clone_key(_repo_key_obj) or _repo_key_obj
        except Exception as _cc_err:  # noqa: BLE001 - 映射不可用即沿用原键（零回归）
            log.debug(f"git_credential rename clone key skipped: {_cc_err}")
        try:
            _cp = clone_params(_repo_key_obj, token)
        except CloneEndpointError as e:
            _code = getattr(e, "code", "") or "clone_endpoint_unavailable"
            raise HTTPException(status_code=400 if _code == "clone_username_unresolved" else 503,
                                detail={
                "code": _code,
                "error_code": _code,
                "repo_key": _repo_key_obj,
                "provider": p,
                "username_source": "token_derived",
                "message": f"{_provider_display(p)} clone 用户名无法派生（repo_key={_repo_key_obj}）: {e}",
            })
        _uname = _cp["username"]
        _usrc = _cp.get("username_source") or ""
        if _tok_source == "criteria_user":
            # Issue #5980：受控判据仓下发的是用户 PAT，用户名按该 PAT 的登录名派生，
            # 不用 gitcode 常量 x-access-token（否则审计无法对账到人）。
            try:
                _u2, _s2 = _runtime_public.username_for_token(p, token, _repo_key_obj)
                if _u2:
                    _uname, _usrc = _u2, (_s2 or "token_login")
            except Exception as _uerr:  # noqa: BLE001 - 派生失败回落常量用户名，但必须留痕
                # Issue #5980：受控判据仓的目标是「审计可对账到人」。派生失败静默回落
                # gitcode 常量用户名会让审计署名失真且无从发现，故按 WARNING 留痕并把
                # 来源标为 fallback_constant（不打印 token）。
                _usrc = "fallback_constant"
                log.warning(
                    f"criteria repo username derivation failed repo_key={_repo_key_obj} "
                    f"provider={p} stage=token_login error={_uerr}")
        return {
            "provider": p,
            "username": _uname,
            "username_source": _usrc,
            "password": token,
            "clone_url": _cp["clone_url"],
            # Issue #4430：默认模式返回的是上游平台 token 本身。`expires_in` 是客户端
            # 刷新提示，不是服务端/上游强制的 TTL；契约文案与字段都如实标注。
            "expires_in": _CREDENTIAL_TTL,
            "has_bot_token": _has_bot,
            # Issue #3589：bot 凭据健康状态（ok / invalid / unknown）——死 token 不再静默 200
            "bot_token_status": _bt_status,
            # Issue #5980：受控判据仓通道回执（用户 PAT，供 CLI 区分档位与审计）
            "criteria_repo": _tok_source == "criteria_user",
            # Issue #6174：workflow 写能力三态 + 来源 + 本次是否声明必需（CLI 判定档位用；
            # 仅门禁平台下发，未门禁平台回执与既有实现完全一致）
            **_wf_extra,
            "auth_mode": "direct_upstream",
            "one_shot": False,
            "ttl_enforced": False,
        }

    _resp = git_credential_cache.resolve_credential(
        _cache_key, _resolve, refresh=refresh, provider=p, repo_key=_rk_c,
        auth_type=user.get("auth_type", ""), agent_type=user.get("agent_type", ""))
    if one_shot is not True:
        return _resp

    # Issue #4430：一次性代理券。可签发条件已在上游 token 解析之前判定完毕
    # （受控判据仓 / 会话身份 / 代理地址），此处只签发 + 拼 clone_url。
    # 语义如实：每次调用签发**新值**；单枚券在 TTL 内可复用于同一仓库的多个
    # git HTTP 请求（push 是 info/refs + receive-pack 多次请求，消费一次即废
    # 会打断正常 push）——不是「用一次即作废」。
    from src.domains.mgmt.git_credential_grant import issue_git_credential as _issue_gc
    from src.domains.runtime import public as _rt_clone

    try:
        _grant = _issue_gc(
            session_key=_session_key, repo_key=_rk_c,
            agent_type=str(user.get("agent_type") or "worker"),
            user_id=user.get("id") or 0, ttl=_CREDENTIAL_TTL)
        _grant_url = _rt_clone.proxy_clone_url(_rk_c, _proxy_base)
    except Exception as e:  # noqa: BLE001 - 签发失败必须显式 503，不退化成长期 PAT
        log.warning(f"git_credential one_shot issue failed repo={_rk_c}: {type(e).__name__}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "GIT_CREDENTIAL_ISSUE_FAILED",
            "message": f"一次性券签发失败（{type(e).__name__}）；已拒绝退回长期凭据"})
    # 缓存返回的是直取响应对象，复制后再改，避免污染后续直取调用。
    _resp = dict(_resp)
    _resp.update({
        "password": _grant,
        "clone_url": _grant_url,
        "auth_mode": "git_proxy",
        "one_shot": True,
        "ttl_enforced": True,
    })
    return _resp


@router.get("/{owner}/{repo}/workspace", operation_id="repos_workspace", summary="Repository workspace path (local git via CLI)", description="Returns the grape-managed local workspace path for the repository (CLI local git on the server). Session-only. Issue #6158: optional task_id returns the task-isolated workspace + commit binding readback (workspace_id/task_sha/head_ref/base_ref).")
def get_repo_workspace(owner: str, repo: str,
                       task_id: str = Query("", description="Issue #6158: 任务维度过滤，回传该认领的隔离工作区与提交绑定"),
                       user: dict = Depends(get_current_user_or_api_key),
                       p: str = Depends(_repo_provider)):
    _o = _strip_provider_prefix(owner)
    from src.api.deps import check_repo_access as _check_repo_read
    from src.kernel.repo_key import to_repo_key as _to_repo_key
    _check_repo_read(user, _to_repo_key(f"{_o}/{repo}", p))
    ws = os.path.join(WORKSPACE_DIR, _o, repo)
    _clone_base = _repo_web_url(_to_repo_key(f"{_o}/{repo}", p))
    _clone_url = f"{_clone_base}.git" if _clone_base else ""
    resp = {"workspace": ws, "clone_url": _clone_url}
    if task_id:
        from src.domains.runtime import public as _rt_public
        from src.kernel.repo_key import to_repo_key
        from src.domains.runtime.routes.repo_access import require_repo_access

        _rk = to_repo_key(f"{_o}/{repo}", p)
        # 先鉴权再取任务数据：避免 403/404 差异泄露任务是否存在（QA 复审 repos.py:5487）。
        require_repo_access(user, _rk)
        task_view = _rt_public.task_workspace_brief(task_id, repo_key=_rk)
        if not task_view:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "任务不存在或不属于该仓库（按 task 定位工作区失败）"})
        resp.update({
            "task_id": task_id,
            "workspace_id": task_view.get("workspace_id") or "",
            "task_workspace": task_view.get("workspace_id") or "",
            "task_sha": task_view.get("task_sha") or "",
            "head_ref": task_view.get("head_ref") or "",
            "base_ref": task_view.get("base_ref") or "",
            "runtime_binding": task_view.get("runtime_binding") or "unverified",
            "runtime_binding_reason": task_view.get("runtime_binding_reason") or "",
            "runtime_binding_recovery": task_view.get("runtime_binding_recovery") or "",
        })
    return resp



add_subgroup_routes(router)
