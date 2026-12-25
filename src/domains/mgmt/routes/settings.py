"""Settings 路由：凭据、通知偏好、GitCode Repo、Backend Runtimes"""
from src.kernel.audit.decorators import audited

import copy
import json

import re

import threading

import time

from datetime import datetime, timedelta

from typing import Literal

from fastapi import APIRouter, HTTPException, Depends, Request, Response, Query

from pydantic import BaseModel

from src.kernel.host_identity import engine_host  # Issue #2094: 引擎/设备身份（GRAPE_HOSTNAME 可覆盖）
from src.domains.mgmt.user import db as user_db

from src.api.deps import (require_no_session_token, require_org_member,
                          require_org_member_or_admin,
                          require_org_member_or_platform_admin,
                          require_settings_runtime_owner_or_admin,
                          resolve_user_org_role, user_can_edit_runtime_tags)

from src.kernel.config import env_int, log

_GLOBAL_CRED_DENIED = None  # I11: 惰性计数器（首次拒绝时安装；I20: 安装与 inc 持锁原子）
_GLOBAL_CRED_LOCK = __import__("threading").Lock()

from src.kernel.time_utils import normalize_event_time

from src.kernel.repo_key import from_repo_key
from src.domains.mgmt import provider_credential_ref as _provider_repo
# 运行域表（引擎/凭据/能力/群绑定）的读写一律走 owner 域 public 的具名查询与原语
from src.domains.runtime import public as _rt

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _hide_local_engine_runtimes(runtimes):
    """Issue #5294：开关开启时不识别本机引擎，设备/引擎读面统一剔除 credential_id=0 行。

    agent-runtimes 与 runtime-devices 两个出口共用本函数，避免开关只覆盖其中一处
    （QA F2：设备视图此前仍全量下发本机直连引擎）。
    """
    from src.domains.runtime.engine.engine_select import (
        disable_recognize_local_engine, is_local_direct_member)
    if not disable_recognize_local_engine():
        return runtimes
    return [rt for rt in (runtimes or []) if not is_local_direct_member(rt)]

# 稳定的 warning code（响应里只回 code，文案由前端按 code 本地化；
# 具体异常原文只进服务端日志，避免内部信息直出与中文字面量硬编码）
SANDBOX_PROVIDER_REGISTRATION_FAILED = "sandbox_provider_registration_failed"

def _resolve_repo_key(owner_repo: str, provider: str = "") -> str:
    """查 DB 确定实际 repo_key 前缀（平台卡派生，不再写死 gitcode/github）。

    同名仓跨平台隔离：调用方显式给 provider / 请求上下文已声明平台时按那个平台走；
    多平台并存且无线索时不再"取候选集第一行"（那会把仓库级 bot token 写到另一个平台的同名仓），
    退回默认前缀由后续托管校验/权限校验兜底。
    """
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(owner_repo)
    if ":" in owner_repo:
        return rk
    try:
        from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
        _rk, _cands = _resolve_rk(owner_repo, provider=provider)
        if _rk:
            return _rk
    except Exception:
        pass
    return rk


def _norm_repo_key_list(raw_items) -> list[str]:
    """绑定集合归一：换行/逗号切分 → strip → 平台前缀解析 → 去重（保序）。

    Issue #5237 三个入口（创建 / 切换 scope / 全量替换绑定）共用同一实现：
    同一份输入在任一入口都必须得到同一集合，否则授权边界会随入口漂移。
    """
    out: list[str] = []
    for item in raw_items or []:
        for part in str(item or "").replace("\n", ",").split(","):
            raw = part.strip()
            if not raw:
                continue
            key = _resolve_repo_key(raw)
            if key and key not in out:
                out.append(key)
    return out


def _repo_credential_snapshot(repo_key: str) -> "tuple[str, bool]":
    """仓库级 bot 凭据快照 `(bot_token_status, has_credential)`（Issue #4411 单一读口）。

    两个来源与解析链同口径：卡派生列（gitcode/github 有物理列）优先，卡列空平台
    （gitee/gitlab 终态）读 rc 权威行。读失败不抛——健康状态是展示面，不能让读库
    抖动把设置页整个打成 500。
    """
    _status = ""
    _has = False
    try:
        from src.kernel.session_manager import db, db_lock
        from src.kernel.repo_key import parse_repo_key
        from src.domains.mgmt.vcs import create_provider as _cp_cfg
        _provider_name, _, _ = parse_repo_key(repo_key)
        _token_col = _cp_cfg(_provider_name).token_storage_field()
        with db_lock:
            c = db.cursor()
            if _token_col:
                c.execute(f"SELECT bot_token_status, {_token_col} FROM managed_repos "
                          "WHERE repo_key=? LIMIT 1", (repo_key,))
                _row = c.fetchone()
                if _row:
                    _status = _row[0] or ""
                    _has = bool(_row[1])
            else:
                c.execute("SELECT bot_token_status FROM managed_repos "
                          "WHERE repo_key=? LIMIT 1", (repo_key,))
                _row = c.fetchone()
                if _row:
                    _status = _row[0] or ""
        if not _has:
            from src.domains.insight.public import repo_credential_value as _rc_val
            _has = bool(_rc_val(repo_key, "bot"))
    except Exception as e:  # noqa: BLE001 - 展示面读失败降级为「未知/无」
        log.warning(f"settings: repo credential snapshot failed ({repo_key}): "
                    f"{type(e).__name__}")
    return _status, _has


def _repo_credential_health(repo_key: str, bot_token_status: "str | None" = None,
                            has_credential: "bool | None" = None) -> dict:
    """仓库维度凭据健康状态投影（Issue #4411）。

    到期语义唯一判定处仍是 `credential_expiry`（本函数只取数据 + 传参）；
    到期时间来自绑定时 data-only 落的 rc `expires_at`（不新增表、不迁移）。
    """
    from src.domains.mgmt.user.credential_expiry import repo_credential_health
    _status = bot_token_status if bot_token_status is not None else ""
    _has = bool(has_credential) if has_credential is not None else False
    if bot_token_status is None or has_credential is None:
        _probe_status, _probe_has = _repo_credential_snapshot(repo_key)
        if bot_token_status is None:
            _status = _probe_status
        if has_credential is None:
            _has = _probe_has
    _exp = ""
    if _has:
        try:
            from src.domains.insight.public import repo_credential_value as _rc_val
            _exp = str(_rc_val(repo_key, "expires_at") or "")
        except Exception:  # noqa: BLE001 - 无到期行即「平台不给信息」
            _exp = ""
    return repo_credential_health(
        _exp, marked_expired=((_status or "") == "expired"),
        marked_denied=((_status or "") == "denied"), has_credential=_has)


def _assert_caller_owns_repos(user: dict, repo_keys) -> None:
    """Issue #5237 授权边界：绑定仓库必须都在调用方可见仓库集合内。

    可见集合取 get_user_repos：user_repos 行存在即可，不看 is_join，据此放行「列表
    可见、能打开、但未 join」的仓库。get_managed_repos 另要求 JOIN managed_repos
    命中，是这里的子集，不能作为绑定门禁的判据。派发侧候选查询按 credential 绑定
    集合命中，不依赖 is_join。任一目标仓不在集合内即 403。跨项目/跨组织共享为
    Issue 范围外。
    """
    from src.kernel.repo_key import bare_matches

    username = (user.get("username") or "").strip()
    visible_bare: list[str] = []
    if username:
        try:
            from src.domains.mgmt.user import db as user_db
            visible_bare = [from_repo_key(r["repo_key"]) for r in (user_db.get_user_repos(user["id"]) or [])]
        except Exception as _e_vis:  # noqa: BLE001 - 读不到可见集合时 fail-closed（下面 403）
            log.warning(f"_assert_caller_owns_repos: resolve visible repos failed user={username}: {_e_vis}")
            visible_bare = []
    for rk in repo_keys or ():
        if not any(bare_matches(rk, vb) for vb in visible_bare):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": f"无权绑定仓库: {from_repo_key(rk)}"})


@router.get("/credentials", operation_id="settings_credentials_get", summary="Get third-party credential status", description="Returns the status of third-party credentials (VCS platform PATs from the platform-card catalog, plus huawei-cloud/codearts) for the current user. Credential secrets (AK/SK/tokens) are never returned in plaintext; only existence flags are exposed.")
def get_credentials(user: dict = Depends(require_no_session_token), repo_key: str = ""):
    # 新 auth：凭据读属 self 域，只允许本人（off / shadow / enforce）
    from src.api.authz_pep_guard import guard_scope
    guard_scope(user, "self.credential.read", "self")

    # 契约登记（2026-11-18，#3200）：legacy 键 gitcode.api_token_exists / github.token_exists
    # 由"含 OAuth 令牌"改为"仅凭据域 PAT"；令牌来源改由 platform_auth.token_source /
    # oauth_bound 表达。仓内消费方为零（前端已改用 <p>_pat.exists + platform_auth），
    # 仓外脚本若按旧语义判断"PAT 已配置"需同步调整。
    # D32: 从 user_credentials 表 + external_identities 读凭据，不查 user_accounts
    from src.api.deps import get_user_token_for
    from src.domains.runtime.public import list_vcs_platforms as _lvcs
    _vcs_platform_list = list(_lvcs())  # D102-P 统一：全平台走泛型 <p>_pat 存在性键
    # S63 守卫收口（LABEL_COLOR 同款契约开关派生）：存量专用字段平台（表单键
    # <p>_token，provider 模块声明 SETTINGS_TOKEN_FIELD_SUFFIX="token"）的 PAT
    # 存在性回退不按平台名比较——按开关派生在下方 _legacy_dedicated_pat 里
    # 现取（get_user_token_for 按平台卡派生 provider），未声明平台恒空。
    from src.domains.runtime.public import module_for as _vcs_module_for

    def _legacy_dedicated_pat(p: str) -> str:
        """**仅**凭据域里的 PAT（不再回落到 OAuth 登录令牌）。

        2026-11-18 修口径：原实现走 `get_user_token_for`，它的解析序是
        「PAT 凭据域 → external_identities OAuth」，于是**只做过 OAuth 绑定、
        根本没配 PAT** 的账号，凭据页也显示 gitcode/github 的 PAT「已配置」；
        而清除按钮只删凭据域（有 OAuth 时按 D105k 只清 PAT 供给），删完再查
        依然是 true → 用户看到「PAT 清不掉」。PAT 与 OAuth 是两种凭据形态
        （A2 对象模型：PAT=仓库执行凭据，身份=OAuth），存在性必须分开报。
        """
        try:
            if getattr(_vcs_module_for(p), "SETTINGS_TOKEN_FIELD_SUFFIX", "") == "token":
                _cfg = user_db.get_credential(user["id"], p, kind="pat") or {}
                return str(_cfg.get("token") or "")
        except Exception:
            pass
        return ""

    def _pat_state(p: str) -> dict:
        """单平台凭据形态快照：PAT 是否存在/是否损坏 + OAuth 身份是否在 + 令牌来源。"""
        _diag: dict = {}
        _cfg = {}
        try:
            _cfg = user_db.get_credential(user["id"], p, kind="pat", diagnostics=_diag) or {}
        except Exception:
            _cfg, _diag = {}, {}
        _pat_tok = str(_cfg.get("token") or _cfg.get("api_token") or "")
        _oauth = _identities.get(p) or {}
        _oauth_bound = bool(_oauth)
        _oauth_token = bool(_oauth.get("has_oauth_token"))
        _source = "pat" if _pat_tok else ("oauth" if _oauth_token else "none")
        out = {
            "exists": bool(_pat_tok),
            "login": str(_cfg.get("login") or ""),
            "oauth_bound": _oauth_bound,
            "oauth_login": str(_oauth.get("external_login") or ""),
            "token_source": _source,
        }
        if isinstance(_cfg, dict) and "workflows_write" in _cfg:
            out["workflows_write"] = _cfg["workflows_write"]
        if _pat_tok:
            # Issue #3580/PR#1854：到期判定统一走域值对象 CredentialExpiry
            # （绑定落库 expires_at；这里只投影状态，前端不再自己算天数）。
            from src.domains.mgmt.user.credential_expiry import CredentialExpiry
            _exp = str(_cfg.get("expires_at") or "")
            if _exp:
                out.update(CredentialExpiry.parse(_exp).as_payload())
        if _diag.get("credential_error"):
            # PAT 行在但读不出来（密钥变更/记录损坏）：不能报"没配置"，否则用户
            # 会去重新配一遍而不知道旧记录坏了（也会让"清不掉"更难解释）。
            out["exists"] = False
            out["broken"] = _diag["credential_error"]
        return out

    hw_cred = user_db.get_credential(user["id"], "huawei_cloud") or {}
    codearts_cred = user_db.get_credential(user["id"], "codearts") or {}

    # 存量契约键（前端凭据页 + tests/api 在用）：本批卡驱动改造不动响应契约。
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities
        _identities = {ident["provider"]: ident for ident in (get_user_identities(user["id"]) or [])}
    except Exception:
        _identities = {}
    _global_token_status = {}
    try:
        from src.domains.mgmt.user.db import get_meta_value as _gmv
        _global_token_status = {
            "gitcode_expired": _gmv("global_gitcode_bot_token_status") == "expired",
            "github_expired": _gmv("global_github_bot_token_status") == "expired",
        }
    except Exception:
        _global_token_status = {"gitcode_expired": False, "github_expired": False}

    _pat_states = {_p: _pat_state(_p) for _p in _vcs_platform_list}
    _gc_state = _pat_states.get("gitcode") or _pat_state("gitcode")
    _gh_state = _pat_states.get("github") or _pat_state("github")

    return {
        # ── legacy 兼容键（勿删：前端与既有测试消费；新代码请用 <p>_pat 泛型键）──
        # 2026-11-18：语义修正——这三个键以前把 OAuth 登录令牌也算成 PAT
        # （get_user_token_for 会回落 external_identities），于是 OAuth 绑定过的账号在
        # 凭据页显示"PAT 已配置"，点清除又清不掉（清除只删凭据域）。现在只报**真 PAT**，
        # 另用 token_source / oauth_bound 表达"令牌由登录授权提供"。
        "gitcode": {
            "api_token_exists": bool(_legacy_dedicated_pat("gitcode")),
            "account": user["username"],
            "auto_filled": True,
            "token_expired": (_identities.get("gitcode", {}).get("status", 0) == 4),
            **_gc_state,
        },
        "github": {
            "token_exists": bool(_gh_state.get("exists")),
            "login": _identities.get("github", {}).get("external_login", ""),
            "token_expired": (_identities.get("github", {}).get("status", 0) == 4),
            **_gh_state,
        },
        "global_bot_token_status": _global_token_status,
        # D102-P：泛型平台 PAT 存在性（gitee/gitlab 等平台卡驱动平台）——
        # 只回存在性+login，不回 token 值（凭据 tab 清除按钮的判定数据源）。
        # exists=False 但 broken≠空 = "配过、坏了"，前端要提示重配而不是当成没配。
        **{
            f"{_p}_pat": _pat_public_payload(st)
            for _p, st in _pat_states.items()
        },
        # 新增（2026-11-18）：令牌来源单列一眼可见——PAT 与"登录授权"是两种形态，
        # 凭据页据此把"PAT 已配置"与"由 Gitee/GitCode 授权提供"分开显示。
        "platform_auth": {
            _p: {
                "token_source": st["token_source"],
                "oauth_bound": st["oauth_bound"],
                "oauth_login": st["oauth_login"],
                **({"pat_broken": st["broken"]} if st.get("broken") else {}),
            }
            for _p, st in _pat_states.items()
        },
        "huawei_cloud": {
            "ak_exists": bool(hw_cred.get("ak")),
            "sk_exists": bool(hw_cred.get("sk")),
        },
        "codearts": {
            "ak_exists": bool(codearts_cred.get("ak")),
            "sk_exists": bool(codearts_cred.get("sk")),
        },
    }

# ====== Credential Reveal（Issue #474 方案A：按需取回明文）======
# GET /credentials 已收敛为「凭据只回存在性」；需要查看/复制明文时走本接口：
#   二次确认（重新输入 Grape 密码）+ 审计日志 + 明文仅当次返回（Cache-Control: no-store）
#   + 高频取回告警（窗口内计数超阈值 → 429）。
def _pat_public_payload(st: dict) -> dict:
    """`<provider>_pat` 对外投影：存在性 + 登录名 + 到期三键（白名单唯一维护点）。

    到期键（expires_at / expires_state / expires_in_days）由 _pat_state 经
    CredentialExpiry 产出；若重建白名单时漏掉，前端读到的就是空对象，
    "PAT 快过期"提醒永远不会出现（功能等于没上线）。
    """
    if not (st.get("exists") or st.get("broken") or st.get("oauth_bound")):
        return {}
    out = {"exists": st["exists"], "login": st["login"]}
    if "workflows_write" in st:
        out["workflows_write"] = st["workflows_write"]
    if st.get("broken"):
        out["broken"] = st["broken"]
    if st.get("expires_at"):
        out["expires_at"] = st["expires_at"]
    if st.get("expires_state"):
        out["expires_state"] = st["expires_state"]
    if st.get("expires_in_days") is not None:
        out["expires_in_days"] = st["expires_in_days"]
    return out


_REVEAL_WINDOW_SECONDS = 600      # 高频窗口：10 分钟

_REVEAL_MAX_PER_WINDOW = 10       # 窗口内最大取回次数（第 11 次起告警并拒绝）

def _count_reveals_in_window(user_id: str) -> int:
    """统计窗口内该用户的凭据取回次数（幂等；表不存在时返回 0）。

    created_at 由 DDL 默认 datetime('now')（UTC）写入；取回日志与审计都走 UTC，
    这里用 UTC 基准计算窗口起点，避免本地时区与库内 UTC 不一致导致误判。
    """
    try:
        from src.kernel.session_manager import db as _sdb, db_lock as _sdl
        since = (datetime.utcnow() - timedelta(seconds=_REVEAL_WINDOW_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
        with _sdl:
            c = _sdb.cursor()
            c.execute(
                "SELECT COUNT(*) FROM grape_t_credential_reveal_log WHERE user_id=? AND created_at>=?",
                (user_id, since))
            return c.fetchone()[0] or 0
    except Exception:
        return 0

def _record_reveal(user_id: str, provider: str, field: str, ip: str):
    """记录一次凭据取回（供高频告警计数；不存明文）。"""
    try:
        from src.kernel.session_manager import db as _sdb, db_lock as _sdl
        with _sdl:
            c = _sdb.cursor()
            c.execute(
                "INSERT INTO grape_t_credential_reveal_log (user_id, provider, field, ip) VALUES (?,?,?,?)",
                (user_id, provider, field, ip))
            _sdb.commit()
    except Exception as e:
        log.warning(f"record reveal failed: {e}")

class CredentialRevealBody(BaseModel):
    provider: str = "huawei_cloud"   # huawei_cloud / codearts
    field: str = "ak"                # ak / sk
    password: str = ""

@router.post("/credentials/reveal", operation_id="settings_credentials_reveal", summary="Reveal a third-party credential plaintext once", description="Returns the plaintext value of one credential field once, after the user re-enters their Grape password. The response carries Cache-Control: no-store and a successful reveal is written to the audit log (provider/field only, never the secret). Repeated reveals within a short window are rate-limited (429).")
@audited
def reveal_credential(body: CredentialRevealBody, user: dict = Depends(require_no_session_token),
                      request: Request = None, response: Response = None):
    """按需取回凭据明文（一次性）。

    - 二次确认：必须重新输入当前 Grape 密码（未设密码 → 400 + need_set_password）
    - 审计：credential_reveal，detail 仅含 provider/field，不落明文值
    - 明文仅当次返回：Cache-Control: no-store
    - 高频告警：窗口内取回次数达到阈值 → 429（服务端告警日志 + 用户提示）
    """
    # 新 auth：取回明文比读状态更敏感，仍属 self 域且只允许本人
    from src.api.authz_pep_guard import guard_scope
    guard_scope(user, "self.credential.read", "self")

    from src.domains.mgmt.auth.password import verify_password
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
    from src.domains.mgmt.auth import audit as auth_audit

    provider = body.provider.strip().lower()
    field = body.field.strip().lower()
    if provider not in ("huawei_cloud", "codearts"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "不支持的凭据类型"})
    if field not in ("ak", "sk"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "不支持的凭据字段"})

    # 二次确认：重新输入当前密码
    account = get_grape_account_by_id(user["id"]) or {}
    password_hash = account.get("password_hash") or ""
    if not password_hash:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "请先设置 Grape 密码后再取回明文凭据",
            "need_set_password": True,
        })
    if not verify_password(body.password or "", password_hash):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "当前密码错误"})

    # 高频取回告警：窗口内已达阈值 → 拒绝并提示
    if _count_reveals_in_window(user["id"]) >= _REVEAL_MAX_PER_WINDOW:
        log.warning(f"credential reveal high-frequency: user={user['id']} provider={provider} field={field} "
                    f"ip={request.client.host if request and request.client else ''}")
        raise HTTPException(status_code=429, detail={
            "code": 429,
            "message": "明文取回过于频繁，请稍后再试",
        })

    # 取原值（仅当次返回）
    cred = user_db.get_credential(user["id"], provider) or {}
    value = cred.get(field) or ""
    if not value:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "该凭据未配置"})

    # 审计：谁/何时/取了哪个凭据（detail 不含明文）
    ip = request.client.host if request and request.client else ""
    auth_audit.log_audit("credential_reveal", user_id=user["id"], ip=ip,
                         detail={"provider": provider, "field": field})

    _record_reveal(user["id"], provider, field, ip)

    if response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return {"provider": provider, "field": field, "value": value}

class UpdateCredentials(BaseModel):
    huawei_cloud_ak: str = ""
    huawei_cloud_sk: str = ""
    codearts_ak: str = ""
    codearts_sk: str = ""
    github_token: str = ""
    gitcode_token: str = ""
    # D32/S52：config-only 平台 PAT 绑定入口（泛型 {provider: token}）。
    # github/gitcode 走上方既有专用字段，路径零改动；新平台（gitee 等）
    # 验证后双写 user_credentials <p>_pat（UserToken 级）+ external_identities（归属源）。
    platform_tokens: dict = {}
    repo_key: str = ""

# 占位符凭据（2026-08-17 修复，issue #72）：前端曾把 demo 占位符回显进输入框，
# 用户直接保存会把占位符当真实值写库，覆盖真实 AK/SK → 部署任务注入占位符持续 401。
# 后端兜底：任何等于占位符 / demo 前缀 / 含 xxxx 的值一律拒绝写入。
_PLACEHOLDER_VALUES = {
    "AK-demo-access-key-xxxx", "SK-demo-secret-key-xxxx", "ghp_devopsbot_xxxxxxxxxxxxxxxxxxxx",
}

def _is_placeholder(value: str) -> bool:
    v = (value or "").strip()
    if not v:
        return False  # 空字符串不是占位符（清除语义由调用方处理）
    if v in _PLACEHOLDER_VALUES:
        return True
    if v.startswith(("AK-demo-", "SK-demo-", "ghp_devopsbot_")):
        return True
    return "xxxx" in v.lower()


# Issue #3386：GitHub workflow scope 探测结果接入绑定响应。
# - 已知有 workflow → 显式落 ``workflows_write=True``（D105-18 凭据能力位），
#   模板初始化不再删 .github/workflows；
# - 已知缺失 → 返回 ``missing_scopes`` + ``scope_warnings``，前端提示重新授权；
# - 未知（fine-grained PAT / App token / 代理无 X-OAuth-Scopes）→ 不落能力位、不阻断，
#   只给提示（Spec：未知不误判阻断）。
_GITHUB_WORKFLOW_SCOPE = "workflow"

# 「未探测」哨兵：与「探测到未知（None）」区分——调用方已复用校验响应头时
# 不再兜底打第二次 GET /user（Issue #3386 复审：去掉重复上游请求）。
_SCOPES_UNPROBED = object()


def _github_scopes_from_headers(headers) -> "set[str] | None":
    """从 token 校验响应头解析 X-OAuth-Scopes（异常按未知处理，不阻断）。"""
    try:
        from src.domains.mgmt.user.repo_manager import parse_x_oauth_scopes
        return parse_x_oauth_scopes(headers)
    except Exception:
        return None


def _apply_github_scope_probe(token: str, pat_cfg: dict,
                              scopes=_SCOPES_UNPROBED) -> tuple[list[str] | None, str | None]:
    """探测 GitHub PAT scope 并更新凭据配置；返回 (缺失 scope 列表, 告警文案)。

    scopes：调用方直接传入「复用 token 校验响应（GET /user）解析出的 scope 集合」，
    ``None``=校验响应未带 X-OAuth-Scopes（未知，不再二次探测）；缺省哨兵时兜底自探测。
    """
    if scopes is _SCOPES_UNPROBED:
        try:
            from src.domains.mgmt.user.repo_manager import get_github_token_scopes
            scopes = get_github_token_scopes(token)
        except Exception as e:
            log.warning(f"GitHub scope probe failed: {e}")
            scopes = None
    if scopes is None:
        return None, ("github: 无法读取 Token 的 X-OAuth-Scopes（fine-grained token / "
                      "App token / 代理可能不返回该头），本次未校验 workflow 权限")
    has_workflow = _GITHUB_WORKFLOW_SCOPE in scopes
    pat_cfg["workflows_write"] = has_workflow
    if has_workflow:
        return None, None
    return [_GITHUB_WORKFLOW_SCOPE], (
        "github: Token 缺少 workflow 权限，涉及 .github/workflows 的推送会被 GitHub 拒绝；"
        "请重新创建 PAT 并勾选 workflow（及 repo）权限后重新绑定"
    )


@router.put("/credentials", operation_id="settings_credentials_update", summary="Update third-party credentials", description="Updates third-party credentials; placeholder/demo values are rejected. Sending an empty string explicitly clears the field; omitting a field leaves it unchanged.")
@audited
def update_credentials(body: UpdateCredentials, user: dict = Depends(require_no_session_token)):
    # D32: 写入 user_credentials 表，不写 user_accounts
    explicit = body.model_dump(exclude_unset=True)
    # Issue #3386：绑定期能力探测结果（先初始化，供 GitHub 专用/泛型两条路径累加）
    _scope_warnings: list[str] = []
    _missing_scopes: dict[str, list[str]] = {}

    # Issue #4254（第二阶段，负责人拍板 2026-11-24）：凭据配置只对内测白名单用户开放。
    # 判据与 /api/auth/beta-eligibility 同源（login_whitelist 命中即放行，无绑定 =
    # 未命中 = 拒绝），读取异常 fail-open，避免 DB 抖动锁死已授权用户。
    from src.domains.mgmt.auth.signup_policy import (
        BETA_APPLY_URL, is_beta_whitelisted_user,
    )
    if not is_beta_whitelisted_user(user):
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "BETA_WHITELIST_REQUIRED",
            "message": "该能力处于内测阶段，需申请内测白名单后使用。",
            "apply_url": BETA_APPLY_URL,
        })

    # 新 auth：凭据写属 self 域，只允许本人（off / shadow / enforce）
    from src.api.authz_pep_guard import guard_scope
    guard_scope(user, "self.credential.write", "self")

    def _apply_ak_sk(provider: str, ak_field: str, sk_field: str):
        """统一 AK/SK 写入逻辑（user_credentials 表）"""
        if ak_field not in explicit and sk_field not in explicit:
            return
        cred = user_db.get_credential(user["id"], provider) or {}
        for field, key in [(ak_field, "ak"), (sk_field, "sk")]:
            if field not in explicit:
                continue
            v = (explicit[field] or "").strip()
            if v and not _is_placeholder(v):
                cred[key] = v
            elif not v:
                cred[key] = ""
        user_db.set_credential(user["id"], provider, cred)

    _apply_ak_sk("huawei_cloud", "huawei_cloud_ak", "huawei_cloud_sk")
    _apply_ak_sk("codearts", "codearts_ak", "codearts_sk")

    # GitHub Token（写入时需验证 token 并获取用户信息；清除时无需验证）
    if "github_token" in explicit:
        _gh_tok = (explicit["github_token"] or "").strip()
        if _gh_tok and not _is_placeholder(_gh_tok):
            # 验证 token 并获取 GitHub 用户信息
            try:
                import requests as _req
                _resp = _req.get("https://api.github.com/user",
                                 headers={"Authorization": f"Bearer {_gh_tok}", "Accept": "application/vnd.github+json"},
                                 timeout=10)
                if _resp.status_code == 200:
                    _gh_user = _resp.json()
                    gh_id = str(_gh_user.get("id", ""))
                    gh_login = _gh_user.get("login", "")
                    # A 批对象模型（2026-11-13 用户裁定）：PAT = 仓库执行凭据，
                    # 不是身份绑定——只落凭据域 github_pat，不建/不激活身份行。
                    # 身份行（external_identities）只由 OAuth 首登或设置页 OAuth
                    # 绑定产生，因此这里不再有 409 / 转移票据分支。
                    from src.domains.mgmt.user.db import set_credential as _sc
                    # Issue #3386：绑定期探测 workflow scope（不阻断，只记录能力位/预警）
                    # —— 校验 GET /user 的响应头直接复用，不再重复打一次 /user
                    _gh_cfg = {"token": _gh_tok, "login": gh_login}
                    _miss, _warn = _apply_github_scope_probe(
                        _gh_tok, _gh_cfg,
                        scopes=_github_scopes_from_headers(_resp.headers))
                    if _miss:
                        _missing_scopes["github"] = _miss
                    if _warn:
                        _scope_warnings.append(_warn)
                    # 写失败必须 loud：静默 False 会留下「前端看到成功、凭据没落库」
                    if not _sc(user["id"], "github", _gh_cfg, kind="pat"):
                        raise HTTPException(status_code=500, detail={"code": 500, "message": "凭据保存失败"})
                    log.info(f"GitHub token saved for user={user['username']}, github_login={gh_login}")
                    # Issue #372 §12.8: 同步写入 unified_user_mapping.github_login
                    # 用 INSERT OR IGNORE + UPDATE（不用 INSERT OR REPLACE，避免覆盖 gitcode_user 等其他平台字段）
                    try:
                        from src.kernel.session_manager import db as _um_db, db_lock as _um_dl
                        with _um_dl:
                            _um_c = _um_db.cursor()
                            _um_c.execute(
                                "INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (?)",
                                (user["id"],)
                            )
                            # S92/D68：um 平台归属列停写（身份域+启动回填喂养）
                            _um_c.execute(
                                "UPDATE unified_user_mapping SET updated_at=datetime('now') WHERE user_id=?",
                                (user["id"],)
                            )
                            _um_db.commit()
                        log.info(f"unified_user_mapping synced: user_id={user['id']}, github_login={gh_login}")
                    except Exception as _um_e:
                        log.warning(f"update_credentials: sync unified_user_mapping (github) failed: {_um_e}")
                elif _resp.status_code == 401:
                    # Issue #386: 被校验的第三方 token 无效是客户端输入问题（400），
                    # 不能与调用方 JWT 鉴权失败的 401 同构——否则前端全局 401 拦截器
                    # 会误判登录失效并踢出会话。
                    raise HTTPException(
                        status_code=400,
detail={"code": 400, "error_code": "TOKEN_INVALID", "message": "GitHub token 校验失败，请检查 token 有效性"},
                    )
                else:
                    log.warning(f"GitHub token validation failed: {_resp.status_code}")
                    raise HTTPException(
                        status_code=400,
detail={"code": 400, "error_code": "TOKEN_INVALID", "message": "GitHub token 校验失败，请检查 token 有效性"},
                    )
            except HTTPException:
                raise
            except Exception as _e:
                log.warning(f"GitHub token validation error: {_e}")
                raise HTTPException(
                    status_code=502,
                    detail={"code": 502, "message": f"GitHub token 验证失败: {_e}"},
                )
        elif not _gh_tok:
            # 清除 PAT：级联按 OAuth 共存与否分流（D105k 四象限）
            _cascade_pat_clear(user, "github")

    # GitCode Token（写入时需验证 token 并获取用户信息；清除时无需验证）
    if "gitcode_token" in explicit:
        _gc_tok = (explicit["gitcode_token"] or "").strip()
        if _gc_tok and not _is_placeholder(_gc_tok):
            try:
                import requests as _req
                # GitCode v5 认证用 access_token 查询参数（Authorization header 会 401 "token not found"）
                _resp = _req.get("https://gitcode.com/api/v5/user",
                                 params={"access_token": _gc_tok},
                                 timeout=10)
                if _resp.status_code == 200:
                    _gc_user = _resp.json()
                    gc_id = str(_gc_user.get("id", ""))
                    gc_login = _gc_user.get("login", "")
                    # A 批对象模型（2026-11-13 用户裁定）：PAT = 仓库执行凭据，
                    # 不是身份绑定——只落凭据域 gitcode_pat，不建/不激活身份行。
                    # 身份行只由 OAuth 首登或设置页 OAuth 绑定产生，故无 409/票据。
                    from src.domains.mgmt.user.db import set_credential as _sc
                    # 写失败必须 loud（同 github 分支口径）
                    if not _sc(user["id"], "gitcode", {"token": _gc_tok, "login": gc_login}, kind="pat"):
                        raise HTTPException(status_code=500, detail={"code": 500, "message": "凭据保存失败"})
                    log.info(f"GitCode token saved for user={user['username']}, gitcode_login={gc_login}")
                    # Issue #372 §12.8: 同步写入 unified_user_mapping
                    # PAT 绑定的用户 username ≠ GitCode login，启动时回填写入的是 username 而非 gc_login
                    # pipeline 用 actor（gc_login）查 unified_user_mapping → 必须写 gc_login 作为 gitcode_user
                    # 用 INSERT OR IGNORE + UPDATE（不用 INSERT OR REPLACE，避免覆盖 github_login 等其他平台字段）
                    try:
                        # S99/D74：昵称写收敛 channel_directory（单一权威访问层）
                        from src.domains.runtime.public import set_gitcode_nickname
                        set_gitcode_nickname(user["id"], _gc_user.get("name", ""))
                        log.info(f"unified_user_mapping synced: user_id={user['id']}, gitcode_user={gc_login}")
                    except Exception as _um_e:
                        log.warning(f"update_credentials: sync unified_user_mapping failed: {_um_e}")
                elif _resp.status_code == 401:
                    # Issue #386: 同 GitHub 分支——第三方 token 无效返回 400，
                    # 与调用方鉴权 401 区分，避免前端误判登录失效。
                    raise HTTPException(
                        status_code=400,
detail={"code": 400, "error_code": "TOKEN_INVALID", "message": "GitCode token 校验失败，请检查 token 有效性"},
                    )
                else:
                    log.warning(f"GitCode token validation failed: {_resp.status_code}")
                    raise HTTPException(
                        status_code=400,
detail={"code": 400, "error_code": "TOKEN_INVALID", "message": "GitCode token 校验失败，请检查 token 有效性"},
                    )
            except HTTPException:
                raise
            except Exception as _e:
                log.warning(f"GitCode token validation error: {_e}")
                raise HTTPException(
                    status_code=502,
                    detail={"code": 502, "message": f"GitCode token 验证失败: {_e}"},
                )
        elif not _gc_tok:
            # 清除 PAT：级联按 OAuth 共存与否分流（D105k 四象限）
            _cascade_pat_clear(user, "gitcode")

    # D32/S52：config-only 平台 PAT 绑定（泛型 platform_tokens）。github/gitcode
    # 走上方既有专用字段路径（零改动）；新平台验证后双写
    # user_credentials <p>_pat（UserToken 级）+ external_identities（D31 归属源）。
    # 边界（A 批 2026-11-13）：PAT = 仓库执行凭据，不写身份行、不参与归属冲突，
    # 因此没有 409/转移票据；空值=清除 PAT 凭据（identity 解绑走既有解绑流程）。
    _platform_tokens = explicit.get("platform_tokens") or {}
    if _platform_tokens:
        from src.domains.runtime.public import list_vcs_platforms
        _known_platforms = set(list_vcs_platforms())
        from src.domains.mgmt.user.db import set_credential
        for _p, _raw_tok in (_platform_tokens.items() if isinstance(_platform_tokens, dict) else []):
            _p = str(_p or "").strip()
            # D105-18：值支持对象形态 {"token":..., "workflows_write": bool}
            #（凭据级能力三态显式声明；字符串形态向后兼容=未声明）
            _wf_declared = False
            _wf_write = False
            # Issue #6677：对象形态额外接受可选的到期登记（manual=用户填的）。
            _user_expires_at = ""
            _user_expires_source = ""
            if isinstance(_raw_tok, dict):
                _wf_declared = "workflows_write" in _raw_tok
                _wf_write = bool(_raw_tok.get("workflows_write") or False)
                _user_expires_at = str(_raw_tok.get("expires_at") or "").strip()
                _user_expires_source = str(_raw_tok.get("expires_source") or "").strip()
                _raw_tok = str(_raw_tok.get("token", "") or "")
            _tok = str(_raw_tok or "").strip()
            if not _p:
                continue
            # D102-P 统一（口径 v6 终态）：泛型路径全平台生效——存量
            # gitcode/github 的 <p>_pat 与专用字段语义等价（同账号同 token），
            # 写入走卡验证 + ei 归属（同专用分支形态）；空串 → 走既有解绑路径
            # （登录方式保底检查在 delete_external_identity 调用链）。
            # 专用字段分支保留仅为旧前端兼容（新前端统一发 platform_tokens）。
            if _p not in _known_platforms:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "message": f"未注册的平台: {_p}（先在管理面配置平台卡）"})
            if _tok and not _is_placeholder(_tok):
                try:
                    from src.domains.mgmt.vcs import create_provider
                    _provider = create_provider(_p)
                except HTTPException:
                    raise
                except Exception as _ve:
                    raise HTTPException(status_code=502, detail={
                        "code": 502, "message": f"{_p} token 验证失败: {_ve}"})
                # Issue #3386：github 校验时同步取响应头（X-OAuth-Scopes 复用，
                # 免得 scope 探测再打一次 /user）；其余平台不取头。
                _verify_headers = None
                try:
                    if _p == "github" and hasattr(_provider, "verify_token_with_headers"):
                        _info, _verify_headers = _provider.verify_token_with_headers(_tok)
                    else:
                        _info = _provider.verify_token(_tok)
                except HTTPException:
                    raise
                except Exception as _ve:
                    raise HTTPException(status_code=502, detail={
                        "code": 502, "message": f"{_p} token 验证失败: {_ve}"})
                _info_login = str((_info or {}).get("login") or (_info or {}).get("username") or "") if isinstance(_info, dict) else ""
                _info_id = str((_info or {}).get("id") or "") if isinstance(_info, dict) else ""
                if not _info_login or not _info_id:
                    raise HTTPException(status_code=400, detail={
                        "code": 400, "error_code": "TOKEN_INVALID",
                        "message": f"{_p} token 校验失败（无用户信息），请检查 token 有效性"})
                _ext_id = _info_id
                _ext_login = _info_login
                # A 批对象模型（2026-11-13 用户裁定）：PAT = 仓库执行凭据，不是
                # 身份绑定。external_identities 只由 OAuth 首登或设置页 OAuth
                # 绑定产生；这里不再建/改身份行，于是不会出现「身份留在 A 账号、
                # 凭据写进 B 账号」的半转移态，也就不再需要 409 与转移票据。
                # 平台登录名来源 = 凭据域 config.login（list_platform_links 并集读）。
                _pat_cfg = {"token": _tok, "login": _ext_login}
                if _user_expires_at:
                    # Issue #6677：用户显式填写的到期日只作提示，不参与失效判据。
                    _pat_cfg["expires_at"] = _user_expires_at
                    _pat_cfg["expires_source"] = _user_expires_source or "manual"
                try:
                    _exp_meta = _provider.token_expiry(_tok) or {}
                except Exception:  # noqa: BLE001 - 取不到到期信息不影响绑定
                    _exp_meta = {}
                if _exp_meta.get("expires_at") and not _user_expires_at:
                    # Issue #3580/PR#1854：PAT 到期时间落库（config_json，不加列）。
                    # 没有它只能等 401 才发现过期——那时智能体任务已经失败。
                    # Issue #6677：上游返回的有效期来源记为 oauth（与 manual 区分）。
                    _pat_cfg["expires_at"] = str(_exp_meta["expires_at"])
                    _pat_cfg["expires_source"] = "oauth"
                if _wf_declared:
                    _pat_cfg["workflows_write"] = _wf_write  # 显式 False 也落库（三态）
                if _p == "github":
                    # Issue #3386：以校验响应的 X-OAuth-Scopes 为准覆盖显式声明
                    #（探测未知时保留声明；不再重复 GET /user）
                    _miss, _warn = _apply_github_scope_probe(
                        _tok, _pat_cfg, scopes=_github_scopes_from_headers(_verify_headers))
                    if _miss:
                        _missing_scopes["github"] = _miss
                    if _warn:
                        _scope_warnings.append(_warn)
                # 写失败必须 loud（2026-11-13 复核）：原实现丢弃返回值，凭据没写成
                # 也照样打 "PAT bound" 成功日志。PAT 不碰身份行后无需补偿身份。
                if not set_credential(user["id"], _p, _pat_cfg, kind="pat"):
                    raise HTTPException(status_code=500, detail={
                        "code": 500, "message": "凭据保存失败"})
                log.info(f"platform_tokens: {_p} PAT bound for user={user['id']} login={_ext_login}")
            elif not _tok:
                # D105k：清除 = 级联按 OAuth 共存与否分流（四象限）——
                # 无 OAuth 平台级解绑（ei 归属行+凭据+user_repos 全清，
                # 修复"清 PAT 后仓库列表残留"）；有 OAuth 只清 PAT 供给 ② 接管
                set_credential(user["id"], _p, {}, kind="pat")
                _cascade_pat_clear(user, _p)

    # 绑定/解绑平台后清理 user_repos 缓存——下次 /repos/member 会从 VCS 重新拉取
    # 卡驱动：任意平台凭据键变更都失效缓存，无平台名分支。
    # 2026-11-13 补泛型入口：新平台 PAT 走 body.platform_tokens（复数），键名结尾
    # 是 `_tokens` 不是 `_token` —— 只看旧键会让「配完 PAT 项目页看不到列表」复现
    # （缓存 30min 内直接返回旧的、不含新平台的快照）。清除路径用的是同一个泛型键。
    if any(k.endswith(("_token", "_pat")) for k in explicit) or explicit.get("platform_tokens"):

        try:
            # 只置过期，不删行：check_repo_access 以 user_repos 行判定成员身份，
            # 整表删除会让「刚保存 PAT 回工作台」的所有仓库 403（前端随后逐个换仓库重试）
            from src.domains.mgmt.user import db as _user_db
            _user_db.invalidate_user_repos(user["id"])
        except Exception as e:
            log.warning(f"update_credentials: clear user_repos failed: {e}")

    # FR-4/FR-10.1: PAT 保存后追加权限探测提示（不阻断保存）
    # 卡驱动：探测范围 = 全部平台卡目录；token 字段名走 provider 模块契约开关
    # SETTINGS_TOKEN_FIELD_SUFFIX（LABEL_COLOR 同款模式）：声明 "token" 的平台
    # （gitcode/github 存量专用字段）用 <p>_token，其余平台走 <p>_pat 凭据键
    # （与凭据域 D31 存储口径一致）；模块缺失/未声明时回退 <p>_pat 泛型口径。
    try:
        from src.domains.runtime.public import list_vcs_platforms as _lvp
        _probe_platforms = _lvp()
    except Exception:
        # 卡目录不可用 → 不探测（不做平台名兜底：探测范围必须来自卡目录）
        _probe_platforms = []
    for _provider in _probe_platforms:
        try:
            from src.domains.runtime.public import module_for as _module_for
            _suffix = getattr(_module_for(_provider), "SETTINGS_TOKEN_FIELD_SUFFIX", "pat")
        except Exception:
            _suffix = "pat"
        _token_field = f"{_provider}_{_suffix}"
        if _token_field in explicit:
            _tok = (explicit[_token_field] or "").strip()
            if _tok and not _is_placeholder(_tok):
                try:
                    # D43/S63：探测 URL/鉴权形态按平台卡派生（query_token→参数、其余→头）
                    import requests as _req
                    from src.domains.runtime.public import get_platform_card
                    _card = get_platform_card(_provider)
                    if _card is None:
                        raise RuntimeError(f"platform card missing: {_provider}")
                    if _card.api_auth == "query_token":
                        _hooks_resp = _req.get(
                            f"{_card.api_base}/user/repos?per_page=1",
                            params={"access_token": _tok}, timeout=10)
                    else:
                        _hooks_resp = _req.get(
                            f"{_card.api_base}/user/repos?per_page=1",
                            headers={"Authorization": f"Bearer {_tok}", "Accept": "application/json"},
                            timeout=10)
                    if _hooks_resp.status_code == 403:
                        _scope_warnings.append(f"{_provider}: Token 缺少 repo 读权限，仓库状态探活/托管校验将不可用")
                    elif _hooks_resp.status_code == 200:
                        _hooks_data = _hooks_resp.json()
                        if isinstance(_hooks_data, list) and not _hooks_data:
                            _scope_warnings.append(f"{_provider}: Token 可能缺少 repo 读权限（返回空列表），探活可能不可用")
                except Exception:
                    pass  # 探测失败不阻断保存
                # FR-10.1: 检测该用户名下 path B 仓库（str(host_user_id or "") not in ("", "0")），提示 issue 写权限影响
                try:
                    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
                    with _sm_dl:
                        _c = _sm_db.cursor()
                        _c.execute("SELECT repo_key FROM managed_repos WHERE host_user_id=? AND (host_user_id IS NOT NULL AND host_user_id != '' AND host_user_id != '0') LIMIT 5",
                                   (user["id"],))
                        _path_b_repos = [r[0] for r in _c.fetchall()]
                    if _path_b_repos:
                        _scope_warnings.append(
                            f"{_provider}: 你是 {len(_path_b_repos)} 个仓库的 host（路径 B），"
                            f"此 Token 将驱动 agent 回帖/建单，缺 issue 写权限将导致回复静默失败")
                except Exception:
                    pass

    # D105k：返回最新 bindings（对齐解绑路由 D42 口径）——清除级联可能删了
    # ei 归属行，前端凭 localStorage.user.bindings 快照判定绑定态（S12f 引导页
    # 触发依赖），不同步则"清 PAT 后空项目页而非引导页"
    from src.domains.mgmt.auth.grape_account_db import get_user_identities
    remaining = [i["provider"] for i in get_user_identities(user["id"])]
    _resp_body = {"message": "凭据已更新", "bindings": remaining}
    if _scope_warnings:
        _resp_body["scope_warnings"] = _scope_warnings
    if _missing_scopes:
        # Issue #3386：前端据此在绑定弹窗展示 workflow 缺失预警与重新授权入口
        _resp_body["missing_scopes"] = _missing_scopes
    return _resp_body

# rationale: API Key 默认 90 天有效期（既有用户面口径，存量永久 Key 不受影响）。
DEFAULT_API_KEY_TTL_DAYS = 90


class CreateApiKeyBody(BaseModel):
    name: str = ""
    # UTC ISO；缺省/空串 = 新建默认 90 天（存量永久 Key 不受影响）
    valid_until: str = ""

def _normalize_api_key_expiry(raw: str) -> str | None:
    from datetime import datetime, timedelta, timezone

    value = str(raw or "").strip()
    if not value:
        return (datetime.now(timezone.utc) + timedelta(days=DEFAULT_API_KEY_TTL_DAYS)).isoformat()
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "VALID_UNTIL_INVALID",
            "message": "valid_until must be an ISO-8601 timestamp",
        }) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


@router.post("/api-keys", operation_id="settings_key_create", summary="Create API key", description="Generates a grape_-prefixed API key. Plaintext is returned exactly once; the DB stores the SHA-256 hash.")
@audited
def create_api_key(body: CreateApiKeyBody, user: dict = Depends(require_no_session_token)):
    """生成 grape_ 前缀 API key——明文仅返回一次，DB 存 SHA-256 hash。

    复用 auth_token.generate_api_token（Issue-45 方式 B 已有后端），
    补齐 Web UI 管理入口（Issue #69 验收标准）。
    """
    from src.kernel.auth_sdk.auth_token import generate_api_token

    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "Key 名称不能为空"})
    if len(name) > 64:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "Key 名称不能超过 64 字符"})

    valid_until = _normalize_api_key_expiry(body.valid_until)
    from datetime import datetime as _dt, timezone as _tz
    if _dt.fromisoformat(valid_until) <= _dt.now(_tz.utc):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "VALID_UNTIL_INVALID",
            "message": "valid_until 必须晚于当前时间",
        })
    result = generate_api_token(user["id"], name, valid_until=valid_until)
    if not result:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "生成 API Key 失败（同名 key 可能已存在）"})

    try:
        from src.domains.authz.service import upsert_subject
        upsert_subject(f"key:{result['id']}", kind="service",
                       accountable=str(user.get("id") or ""), origin="user")
    except Exception as exc:
        log.warning(f"API key subject upsert failed: id={result.get('id')} err={exc}")

    log.info(f"API key created: user={user['username']} id={result['id']} name={name}")
    return {
        "id": result["id"],
        "key": result["token"],       # 明文——仅此一次返回
        "name": name,
        "valid_until": valid_until,
        "subject_ref": f"key:{result['id']}",
        "permission_status": "ungranted",
        "message": "API Key 已生成，明文仅展示此次，请立即保存并配置权限",
    }

@router.get("/api-keys", operation_id="settings_keys", summary="List API keys", description="Lists the current user's API keys without plaintext (name + status + timestamps only).")
def list_api_keys(user: dict = Depends(require_no_session_token)):
    """列出当前用户的所有 API key（不含明文，仅展示名称+状态+时间）。"""
    from src.kernel.auth_sdk.auth_token import list_api_tokens, API_KEY_PREFIX, api_key_expired

    tokens = list_api_tokens(user["id"])
    # 一次取回当前用户全部 API Key 的绑定，避免按 Key 逐个查库（N+1）。
    by_ref: dict[str, list[dict]] = {}
    refs = [f"key:{t['id']}" for t in tokens]
    if refs:
        try:
            from src.api import authz_local
            for b in authz_local.list_bindings_for_subjects(refs):
                if (b.get("status") or "") == "active":
                    by_ref.setdefault(str(b.get("subject_ref") or ""), []).append(b)
        except Exception as exc:  # noqa: BLE001 - 状态展示失败不阻断密钥列表
            log.warning(f"api key grant status lookup failed: err={exc}")
    items = []
    for t in tokens:
        valid_until = t.get("valid_until") or None
        status = "permanent" if not valid_until else ("expired" if api_key_expired(valid_until) else "active")
        active = by_ref.get(f"key:{t['id']}", [])
        grant_count = len(active)
        granted_scopes = sorted({str(b.get("scope_ref") or "") for b in active if b.get("scope_ref")})
        items.append({
            "id": t["id"],
            "name": t["name"],
            "prefix": API_KEY_PREFIX + "••••",
            "created_at": normalize_event_time(t.get("created_at")),
            "last_used_at": normalize_event_time(t.get("last_used_at")) if t.get("last_used_at") else None,
            "valid_until": normalize_event_time(valid_until) if valid_until else None,
            "status": status,
            "grant_count": grant_count,
            "granted_scopes": granted_scopes,
            "permission_status": "granted" if grant_count else "ungranted",
        })
    return {"keys": items}

@router.delete("/api-keys/{key_id}", operation_id="settings_key_delete", summary="Revoke API key", description="Revokes an API key (soft delete, revoked=1); takes effect immediately and keeps audit.")
@audited
def revoke_api_key(key_id: int, user: dict = Depends(require_no_session_token)):
    """吊销 API key——软删除（revoked=1），立即失效，保审计。"""
    from src.kernel.auth_sdk.auth_token import revoke_api_token

    ok = revoke_api_token(user["id"], key_id)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "API Key 不存在或已吊销"})

    try:
        from src.domains.authz.service import set_subject_status
        set_subject_status(f"key:{key_id}", "disabled")
    except Exception as exc:
        log.warning(f"API key subject disable failed: id={key_id} err={exc}")

    log.info(f"API key revoked: user={user['username']} id={key_id}")
    return {"message": "API Key 已吊销，立即失效"}

@router.get("/notifications", operation_id="settings_notifications_get", summary="Get notification preferences", description="Returns notification preferences.")
def get_notifications(user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            # P4：repo_im_group_binding 在 runtime 域，删视图后走 lib 读
            from src.kernel.domain_read import runtime_lib as _rt_lib_imf
            _imf = _rt_lib_imf(foreign_only=True)
            if _imf is not None:
                row = _imf.read_one("repo_im_flags_latest", ())
            else:
                # repo_im_group_binding 归运行域：具名查询（任意拓扑）
                row = _rt.read_one_any("repo_im_flags_latest")
            auto_impl = bool(row[0]) if row else True
            notify = bool(row[1]) if row else True
        except Exception:
            auto_impl, notify = True, True
    return {
        "issues": True,
        "pr": True,
        "build": False,
        "release": True,
        "vod": auto_impl,
        "notifications_enabled": notify,
    }

class NotificationPrefs(BaseModel):
    issues: bool = True
    pr: bool = True
    build: bool = False
    release: bool = True
    vod: bool = False
    notifications_enabled: bool = True

@router.put("/notifications", operation_id="settings_notifications_update", summary="Update notification preferences", description="Updates notification preferences.")
@audited
def update_notifications(body: NotificationPrefs, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    _ai = 1 if body.vod else 0
    _nt = 1 if body.notifications_enabled else 0
    # P3-5h：repo_im_group_binding 在 runtime 域
    from src.kernel.domain_read import runtime_lib as _rt_lib_np
    from src.kernel import cross_write as _xw_np
    _np_done = False
    _rt_np = _rt_lib_np(foreign_only=True)
    if _rt_np is not None:
        _rt_np_ok = _rt_np
        _np_done = _xw_np.submit_if_lib(
            _rt_np_ok, "runtime", "repo_im_notifications_set", "repo-im-notify",
            {"auto_impl_enabled": _ai, "notify_enabled": _nt},
            lambda: _rt_np_ok.set_repo_im_notifications(_ai, _nt), log)
    if not _np_done:
        try:
            # repo_im_group_binding 归运行域：写走具名查询（任意拓扑，自提交）
            _rt.exec_any("repo_im_set_notifications", (_ai, _nt))
        except Exception as _e_np:
            log.warning(f"update_notifications: repo_im flags write failed: {_e_np}")
    return {"message": "通知偏好已更新", "prefs": body.model_dump()}

def _credential_state_fields(repo_key: str) -> dict:
    """Issue #6425：凭据页展示用的托管完整性字段（缺推送凭据 → 补绑入口）。"""
    try:
        from src.domains.mgmt.user.db import (
            managed_repo_credential_state, get_host_user_id,
            get_host_status, credential_state_fields)
        _st = managed_repo_credential_state(repo_key) or {}
    except Exception as e:
        from src.kernel.config import log as _log
        _log.warning(f"settings: credential state failed repo={repo_key}: {e}")
        return {}
    _fields = credential_state_fields(_st)
    _fields["host_user_id"] = str(get_host_user_id(repo_key) or "")
    # Issue #7037 CS1-11：与列表/托管列表同一份投影，否则同一行在列表读空串、
    # 在这里读 webhook_pending，同一条出参里 credential_complete=true 与
    # host_status=webhook_pending 自相矛盾。终态在 compose 里优先返回，
    # 「需管理员授权」仍会显性呈现。
    # 观察项 1：列表路径是「compose + 叠加实测健康态」，设置页只做 compose 时，对一行
    # 「库内 credential_expired 且凭据不齐备」的仓库，/repos/member 给 credential_expired、
    # 这里给 credential_missing——同一行两个答案。补齐叠加，口径与列表一致。
    # CS3-08：入参保留三态（None=判定不可用），不要用 bool() 把未知压成「不齐备」。
    from src.domains.mgmt.user.host_status import (
        apply_credential_health as _apply_host_health,
        compose as _compose_host_status,
    )
    _health_val = ""
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_bulk
        _health_val = (push_credential_health_bulk([repo_key]).get(repo_key) or {}
                       ).get("push_credential_health") or ""
    except Exception as _he:  # noqa: BLE001 - 健康投影失败按未知（不叠加）
        from src.kernel.config import log as _log_h
        _log_h.warning(f"settings: push credential health failed repo={repo_key}: {_he}")
    _fields["host_status"] = _apply_host_health(
        _compose_host_status(_st.get("complete"), str(get_host_status(repo_key) or "")),
        _health_val)
    return _fields


@router.get("/gitcode-repo/{owner}/{repo}", operation_id="settings_gitcode_repo_get", summary="Get repo GitCode config", description="Returns GitCode config for a specific repo.")
def get_gitcode_repo_config(owner: str, repo: str,
                            provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                            user: dict = Depends(require_no_session_token)):
    from src.api.deps import guard_repo_read as _guard_repo_read
    from src.kernel.repo_key import to_repo_key as _to_repo_key
    _guard_repo_read(user, "repo.settings.read", _to_repo_key(f"{owner}/{repo}"))
    # Issue #4246：仓库级读接口统一先做托管校验——未托管一律 403 code=unhosted。
    from src.domains.mgmt.repo_hosting import ensure_repo_hosted
    ensure_repo_hosted(owner, repo)
    # R25.7: 用 TokenResolver.resolve() 替换 get_repo_token_with_refresh，返回 level 供前端分级显示
    from src.kernel.token_resolver import TokenResolver
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    from src.kernel.repo_key import to_repo_key
    _rk = _resolve_repo_key(f"{owner}/{repo}", provider=provider)
    _provider = create_provider_from_repo_key(_rk)
    _resolve_result = TokenResolver(_provider).resolve(_rk)
    bot_token = _resolve_result.token
    _resolved_level = _resolve_result.level  # "session"/"repo_bot"/"global_bot"/"user"/""
    # D99：bot_username 默认值走来源链（平台卡 bot_identity/global bot/托管行），
    # 消灭 'devops-bot' 硬编码兜底（gitee 等平台配置页显示错误身份）
    from src.domains.mgmt.user.repo_manager import resolve_bot_username as _rbu_settings
    bot_username = _rbu_settings(_provider.provider_name) or ""
    target_key = _resolve_repo_key(f"{owner}/{repo}")
    repos = user_db.get_managed_repos(user["id"])
    for r in repos:
        if _resolve_repo_key(f'{r.get("repo_owner", "")}/{r.get("repo_name", "")}') == target_key:
            bot_username = r.get("bot_username", "") or bot_username
            break

    # R16.2.3: 返回仓库级 bot token 状态（Issue #4411：读口收敛到 _repo_credential_snapshot，
    # 健康状态与存在性必须同源，否则「有凭据」与「健康」两处会读出不同答案）
    _bot_token_status, _has_repo_bot_token = _repo_credential_snapshot(_rk)
    # Issue #6677：推送凭据健康（valid/expiring_soon/expired/denied/unknown + 到期/校验时间）。
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
        _push_health = push_credential_health_for_repo(_rk)
    except Exception as _phe:  # noqa: BLE001 - 投影失败按未知，不阻断设置页
        log.warning(f"settings: push credential health failed ({_rk}): {_phe}")
        _push_health = {}

    return {
        "devops_bot_token_exists": bool(bot_token),
        "has_repo_bot_token": _has_repo_bot_token,
        "resolved_token_level": _resolved_level,
        "bot_token_status": _bot_token_status,
        # Issue #4411：仓库维度凭据健康状态（ok/soon/expired/unknown/none，
        # 判定复用 credential_expiry；前端只渲染，不再自己算天数）
        "credential_health": _repo_credential_health(
            _rk, bot_token_status=_bot_token_status,
            has_credential=_has_repo_bot_token),
        "webhook_url": user_db.get_webhook_url() or "",
        "bot_username": bot_username,
        # Issue #6425：托管凭据完整性（缺推送凭据时给出缺失项，前端据此展示补绑入口）
        **_credential_state_fields(_rk),
        # Issue #6677：推送凭据健康投影（读取零上游调用）
        "push_credential_health": _push_health.get("push_credential_health") or "",
        "push_credential_source": _push_health.get("push_credential_source") or "",
        "expires_at": _push_health.get("expires_at") or "",
        "checked_at": _push_health.get("checked_at") or "",
    }

class GitCodeRepoConfig(BaseModel):
    bot_token: str = ""
    bot_username: str = "devops-bot"

@router.put("/gitcode-repo/{owner}/{repo}", operation_id="settings_gitcode_repo_update", summary="Update repo GitCode config", description="Updates GitCode config for a specific repo.")
@audited
def update_gitcode_repo_config(owner: str, repo: str, body: GitCodeRepoConfig,
                                     provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                                     user: dict = Depends(require_no_session_token)):
    # 将 Bot Token / Bot Username 存储到 managed_repos（webhook_token 由托管流程自动维护）
    from src.domains.mgmt.user.db import update_managed_repo_bot_token, update_managed_repo_bot_username
    from src.kernel.config import log as _log
    repo_key = _resolve_repo_key(f"{owner}/{repo}", provider=provider)
    from src.api.deps import check_repo_write_access as _check_repo_write
    _check_repo_write(user, repo_key, "repo.settings.write")
    # FR-20.5: 托管人/admin 权限校验——托管人(host_user_id)或 user_repos.is_admin 或 grape_accounts.role=admin
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
    _is_authorized = False
    if user.get("role", "") == "admin":
        _is_authorized = True
    else:
        try:
            with _sm_dl:
                _c = _sm_db.cursor()
                # 检查是否为该仓库的托管人
                _c.execute("SELECT host_user_id FROM managed_repos WHERE repo_key=? AND host_user_id=?",
                           (repo_key, user["id"]))
                if _c.fetchone():
                    _is_authorized = True
                else:
                    # 检查 user_repos.is_admin
                    _c.execute("SELECT is_admin FROM user_repos WHERE user_id=? AND repo_key=? AND is_admin=1",
                               (user["id"], repo_key))
                    if _c.fetchone():
                        _is_authorized = True
        except Exception:
            pass
    if not _is_authorized:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "无权限操作，请联系托管人或管理员"
        })
    def _assert_bot_username_free(name: str) -> None:
        """FR-12.3：bot 用户名与真人账号冲突检查（**写之前**做）。

        旧实现先 update_managed_repo_bot_token 再校验，冲突时返回 400，
        但令牌已经落库 —— 半写状态（2026-11-22 评审补强①）。
        """
        if not name:
            return
        from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
        try:
            with _sm_dl:
                _c = _sm_db.cursor()
                _c.execute("SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) "
                           "AND status=1 LIMIT 1", (name,))
                if _c.fetchone():
                    raise HTTPException(status_code=400, detail={
                        "code": 400, "error_code": "BOT_USERNAME_CONFLICT",
                        "message": f"Bot 用户名 '{name}' 与真人账号冲突，该用户的操作将被自循环过滤静默忽略"
                    })
        except HTTPException:
            raise
        except Exception:
            pass  # 查询失败不阻断

    _wf_warnings: list[str] = []
    _verified_login = ""
    _verified = False
    if body.bot_token and not _is_placeholder(body.bot_token):
        token = body.bot_token.strip()
        # FR-9.1: verify token 有效性（与 R15 同口径）
        from src.domains.mgmt.vcs import create_provider_from_repo_key
        _vcs_provider = create_provider_from_repo_key(repo_key)
        _bot_headers: dict = {}
        try:
            # Reuse the baseline header capture (#3386 verify_token_with_headers) so
            # the workflow verdict costs no extra /user round-trip.
            _verify = getattr(_vcs_provider, "verify_token_with_headers", None)
            if callable(_verify):
                _info, _bot_headers = _verify(token)
            else:
                _info = _vcs_provider.verify_token(token)
            _verified_login = str((_info or {}).get("login") or "").strip()
            _verified = True
        except Exception as _ve:  # noqa: BLE001 - 失败必须分档，不许折叠成通用 400
            # Issue #4411「保存并验证」：验证失败的**原因**必须可判定，且验证发生在
            # 写库之前——失败即未保存（不吞保存结果）。三档口径与
            # `bind_repo_bot_token`（PUT /repos/{owner}/{repo}/bot-token）对齐：
            #   401  → 401 CREDENTIAL_TOKEN_REJECTED_UPSTREAM（仓库凭据失效，含仓库名/端点）
            #   无状态码（provider 构造失败/网络）→ 502 TOKEN_VERIFY_UNAVAILABLE
            #   其余 4xx/5xx → 保留 400 TOKEN_INVALID（既有语义）
            from src.kernel.credential_errors import (
                CredentialErrorCode, as_repo_credential_error, credential_error_detail)
            _provider_name = repo_key.split(":", 1)[0] if ":" in repo_key else ""
            _rejected = as_repo_credential_error(
                _ve, provider=_provider_name, repo_key=repo_key)
            if _rejected is not None:
                raise HTTPException(status_code=401, detail=_rejected.detail())
            from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
            if not extract_http_status_from_exc(_ve):
                log.warning(f"settings: bot token verify channel failed for {repo_key}: "
                            f"{type(_ve).__name__}")
                raise HTTPException(status_code=502, detail=credential_error_detail(
                    CredentialErrorCode.TOKEN_VERIFY_UNAVAILABLE.value, _provider_name))
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "TOKEN_INVALID",
                "message": "Bot Token 无效，请检查后重试"
            })
        # Issue #4301: the settings page is the SECOND writer of the repository bot
        # token (the canonical one is PUT /repos/bot-token). Both entries must apply
        # the same workflow precheck, otherwise a bot bound here stays silent.
        from src.domains.mgmt.user.repo_manager import (
            parse_x_oauth_scopes as _parse_bot_scopes,
            workflows_probe_supported as _wf_probe_ok,
        )
        _wf_cap = None
        _provider_str = repo_key.split(":", 1)[0] if ":" in repo_key else ""
        _bot_scopes = _parse_bot_scopes(_bot_headers) if _bot_headers else None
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
        # 先校验最终会写下去的用户名（显式值优先，其次令牌所属账号），再写令牌
        _assert_bot_username_free((body.bot_username or _verified_login or "").strip())
        _result = update_managed_repo_bot_token(repo_key, token)
        if not _result.get("ok"):
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "REPO_NOT_FOUND",
                "message": "仓库不存在或写入失败"
            })
        # 存令牌顺手回填账号名：basic_password 平台（gitee）的 clone 用户名必须是
        # 令牌所属账号 login，让平台自己回答「我是谁」，不再要求用户手填。
        if _verified_login and not body.bot_username:
            body.bot_username = _verified_login
            _log.info(f"settings: bot username auto-filled from token owner: {_verified_login}")
        _log.info(f"settings: bot token updated for {repo_key} by user {user.get('id')}")
        # Issue #4301: persist the known capability for the chain-based diagnosis
        # (rc row, data-only, no DDL); unknown stays unpersisted on purpose.
        if _wf_cap is not None:
            try:
                from datetime import datetime, timezone
                from src.domains.insight.public import upsert_repo_credential_value as _rc_upsert
                _rc_upsert(repo_key, "workflows_write", "true" if _wf_cap else "false",
                           datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
                # Issue #4301 review F1/C3: same audit as the /repos/bot-token entry (see there).
                from src.domains.mgmt.auth.audit import log_audit as _log_audit
                _log_audit("repo_workflows_capability_set",
                           user_id=str((user or {}).get("id") or ""),
                           operator_id=str((user or {}).get("id") or ""),
                           detail={"repo_key": repo_key, "cred_type": "workflows_write",
                                   "capability": bool(_wf_cap), "source": "settings_gitcode_repo"})
            except Exception as _wfe:
                _log.warning(f"settings: persist workflows_write failed: {_wfe}")
        # Issue #4411：到期信息 data-only 落既有 rc 行（复用 #4301 workflows_write
        # 同款写法：不新增表、不新增列、不迁移）。平台不提供到期信息（GitHub PAT）
        # 时跳过——健康状态会如实报 none，不猜测 ok。
        try:
            _exp_meta = _vcs_provider.token_expiry(token) or {}
        except Exception:  # noqa: BLE001 - 取不到到期信息不影响保存
            _exp_meta = {}
        _exp_at = str(_exp_meta.get("expires_at") or "")
        if _exp_at:
            try:
                from datetime import datetime, timezone
                from src.domains.insight.public import upsert_repo_credential_value as _rc_upsert
                _rc_upsert(repo_key, "expires_at", _exp_at,
                           datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
            except Exception as _exp_e:  # noqa: BLE001 - 到期投影失败不阻断保存
                _log.warning(f"settings: persist expires_at failed: {_exp_e}")
    else:
        _result = {"ok": True, "warning": "", "related_repos": []}
    if body.bot_username:
        # 冲突校验已在上面的写令牌之前完成（无令牌、只改用户名时在此校验）
        if not (body.bot_token and not _is_placeholder(body.bot_token)):
            _assert_bot_username_free(body.bot_username.strip())
        update_managed_repo_bot_username(repo_key, body.bot_username)
    # FR-20.11: 返回 warning + related_repos
    _response: dict = {"message": "GitCode Repo 配置已更新"}
    # Issue #4411「保存并验证」回执：让前端能明确区分「保存成功且已通过上游验证」与
    # 「保存成功但本次没带新凭据」，不必靠猜。敏感值不回显（只有 login 与状态）。
    _response["verified"] = bool(_verified)
    if _verified_login:
        _response["verified_login"] = _verified_login
    _response["credential_health"] = _repo_credential_health(repo_key)
    if _result.get("warning"):
        _response["warning"] = _result["warning"]
    _scope_warnings = list(_wf_warnings)
    if _result.get("related_repos"):
        _scope_warnings.append(
            f"该 Token 变更将影响 {len(_result['related_repos'])} 个关联仓库的跨仓信任域")
    if _scope_warnings:
        _response["scope_warnings"] = _scope_warnings
    # Issue #6425：补绑仓库级 Token 后重算托管完整性（清 credential_missing）。
    try:
        from src.domains.mgmt.user.db import reconcile_credential_host_status as _recon
        _st = _recon(repo_key) or {}
        _response["is_hosted"] = bool(_st.get("complete"))
        _response["credential_complete"] = bool(_st.get("complete"))
        _response["missing"] = _st.get("missing", [])
    except Exception as _re:
        _log.warning(f"settings: reconcile host status failed repo={repo_key}: {_re}")
    return _response

@router.get("/oauth", operation_id="settings_oauth_get", summary="Get GitCode OAuth config", description="Returns whether GitCode OAuth is configured (client id/redirect uri; secret masked).")
def get_oauth_config(user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import get_meta_value

    # Issue #3054 P1-1：configured 与运行时同源（渠道表加密列），不再看 meta
    from src.domains.mgmt.auth.providers import channel_configured

    return {
        "gitcode_oauth_client_id": channel_configured("gitcode"),
        "gitcode_oauth_redirect_uri": get_meta_value("oauth_gitcode_redirect_uri"),
    }

class OAuthConfig(BaseModel):
    gitcode_oauth_client_id: str = ""
    gitcode_oauth_client_secret: str = ""
    gitcode_oauth_redirect_uri: str = ""

@router.put("/oauth", operation_id="settings_oauth_update", summary="Update GitCode OAuth config", description="Updates the GitCode OAuth client config.")
@audited
def update_oauth_config(body: OAuthConfig, user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import set_meta_value

    # Issue #3054 P1-1：client_id/secret 只落渠道表加密列，明文 secret 不写 meta
    if body.gitcode_oauth_client_id or body.gitcode_oauth_client_secret:
        from src.domains.mgmt.admin.config_store import save_oauth_credentials

        save_oauth_credentials({
            "gitcode_oauth_client_id": body.gitcode_oauth_client_id,
            "gitcode_oauth_client_secret": body.gitcode_oauth_client_secret,
        })
    if body.gitcode_oauth_client_id:
        set_meta_value("oauth_gitcode_client_id", body.gitcode_oauth_client_id)
    if body.gitcode_oauth_redirect_uri:
        set_meta_value("oauth_gitcode_redirect_uri", body.gitcode_oauth_redirect_uri)
    return {"message": "OAuth 配置已更新"}

class GitHubOAuthConfig(BaseModel):
    github_oauth_client_id: str = ""
    github_oauth_client_secret: str = ""
    github_oauth_redirect_uri: str = ""

@router.get("/oauth-github", operation_id="settings_oauth_github_get", summary="Get GitHub OAuth config", description="Returns GitHub OAuth configuration status (secret masked).")
def get_github_oauth_config(user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import get_meta_value
    from src.domains.mgmt.auth.providers import channel_configured

    return {
        "github_oauth_client_id": channel_configured("github"),
        "github_oauth_redirect_uri": get_meta_value("oauth_github_redirect_uri"),
    }

@router.put("/oauth-github", operation_id="settings_oauth_github_update", summary="Update GitHub OAuth config", description="Updates the GitHub OAuth client config.")
@audited
def update_github_oauth_config(body: GitHubOAuthConfig, user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import set_meta_value

    # Issue #3054 P1-1：同 /oauth —— 凭据只落渠道表加密列
    if body.github_oauth_client_id or body.github_oauth_client_secret:
        from src.domains.mgmt.admin.config_store import save_oauth_credentials

        save_oauth_credentials({
            "github_oauth_client_id": body.github_oauth_client_id,
            "github_oauth_client_secret": body.github_oauth_client_secret,
        })
    if body.github_oauth_client_id:
        set_meta_value("oauth_github_client_id", body.github_oauth_client_id)
    if body.github_oauth_redirect_uri:
        set_meta_value("oauth_github_redirect_uri", body.github_oauth_redirect_uri)
    return {"message": "GitHub OAuth 配置已更新"}

# Issue #473 范围参数合法值（PR #668 审查修复）：Literal 校验——非法值 422，
# 不再静默回落全量（QA Nice-to-have）。空串=默认全量口径（与前端不传参一致）。
# 参数名 range 遮蔽 Python 内置（QA Nice-to-have）：与既有 type 参数同风格保留，
# 本文件无内置 range() 调用（AST 扫描确认），仅函数内作用域无实际冲突。
RTRange = Literal["", "all", "repo", "user"]

@router.get("/agent-runtimes", operation_id="settings_agent_runtimes", summary="List agent runtimes", description="Lists agent executors from DB with derived health and unique instance_name. Visibility: global + personal (owner=current user) + repo-level of repos the user belongs to. Supports pagination via page/page_size query params. Issue #277: repo param filters repo-scoped engines to only the current repo. Issue #472: q/type/scene/tag params apply search/filters server-side over the full visible set (not just the current page) and the response carries health_stats (total + health distribution over the whole filtered result) so the stats bar reflects the overall search result, decoupled from pagination. Issue #473: range param narrows the viewing scope - empty/all (default, full visibility), repo (repo scope only), user (current user's user-scope + own local engines); invalid range values are rejected with 422.")
def get_agent_runtimes(user: dict = Depends(require_org_member_or_platform_admin), page: int = 1, page_size: int = 0,
                       scope: str = "", repo: str = "", range: RTRange = "",
                       q: str = "", type: str = "", scene: str = "", tag: str = ""):
    """从 DB 读取 Agent 执行引擎列表，含健康态派生与唯一引擎名（instance_name）。

    可见性（按当前登录用户）：全局 + 个人（owner=当前用户）+ 我所在仓库的仓库级（仓库所有成员可见，不只 owner）。
    派生字段：instance_name / worker_name / worker_ip / scope / owner（见 runtime-admin-two-view-design.md §7）。

    分页（Issue #185）：page/page_size 为可选参数。
    - page_size=0 或不传 → 返回全量（向后兼容旧调用方）
    - page_size>0 → 返回 {runtimes: [...page slice...], total: N, page: P, page_size: S}
    可见性过滤在应用层完成（依赖 credential scope + 用户仓库列表），无法纯 SQL 分页，
    因此先全量过滤再切片——total 为过滤后总数。

    筛选（Issue #472 全局口径）：q/type/scene/tag 在分页切片前对全量可见集过滤
    （谓词与原前端 _filterEngines 一致），health_stats 为筛选后整体搜索结果的
    健康分布（total + online/recently_lost/offline/about_to_gc）——统计栏与分页解耦。

    Issue #277 数据隔离：repo 参数非空时，repo scope 引擎仅返回该仓库的引擎，
    避免跨仓库看到其他仓库的 worker 设备和引擎。

    Issue #338：个人组织视图下，个人归属 worker 设备（scope=user 且 owner=当前用户）
    不受凭据创建时绑定的 org_id 隔离（与 dashboard 个人组织视图语义一致）。

    Issue #473 范围筛选：range 参数收窄查看范围——空/all=全量口径（默认），
    repo=仅 repo scope（配合 repo 参数复用 #277 收窄到当前仓库），
    user=仅当前登录用户名下 user scope（含 owner=当前用户的本机引擎）。
    """
    from src.domains.mgmt.user import db as user_db
    from src.domains.runtime.public import instance_name
    from src.kernel.session_manager import db, db_lock
    # Issue #4349：engine_uid 比对结果（DB 行 uid vs 引擎上报 uid）的 stale 报告源
    # ——v2 claim/heartbeat 解析失效时的进程内 TTL 注册表（runtime 域 stale_uid）。
    from src.domains.runtime.engine import stale_uid as _stale_uid
    _stale_reps_cache: dict = {}

    def _stale_reps_for(cid: int) -> list:
        """同凭据多引擎行共享一次快照（列表页 N 引擎 × 1 次注册表扫描）。"""
        if cid not in _stale_reps_cache:
            try:
                _stale_reps_cache[cid] = _stale_uid.reports_for_credential(cid)
            except Exception:
                _stale_reps_cache[cid] = []
        return _stale_reps_cache[cid]

    uid = str(user.get("id") or "")
    uname = user.get("username") or ""
    user_repos = {r["full_name"] for r in (user_db.get_user_repos(uid) if uid else [])}

    # Issue #4917：角色标签修改权限（读能力位）与写鉴权共用同一纯判定。
    # 同一凭据 org 的成员角色在本次列表内只查一次，避免逐引擎重复访问 org_db。
    _tag_perm_org_role: dict = {}

    def _cred_org_role(org_id: str) -> str:
        # 与 user_can_edit_runtime_tags 共用同一解析/缓存/降级口径
        return resolve_user_org_role(user, org_id, _tag_perm_org_role)

    # 获取全部有效用户名，用于判断已删除用户的本地引擎
    valid_users = set()
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT username FROM grape_accounts")  # D32-补丁
            valid_users = {r[0] for r in c.fetchall()}
        except Exception:
            pass

    # 凭据映射 + 可见性过滤（共享 helper，Issue #185 审查修复）
    # Issue #277 数据隔离：repo 参数非空时，repo scope 仅返回当前仓库的引擎
    cred_map = _build_cred_map(db, db_lock, include_owner=uname)
    _visible_credential = _make_visible_credential_fn(uname, user_repos, repo_filter=repo)

    # Issue #5294：开关开启（disable_recognize_local_engine / GRAPE_DISABLE_LOCAL_ENGINE）
    # → 引擎列表与以其为源的设备视图（agent-runtimes / runtime-devices）零本机直连行。
    # 历史行仍在库中（可回退），仅在本出口不识别、不下发。
    cached = _hide_local_engine_runtimes(user_db.get_agent_runtimes(scope=None))
    # Issue #512：出口统一归一——last_seen_at/updated_at 与心跳链路同为 UTC ISO（带 +00:00）。
    # normalize_event_time 幂等：带 offset 值原样通过；MySQL 存量 naive CST 值按 CST 语义
    # 归一为 UTC（兜底未迁移/残留脏行，避免前端与健康判定 8h 偏差）
    for _rt in cached:
        # 空值保持原样（None/""），非空值归一为 UTC ISO（normalize_event_time 幂等）
        _rt_last = _rt.get("last_seen_at")
        _rt["last_seen_at"] = normalize_event_time(_rt_last) if _rt_last else _rt_last
        _rt_upd = _rt.get("updated_at")
        _rt["updated_at"] = normalize_event_time(_rt_upd) if _rt_upd else _rt_upd
    _org_id = user.get("org_id", "")
    # 判断当前组织是否是个人组织（个人组织显示 global 引擎，非个人组织严格隔离）
    _is_personal_org = False
    if _org_id:
        from src.domains.mgmt.user.org_db import is_org_personal
        _is_personal_org = is_org_personal(_org_id)
    _filter_org_id = "" if _is_personal_org else _org_id
    # Issue #3167：可见性比较统一字符串口径（历史 integer org_id 行与 TEXT 用户
    # org_id 同权），端点内预计算一次，避免逐行转换。
    _org_self_key = _org_key(_org_id)
    _org_filter_key = _org_key(_filter_org_id)
    now = __import__("time").time()
    visible_runtimes = []
    for rt in cached:
        # 组织隔离：
        # 非个人组织：只显示 org_id 匹配的引擎（不含 global org_id=''）
        # 个人组织：只显示 org_id=''（全局/本机）和 org_id=自身个人组织的引擎，
        #           不显示其他非个人组织的引擎
        # 注册链把无组织写成 int 0 → TEXT 列落 '0'（与本机引擎行的 '' 同语义）。
        # Issue #3167：_org_key 统一归一（哨兵族 ''/'0'/'None'/0/None 一律折叠 ''），
        # 不归一时个人组织视图把 '0' 当「别的组织」跳过 → 沙箱云引擎全部不可见
        # （aw11 E-02 实测：个人组织视图下 13-18 行全被 org 过滤吃掉）。
        rt_org_id = _org_key(rt)
        if _filter_org_id:
            # 非个人组织：严格 org_id 隔离
            # Issue #371：repo scope 引擎豁免——切换为仓库级后 org_id 可能对齐到仓库所属组织
            # （与当前查看组织不同），但仓库级设备对仓库成员可见（#277 仓库隔离口径），
            # 可见性最终由 _visible_credential 的 repo_key in user_repos 判定收敛，不越权。
            # Issue #2265：org_id='' 的 global 引擎是平台共享资源，团队组织也应可见；
            # 仅隔离属于其它组织的引擎。repo scope 维持既有豁免。
            if rt_org_id and rt_org_id != _org_filter_key:
                _cred_early = cred_map.get(rt.get("credential_id") or 0) or {}
                _own_personal = (_cred_early.get("scope") == "user"
                                 and (_cred_early.get("owner_name") or "") == uname)
                if _cred_early.get("scope") != "repo" and not _own_personal:
                    continue
        elif _is_personal_org and rt_org_id and rt_org_id != _org_self_key:
            # Issue #338：个人归属 worker 引擎（凭据 scope=user 且 owner=当前用户）
            # 不受凭据创建时绑定的 org_id 隔离——归属判断以 _visible_credential 为准
            # （与 dashboard 个人组织视图 "global + 自己的 user scope worker" 语义一致）
            # repo scope 设备只在创建它的组织下可见，不在个人组织下跨组织展示
            _cred_early = cred_map.get(rt.get("credential_id") or 0) or {}
            _own_user_worker = (_cred_early.get("scope") == "user"
                                and (_cred_early.get("owner_name") or "") == uname)
            if not _own_user_worker:
                # 个人组织：跳过其他非个人组织（org_id != '' 且不是自己）的引擎
                # 但需要检查该 org 是否是个人组织——如果是个人组织则不跳过
                from src.domains.mgmt.user.org_db import is_org_personal
                if not is_org_personal(rt_org_id):
                    continue
        rt["health"] = _runtime_health(rt, now)
        # Issue #5326：引擎级「是否参与广播」开关回显（默认 1）。所有登录用户可读，
        # 无写权限时前端只读展示当前状态。
        try:
            rt["broadcast_enabled"] = int(rt.get("broadcast_enabled", 1))
        except (TypeError, ValueError):
            rt["broadcast_enabled"] = 1
        cid = rt.get("credential_id") or 0
        cred = cred_map.get(cid) or {"name": "", "device_name": "", "scope": "global",
                                     "owner_name": "", "owner_id": "", "last_ip": ""}
        if not _visible_credential(cid, cred["scope"], cred["owner_name"], cred["owner_id"], from_repo_key(cred.get("repo_key", "")), cred.get("repo_keys") or ()):
            continue
        # Issue #4917：逐条下发角色标签修改能力位（缺省 false 由前端保守处理）。
        # 判定与写接口共用 user_can_edit_runtime_tags，禁止第二套口径。
        _cred_org = str(cred.get("org_id") or "")
        rt["can_edit_tags"] = user_can_edit_runtime_tags(
            user, cid, owner_name=str(cred.get("owner_name") or ""),
            org_id=_cred_org, org_role=_cred_org_role(_cred_org))
        if cid == 0:
            # Issue #4807：本机直连行只有「已安装」才是真实引擎。未安装/已卸载的残留行
            # 与建库默认种子锚行同样落库（installed=0），此处不得进引擎列表——隐藏判据
            # 只认 installed，不看健康态；DB 行保留（不物理删除），重新探测后 installed
            # 回正，同一行自动恢复（id 稳定）。
            if not rt.get("installed"):
                continue
            # 本机引擎行可能绑定了已删除用户的 owner_id，需校验用户是否仍存在
            rt_owner = (rt.get("owner_id") or "").strip()
            if rt_owner and rt_owner not in valid_users:
                # 对应用户已删除 → 引擎不展示，标记 health=user_deleted 供排查
                log.info(f"agent-runtimes: skipping local engine '{rt['name']}' owned by deleted user '{rt_owner}'")
                continue
        if cred.get("status") == "revoked":
            # 设备已吊销 → 引擎不再展示（与 Workers 视图只列 active 一致）；
            # DB 行保留 offline，避免历史会话/任务绑定的 runtime_id 悬空
            continue
        rt["instance_name"] = instance_name(rt["name"], cred["device_name"], cid)
        rt["worker_name"] = cred["name"]
        # AIShell 显示名（2026-10-13）：display_name 在此经 to_display 生效；name 只在本段
        # 暂存展示形，供下方沙箱平台段读取复合名 platform（那里仍按原始冒号分段），最终
        # name 由 canonical 归一覆盖——前端读 rt.name 得到的是 canonical 引擎键。
        from src.domains.runtime.public import to_display
        _rt_name_raw = rt.get("name") or ""
        rt["display_name"] = to_display(rt.get("display_name") or _rt_name_raw)
        rt["name"] = to_display(_rt_name_raw)
        rt["worker_ip"] = cred["last_ip"]
        # 本机直连（cid=0）：owner/scope 取引擎自身 DB 值，不继承空凭据默认值
        if cid == 0:
            rt["owner"] = cred["owner_name"]
            rt["scope"] = rt.get("scope", cred["scope"]) or "global"
            # 本机直连引擎的 worker_name/device_name 用 host_name（区分多台主控机）
            _hn = rt.get("host_name") or ""
            if _hn:
                rt["worker_name"] = _hn
                rt["worker_ip"] = "127.0.0.1"
        else:
            rt["owner"] = cred["owner_name"]
            rt["scope"] = cred["scope"]          # 引擎 scope 随 worker（凭据）一致
            rt["repo_key"] = from_repo_key(cred.get("repo_key", ""))
        rt["is_local"] = (cid == 0)          # 本机直连（credential_id=0，恒 direct），前端分组/标签用
        rt["spec"] = cred.get("spec") or ""
        # Issue #4349：engine_uid 比对结果——DB 行 engine_uid vs 引擎上报 uid。
        # stale 报告来自 v2 claim/heartbeat 解析失效时的进程内 TTL 注册表；
        # 报告尽力关联的 runtime 行（claim/heartbeat 回退 id）标 stale，无报告
        # 或未关联到本行 → matched。详情端点（get_agent_runtime_detail）复用
        # 本函数，前端引擎详情弹窗据此展示 stale 标记（RuntimesView.vue）。
        rt["engine_uid_stale_reports"] = _stale_reps_for(cid)
        rt["engine_uid_status"] = ("stale" if any(
            rt.get("id") in (rep.get("runtime_ids") or [])
            for rep in rt["engine_uid_stale_reports"]) else "matched")
        # Issue #2133：spawn_failed 时间窗降级 / 场景解绑恢复入口（前端 degraded 高亮 + 一键加回）
        rt["spawn_fail_degraded"] = bool(rt.get("spawn_fail_degraded_at"))
        rt["detached_from_scenes"] = bool(rt.get("detached_from_scenes_at"))
        # [沙箱迁移 i7] 沙箱 worker 提供的引擎：附平台/模板（卡片与详情展示+筛选用）。
        # 判定（三路取或）：① 凭据 cred_type='sandbox' ② runtime_info.platform 非空
        # ③ 引擎名解析平台（四段制 {engine}:{template}:{platform}:{provider_id} 第3段 /
        #    存量三段式 {engine}:{platform}:{provider_id} 第2段）。
        _sb_cred = cred_map.get(cid) or {}
        try:
            import json as _json_sb
            _ri = _json_sb.loads(rt.get("runtime_info") or "{}") if isinstance(rt.get("runtime_info"), str) else (rt.get("runtime_info") or {})
        except Exception:
            _ri = {}
        _ri_platform = (_ri.get("platform") or "").strip() if isinstance(_ri, dict) else ""
        _name_platform = ""
        _name_parts = (rt.get("name") or "").split(":")
        # [B5] 引擎名白名单派生自 descriptor（sandbox_installable 引擎的 canonical id
        # 与箱内 CLI 名 aishell 两面）——写侧归一后复合名首段是 canonical，只认 CLI 名
        # 会让 hwcloud:... 行漏判；比对前先把首段按同一 meta 归一到 canonical。
        from src.domains.runtime.engine.instances import canonical_engine_exact as _canon_seg
        from src.domains.runtime.engine.descriptor import get_registry as _engine_reg
        _name_engine = _canon_seg(_name_parts[0]) or _name_parts[0].strip().lower()
        if _name_parts and _name_engine in _engine_reg().sandbox_engine_names():
            if len(_name_parts) >= 4:
                _name_platform = _name_parts[2]
            elif len(_name_parts) == 3:
                _name_platform = _name_parts[1]
        if (_sb_cred.get("cred_type") or "worker") == "sandbox" or _ri_platform or _name_platform:
            rt["is_sandbox"] = True
            # [展示语义 i7 用户裁定] sandbox_platform = Provider 名（runtime_info.provider_name 优先）
            _ri_provider = (_ri.get("provider_name") or "").strip() if isinstance(_ri, dict) else ""
            rt["sandbox_platform"] = _ri_provider or _ri_platform or _name_platform or (_sb_cred.get("platform") or "")
            rt["sandbox_platform_tech"] = _ri_platform or _name_platform or (_sb_cred.get("platform") or "")
            rt["platform_enabled"] = _sb_cred.get("platform_enabled", None)
            rt["sandbox_template"] = (_ri.get("template_name") or _ri.get("template_id") or "") if isinstance(_ri, dict) else ""
        else:
            rt["is_sandbox"] = False
            rt["sandbox_platform"] = ""
            rt["sandbox_platform_tech"] = ""
            rt["sandbox_template"] = ""
        # B5 (Issue #257): worker 版本是否落后（服务端最新版本 vs worker 上报版本）
        try:
            from src.kernel.worker_package import worker_code_version, normalize_worker_version
            _latest_wv = worker_code_version()
            _worker_wv = rt.get("worker_version", "")
            if _latest_wv and _worker_wv:
                rt["worker_version_stale"] = normalize_worker_version(_latest_wv) != normalize_worker_version(_worker_wv)
            else:
                rt["worker_version_stale"] = False
        except Exception:
            rt["worker_version_stale"] = False
        # 引擎健康分（Issue #134 展示增强）
        # Issue #498: 透出统一异常口径（health_abnormal/health_reason）与自愈留痕
        # （最近失败时间/衰减窗口有效失败数），前端两口径一致呈现、异常原因可见
        try:
            from src.domains.runtime.public import get_health_score
            _hd = get_health_score(rt["id"])
            rt["health_score"] = _hd.get("health_score")
            rt["health_total_tasks"] = _hd.get("total_tasks", 0)
            rt["health_failed_tasks"] = _hd.get("failed_tasks", 0)
            rt["health_failed_tasks_effective"] = _hd.get("failed_tasks_effective", 0)
            rt["health_consecutive_failures"] = _hd.get("consecutive_failures", 0)
            rt["health_heartbeat_alive"] = _hd.get("heartbeat_alive")
            rt["health_last_failure_at"] = _hd.get("last_failure_at", "")
            rt["health_abnormal"] = _hd.get("health_abnormal", False)
            rt["health_reason"] = _hd.get("health_reason", "")
        except Exception:
            rt["health_score"] = None
        # 引擎标签（event-dispatch-redesign-v2.md §2.5）
        try:
            # engine_capabilities 归运行域：具名查询（任意拓扑）
            rt["tags"] = [{"tag": r[0], "priority": r[1], "enabled": bool(r[2])} for r in
                          _rt.read_all_any("engine_cap_flags", (rt["id"],))]
        except Exception:
            rt["tags"] = []
        # Issue #7041：出口归一（读时兜底，不回写库）——以 engines meta 的
        # canonical/aliases 为唯一真值源，不用前缀推断、不看 page_type。
        # 未命中时 engine 置空、name 保留原值（fail-closed）；复合名的 uid/身份段
        # 只留在 instance_name/engine_uid，name 收敛为 canonical 引擎键。
        from src.domains.runtime.engine.instances import canonical_engine_of_runtime
        _rt_engine = canonical_engine_of_runtime(_rt_name_raw, rt.get("runtime_info"))
        rt["engine"] = _rt_engine
        rt["name"] = _rt_engine or _rt_name_raw
        visible_runtimes.append(rt)

    # 设备级视图（共享 helper，Issue #185 审查修复：消除重复代码）
    # org_id 过滤 cred_map 和 cached（与 runtime-devices 端点一致，防止闪现其他组织设备）
    # Issue #371：非个人组织严格隔离分支为 repo scope 增加豁免（与 #338 个人组织分支同口径），
    # repo scope 设备对仓库成员可见，可见性由 _visible_credential 的 repo_key in user_repos 收敛。
    _devices_cred_map = cred_map
    _devices_cached = cached
    if _filter_org_id:
        _devices_cred_map = {k: v for k, v in cred_map.items()
                             if not _org_unassigned(v) and _org_key(v) == _org_filter_key
                             or v.get("scope") == "repo"}
        _devices_cached = [rt for rt in cached if not _org_key(rt) or _org_key(rt) == _org_filter_key
                           or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
    elif _is_personal_org:
        # 个人组织：只保留 org_id=''（全局）和 org_id=自身 的凭据/引擎；
        # Issue #338：个人归属 worker 设备（scope=user 且 owner=当前用户）不受
        # 凭据创建时绑定的 org_id 隔离（可见性由 _visible_credential 的 owner 判定收敛）
        # Issue #430：repo scope 设备豁免（与 #371 非个人组织分支同口径）——
        # 切换为仓库级后 org_id 对齐到仓库所属组织（可能是其他用户的个人组织），
        # 仓库级设备对仓库成员可见，可见性由 _visible_credential 的 repo_key in
        # user_repos 判定收敛，不越权。
        _devices_cred_map = {k: v for k, v in cred_map.items()
                             if _org_unassigned(v) or _org_key(v) == _org_self_key
                             or v.get("scope") == "repo"
                             or (v.get("scope") == "user" and (v.get("owner_name") or "") == uname)}
        _devices_cached = [rt for rt in cached if _org_key(rt) in ("", _org_self_key)
                           or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
    devices = _build_runtime_devices(db, db_lock, _devices_cred_map, _visible_credential,
                                     valid_users, _devices_cached, now)

    # Issue #473 范围筛选：全部（默认，现有全量口径）/ 仓库（仅 repo scope，配合 repo 参数
    # 复用 #277 口径收窄到当前仓库）/ 个人（仅当前用户 user scope + 本人本机引擎）。
    # 先范围再 scope 标签再分页；吊销设备在可见性阶段已排除（#417）。
    if range:
        visible_runtimes = [rt for rt in visible_runtimes
                            if _rt_in_range(rt.get("scope") or "global", rt.get("owner") or "",
                                            bool(rt.get("is_local")), range, uname,
                                            local_owner=rt.get("owner_id") or "")]
        devices = [d for d in devices
                   if _rt_in_range(d.get("scope") or "global", d.get("owner") or "",
                                   (d.get("credential_id") or 0) == 0, range, uname,
                                   local_owner=d.get("local_owner_id") or "")]

    # scope 筛选（服务端过滤）
    if scope:
        if scope == "local":
            visible_runtimes = [rt for rt in visible_runtimes if rt.get("is_local")]
        else:
            visible_runtimes = [rt for rt in visible_runtimes
                                if (rt.get("scope") or "global") == scope]

    # 返回所有可见引擎的 scope 分布（供前端生成筛选标签，不依赖当前页数据）
    _avail_scopes = list(set(
        ("local" if rt.get("is_local") else (rt.get("scope") or "global"))
        for rt in visible_runtimes
    ))

    # Issue #472 全局口径：筛选标签（类型/场景/标签）从全量可见集派生（分页/筛选后不消失）
    _avail_types = list(set(_engine_type_of(rt) for rt in visible_runtimes if _engine_type_of(rt)))
    _avail_scenes = sorted({s for rt in visible_runtimes for s in (rt.get("scene_tags") or []) if s})
    # 角色停用 vs 未配置（2026-11-24 用户裁定「把已停用展示出来」）：
    # 两种状态在派发上都是不可选，但「配过又全关掉」必须区别于「从没配过」。
    _rc_inv: dict = {}
    try:
        # 独立别名：本函数内 `_rt` 已被 `for _rt in cached:` 的循环变量遮蔽成 dict
        from src.domains.runtime import public as _rt_role_counts
        # 只统计当前可见引擎（避免无 WHERE 全表聚合，架构守护 M2）
        _rc_inv = _rt_role_counts.role_caps_inventory(
            [int(rt.get("id") or 0) for rt in visible_runtimes]) or {}
    except Exception as _rc_e:  # noqa: BLE001
        log.warning(f"settings: role_caps_inventory failed: {_rc_e.__class__.__name__}: {_rc_e}")
    for rt in visible_runtimes:
        _st = _rc_inv.get(int(rt.get("id") or 0)) or {}
        rt["roles_disabled"] = bool(_st.get("total")) and not bool(_st.get("enabled"))

    _avail_tags = sorted({t for rt in visible_runtimes for t in (rt.get("agent_tags") or []) if t})

    # Issue #472 全局口径：q/type/scene/tag 在分页切片前对全量可见集过滤
    # （谓词与原前端 _filterEngines 一致，搜索作用于整体结果而非当前页）
    _q = (q or "").strip().lower()
    if _q:
        visible_runtimes = [rt for rt in visible_runtimes if _q in " ".join([
            str(rt.get("alias") or ""), str(rt.get("instance_name") or ""),
            str(rt.get("name") or ""), str(rt.get("worker_name") or ""),
            str(rt.get("owner") or ""), str(rt.get("host_name") or ""),
            " ".join(rt.get("agent_tags") or []),
            " ".join(rt.get("local_skills") or []),
        ]).lower()]

    # Issue #4952：facets = q/scope/range 之后、type/scene/tag 过滤与分页切片之前的
    # 全量可见集去重结果（类型/场景/标签）。与 health_stats 同响应 piggyback，
    # 前端据此渲染筛选档位；不受已选 type/scene/tag 影响，避免选中后档位自消失。
    facets = {
        "types": sorted({_engine_type_of(rt) for rt in visible_runtimes if _engine_type_of(rt)}),
        "scenes": sorted({s for rt in visible_runtimes for s in (rt.get("scene_tags") or []) if s}),
        "tags": sorted({t for rt in visible_runtimes for t in (rt.get("agent_tags") or []) if t}),
    }
    if type:
        # 类型过滤用 _engine_type_of 规范化后精确匹配（原 `_tlow in name` 子串
        # 匹配会让 "aishell" 筛选带出 aishell-dsh——与派发侧 includes 误命中
        # 同族问题，2026-11-06 页面验收发现）。type 值本身即 _engine_type_of 派生。
        _tlow = type.lower()
        visible_runtimes = [rt for rt in visible_runtimes
                            if _engine_type_of(rt).lower() == _tlow]
    if scene:
        _scenes = [s.strip().lower() for s in scene.split(",") if s.strip()]
        visible_runtimes = [rt for rt in visible_runtimes
                            if any((s in [str(x).lower() for x in (rt.get("scene_tags") or [])])
                                   for s in _scenes)]
    if tag:
        _tags = [t.strip().lower() for t in tag.split(",") if t.strip()]
        visible_runtimes = [rt for rt in visible_runtimes
                            if any((t in [str(x).lower() for x in (rt.get("agent_tags") or [])]
                                    or "all" in [str(x).lower() for x in (rt.get("agent_tags") or [])])
                                   for t in _tags)]

    # Issue #472 全局口径：统计栏数据源 = 筛选后整体搜索结果的健康分布（与分页解耦）
    health_stats = _health_stats(visible_runtimes)

    # Issue #185: 分页（page_size>0 时对 visible_runtimes 切片，total 为过滤后总数）
    # [B6 尾/C08-A2] 每行 annotate page_type（单源派生）——前端三页类型归并/水印图
    # 读此字段，不再 includes 名字归并（dashboard/autopilot/runtimes 零引擎名判定）。
    for rt in visible_runtimes:
        rt["page_type"] = _engine_type_of(rt)
    total_runtimes = len(visible_runtimes)
    if page_size and page_size > 0:
        _page = max(page, 1)
        _offset = (_page - 1) * page_size
        paged_runtimes = visible_runtimes[_offset:_offset + page_size]
        _attach_engine_models(paged_runtimes)  # Issue #865：附加配置模型/最近使用模型
        return {"runtimes": paged_runtimes, "devices": devices,
                "total": total_runtimes, "page": _page, "page_size": page_size,
                "avail_scopes": _avail_scopes, "avail_types": _avail_types,
                "avail_scenes": _avail_scenes, "avail_tags": _avail_tags,
                "facets": facets, "health_stats": health_stats}
    _attach_engine_models(visible_runtimes)  # Issue #865：附加配置模型/最近使用模型
    return {"runtimes": visible_runtimes, "devices": devices, "total": total_runtimes,
            "avail_scopes": _avail_scopes, "avail_types": _avail_types,
            "avail_scenes": _avail_scenes, "avail_tags": _avail_tags,
            "facets": facets, "health_stats": health_stats}

def _engine_type_of(rt: dict) -> str:
    """从引擎名派生类型标签（[B6 尾] 判定单源迁移至 instances.page_type_of_instance，
    本函数保留为薄委托——既有测试/调用面 import 路径不变）。"""
    from src.domains.runtime.engine.instances import page_type_of_instance
    return page_type_of_instance(
        (rt.get("instance_name") or rt.get("name") or ""))

_HEALTH_STAT_KEYS = ("online", "recently_lost", "offline", "about_to_gc")

def _health_stats(items: list) -> dict:
    """Issue #472: 整体搜索结果的健康分布（total + 四态计数），统计栏全局口径数据源。"""
    counts = {k: 0 for k in _HEALTH_STAT_KEYS}
    for it in items:
        h = it.get("health") or it.get("status") or "offline"
        if h in counts:
            counts[h] += 1
    counts["total"] = len(items)
    return counts

def _runtime_health(rt: dict, now: float) -> str:
    """单引擎健康态：
    - credential_id>0（远端边端）：status+last_seen 四态
    - credential_id=0（本地引擎）：installed/healthy 派生（就绪=online，未装=offline）
    """
    from src.domains.runtime.public import derive_runtime_health, derive_local_runtime_health
    if rt.get("credential_id"):
        return derive_runtime_health(rt.get("status") or "offline", rt.get("last_seen_at"), now)
    if rt.get("installed") and rt.get("healthy"):
        return "online"
    return "offline"

_DEVICE_ONLINE_WINDOW = 60  # 心跳间隔 15s，容差 60s 内视为在线

def _device_health(cstatus: str, last_seen_at: str | None, now: float) -> str:
    """设备（凭据维度）健康态：由心跳新鲜度派生。

    凭据 `status` 恒为 'active'（不表达在线），不能像 runtime 行那样按 `status='online'` 判定；
    在线 = 最近心跳在 _DEVICE_ONLINE_WINDOW 内；失联 <5min = 刚失联；>6d = 待回收；其余离线。
    """
    from src.domains.runtime.public import parse_dt
    ts = parse_dt(last_seen_at)
    if ts is None:
        return "offline"
    offline_for = now - ts
    if offline_for < _DEVICE_ONLINE_WINDOW:
        return "online"
    if offline_for < 5 * 60:
        return "recently_lost"
    if offline_for > 6 * 24 * 3600:
        return "about_to_gc"
    return "offline"

def _creds_via_lib():
    """GRAPE_CREDENTIALS_VIA_LIB=1 且 runtime lib 可用时返回 lib 模块（三库三机模式）。"""
    import os as _os

    from src.kernel import domain_read as _dr  # noqa: PLC0415
    if not _dr.switch_on("GRAPE_CREDENTIALS_VIA_LIB", "runtime"):
        return None
    try:
        from src.domains.runtime import public as _rt
        if not _rt.available():
            return None
        # 注意：不能整体换成 provider 实例 —— 调用方用的是 public 原语名
        # （list_active_credential_ids 等），provider 契约里没有这些方法，
        # 换过去会 AttributeError 500。只对已命名的两个方法就近走 provider。
        return _rt
    except Exception as _exc:  # noqa: BLE001
        log.warning(f"credentials via lib unavailable: {_exc}")
        return None


def _bare_repo_keys(keys) -> list:
    """剥平台前缀后的仓库名（去空、按首次出现去重）。

    绑定表按平台前缀存储、主仓库兜底可能是裸名，归一后指向同一仓库：不去重的话
    同一仓库会在设备芯片/作用域弹窗里重复出现。去重键走归属判定同一折叠
    （``repo_key_claim_fold``，只折 ASCII，与认领 SQL 逐字节一致），展示保留首次
    出现的原形。
    """
    from src.kernel.repo_key import repo_key_claim_fold as _rkf
    out, seen = [], set()
    for _raw in keys or ():
        if not _raw:
            continue
        _bare = from_repo_key(_raw)
        _key = _rkf((_bare or "").strip())
        if _key and _key not in seen:
            seen.add(_key)
            out.append(_bare)
    return out



def _build_cred_map(db, db_lock, include_owner: str = "") -> dict:
    """构建 credential_id -> 凭据信息映射，两个端点共用。

    只读取**密文/元数据列**（不涉及解密）；lib 模式下由 runtime 自己的连接取数。

    ``include_owner``（当前登录用户名）非空时，把该用户的个人档凭据合入映射：
    个人资源跟人走，团队组织视图下也要能看到/管理自己的 worker，
    其他用户的凭据仍由 ``_visible_credential`` 按 owner 过滤。
    """
    _rt_lib = _creds_via_lib()
    if _rt_lib is not None:
        try:
            from src.kernel.gsb.provider import get_service as _gs_cr
            rows = _gs_cr("runtime").list_credential_rows()
        except Exception as _ge_cr:  # noqa: BLE001
            log.debug(f"settings: provider list_credential_rows failed, fallback: {_ge_cr}")
            rows = _rt_lib.list_credential_rows()
    else:
        with db_lock:
            c = db.cursor()
            from src.kernel.domain_read import runtime_lib as _ru_lib_5b448f_f
            _ru_lib_5b448f = _ru_lib_5b448f_f(foreign_only=True)
            if _ru_lib_5b448f is not None:
                rows = _ru_lib_5b448f.read_all("runtime_credentials_5b448f", ())
            else:
                # runtime_credentials 归运行域：具名查询（任意拓扑）
                rows = _rt.read_all_any("runtime_credentials_all")
    # 两种取数都来自 list_credential_rows 的全表读（runtime_credentials），
    # 本人个人档已在 rows 里；按组织再补读一次只会重复同一张表的全量扫描。
    cred_map = {}
    def _put_row(r) -> None:
        (cid, cname, cdev, cscope, cowner_id, cowner_name, cstatus, clast,
         clast_ip, crepo_key, corg_id, cspec, ccred_type, cplatform) = r[:14]
        cred_map[cid] = {"name": cname, "device_name": cdev or "", "scope": cscope,
                         "owner_id": cowner_id or "", "owner_name": cowner_name or "",
                         "status": cstatus, "last_seen_at": clast, "last_ip": clast_ip or "",
                         "repo_key": crepo_key or "", "org_id": corg_id or "",
                         "spec": cspec or "",
                         "cred_type": ccred_type or "worker", "platform": cplatform or "",
                         # 远端 runtime 服务未升级时仍是旧列宽：缺列按「不限额」兜底，
                         # 与存量默认值一致。
                         "max_concurrent": int(r[14] or 0) if len(r) > 14 else 0}

    for r in rows:
        _put_row(r)
    # 首读已是全量，本人个人档通常就在 cred_map 里；只有取数被上游按组织过滤时
    # 才补读一次，避免每次设置页调用都重复扫同一张全表。
    if include_owner:
        _own_present = any(
            str(_rec.get("scope") or "") == "user"
            and str(_rec.get("owner_name") or "").strip() == str(include_owner).strip()
            for _rec in cred_map.values())
    else:
        _own_present = True
    if include_owner and not _own_present:
        try:
            _extra_rows = _rt.list_user_credential_rows(include_owner)
        except Exception as _e_own:  # noqa: BLE001 - 补读失败不阻断列表（退回旧可见性）
            log.debug(f"settings: own personal credentials read failed: {_e_own}")
            _extra_rows = []
        for r in _extra_rows:
            try:
                if r[0] in cred_map:
                    continue
                if str(r[5] or "").strip() != str(include_owner).strip():
                    continue
                if str(r[3] or "").strip().lower() != "user":
                    continue
                _put_row(r)
            except (TypeError, IndexError):
                continue
    # Issue #5237：绑定仓库集合（多仓）——一次批量取，repo 作用域并用主仓库兜底
    # （回填未跑/旧行只写 owner_id 时等价单元素集合），供可见性闭包与详情展示使用。
    try:
        _bound_map = _rt.credential_repo_map(list(cred_map.keys()))
    except Exception as _e_bound:  # noqa: BLE001 - 读不到集合时退回主仓库单值
        log.debug(f"settings: credential_repo_map failed, fallback to primary only: {_e_bound}")
        _bound_map = {}
    for _cid_k, _rec in cred_map.items():
        _keys = list(_bound_map.get(int(_cid_k), []))
        if (_rec.get("scope") or "") == "repo":
            for _raw_k in (_rec.get("repo_key"), _rec.get("owner_id")):
                _k = str(_raw_k or "").strip()
                if _k and _k not in _keys:
                    _keys.append(_k)
        _rec["repo_keys"] = _keys

    # [沙箱迁移 i7] 沙箱凭据关联的平台 id + 启用态（设备卡片禁用徽标 / 跳 Provider 详情用）
    # grape_t_sandbox_provider_config / provider_workers 归 mgmt：mgmt 进程本地游标。
    # 新模型是 Provider ↔ Worker 多对多（provider_workers），旧列 runtime_credential_id
    # 只是兼容回退；只读旧列会让「新建 Provider + 后接入 Worker」显示未绑定平台。
    try:
        from src.kernel.bulk_read import reader
        with reader() as c:
            _map_rows = _provider_repo.provider_worker_platform_links(c)
            _prov_rows = _provider_repo.provider_rows_with_legacy_credential(c)
        for _pcid, _pid, _pen in _map_rows:
            if _pcid in cred_map:
                cred_map[_pcid]["provider_id"] = _pid
                cred_map[_pcid]["platform_enabled"] = bool(_pen)
        for _pid, _pen, _pcid in _prov_rows:
            if _pcid in cred_map and not cred_map[_pcid].get("provider_id"):
                cred_map[_pcid]["provider_id"] = _pid
                cred_map[_pcid]["platform_enabled"] = bool(_pen)
    except Exception:
        pass
    return cred_map

def _make_visible_credential_fn(uname: str, user_repos: set, repo_filter: str = ""):
    """返回 _visible_credential 闭包，两个端点共用。
    uname: 当前登录用户名
    user_repos: 用户可访问的仓库 full_name 集合（无前缀 owner/repo）
    repo_filter: 当前仓库 full_name（无前缀），非空时 repo scope 仅允许该仓库（Issue #277 数据隔离）
    """
    def _visible_credential(cid: int, cscope: str, cowner_name: str, cowner_id: str,
                            crepo_key: str = "", crepo_keys=()) -> bool:
        if not cid:                      # credential_id=0（历史本机引擎）
            return True
        if cscope == "global":
            return True
        if cscope == "user":
            return cowner_name == uname
        if cscope == "repo":
            # owner_id 为空（历史转换入口没写）时回退用 cred 的 repo_key（防御性，
            # 2026-10-16：转换后设备对仓库成员不可见的根因）
            # Issue #5237：绑定集合（多仓）∪ 主仓库 = 有效仓库集合，判定改为「有交集」。
            _rk = from_repo_key(cowner_id) or from_repo_key(crepo_key)
            _crepo_set = {from_repo_key(k) for k in (crepo_keys or ()) if k}
            if _rk:
                _crepo_set.add(_rk)
            # repo_filter 非空（Issue #277 数据隔离）：仅允许当前仓库的设备/引擎
            if repo_filter:
                return repo_filter in _crepo_set
            if cowner_name == uname:
                return True
            # repo_key 存储为 gitcode:owner/repo（带前缀），user_repos 无前缀
            # 统一用 from_repo_key 剥前缀后比对（Issue #248）
            return bool(_crepo_set & set(user_repos or ()))
        return False
    return _visible_credential

def _rt_in_range(scope: str, owner: str, is_local: bool, rt_range: str, uname: str,
                 local_owner: str = "") -> bool:
    """Issue #473 范围筛选判定（列表查看范围，与 scope 标签筛选互补）。

    - 空 / all / global → True（现有全量口径兜底：全局 + 个人 + 我所在仓库的仓库级）
    - repo  → 仅 repo scope（配合 #277 repo 参数时进一步收窄到当前仓库）
    - user  → 仅当前登录用户名下 user scope（含 owner=当前用户的本机引擎）

    PR #668 审查修复（Required）：本机引擎（credential_id=0）的输出 owner 恒为空
    （cred_map 无 id=0 行，落默认 owner_name=""），is_local 条目以输出 owner 判定
    归属不可达；改用引擎自身 DB 行 owner_id（agent_runtimes.owner_id，
    local_owner 参数）判定「owner=当前用户的本机引擎」。远端条目（cid>0）不受影响。
    local_owner 缺省为 ""（无主/未传）→ 不属于任何用户，不误入个人范围。
    """
    _r = (rt_range or "").strip().lower()
    if not _r or _r in ("all", "global"):
        return True
    if _r == "repo":
        return (scope or "global") == "repo"
    if _r == "user":
        if is_local:
            return (local_owner or "").strip() == uname
        return (owner or "") == uname and (scope or "global") == "user"
    return True

def _build_runtime_devices(db, db_lock, cred_map, visible_credential, valid_users: set,
                           local_runtimes: list, now: float) -> list:
    """构建设备级视图列表（按 credential_id 分组），agent-runtimes / runtime-devices 共用。

    修复 N+1 查询：本机直连引擎（credential_id=0）直接从 local_runtimes 参数传入，
    不再在 runtime-devices 端点中二次全量查询 get_agent_runtimes(scope=None)。

    参数:
      db / db_lock: session_manager 的 db 和 db_lock
      cred_map: _build_cred_map 返回的凭据映射
      visible_credential: _make_visible_credential_fn 返回的闭包
      valid_users: 有效用户名集合（用于过滤已删除用户的本机引擎）
      local_runtimes: credential_id=0 的本机引擎列表（get_agent_runtimes(scope=None) 的结果，
                      两个端点均已查询，传入复用避免二次全量扫描）
      now: 当前时间戳
    """
    from src.domains.runtime.public import derive_runtime_health
    from src.domains.runtime.public import instance_name
    import json as _json

    devices = []
    # 凭据 id 源：lib 优先（三库独立后无视图可读）；同时准备本地 cursor 供兜底 SQL 使用
    _ids_lib = _creds_via_lib()
    if _ids_lib is not None:
        _cred_ids = [(cid,) for cid in _ids_lib.list_active_credential_ids()]
        with db_lock:
            c = db.cursor()
    else:
        # runtime_credentials 归运行域：具名查询（任意拓扑）
        _cred_ids = _rt.read_all_any("runtime_credentials_active_ids")
    for (cid,) in _cred_ids:
        cred = cred_map.get(cid)
        if not cred:
            continue  # cred_map 已被组织过滤 — 不在 map 中的凭据跳过
        if not visible_credential(cid, cred.get("scope", "global"), cred.get("owner_name", ""), cred.get("owner_id", ""), from_repo_key(cred.get("repo_key", "")), cred.get("repo_keys") or ()):
            continue
        # P4：删视图后 agent_runtimes 走 lib 读
        from src.kernel.domain_read import runtime_lib as _rt_lib_lr
        _lr_lib = _rt_lib_lr(foreign_only=True)
        if _lr_lib is not None:
            _lr_rows = _lr_lib.read_all("runtimes_by_credential", (cid,))
        else:
            # agent_runtimes 归运行域：具名查询（任意拓扑）
            _lr_rows = _rt.read_all_any("runtimes_by_credential_full", (cid,))
        # AIShell 显示名（2026-10-13 收口补漏）：worker 设备视图的承载引擎列表
        from src.domains.runtime.public import to_display as _td2
        runtimes = [
            {"id": x[0], "name": _td2(x[1]), "version": x[2], "healthy": bool(x[3]),
             "installed": bool(x[4]),
             "instance_name": instance_name(x[1], cred.get("device_name", ""), cid),
             "health": derive_runtime_health(x[5], x[6], now),
             "local_skills": _json.loads(x[7] or "[]") if x[7] else [],
             "skill_scan_result": _json.loads(x[8] or "[]") if x[8] else [],
             "worker_version": x[9] or "" if len(x) > 9 else "",
             "scene_tags": _json.loads(x[10]) if len(x) > 10 and x[10] else ["default"],
             "alias": x[11] or "" if len(x) > 11 else ""}
            for x in _lr_rows
        ]
        from src.kernel.domain_read import runtime_lib as _runtime_lib_tags
        _rtl = _runtime_lib_tags()
        for rt in runtimes:
            if _rtl is not None:
                try:
                    from src.kernel.gsb.provider import get_service as _gs_et
                    rt["agent_tags"] = _gs_et("runtime").list_engine_tags(rt["id"], enabled_only=True)
                except Exception as _ge_et:  # noqa: BLE001
                    log.debug(f"settings: provider list_engine_tags failed, fallback: {_ge_et}")
                    rt["agent_tags"] = _rtl.list_engine_tags(rt["id"], enabled_only=True)
                continue
            # engine_capabilities 归运行域：具名查询（任意拓扑）
            rt["agent_tags"] = [r[0] for r in
                                _rt.read_all_any("engine_cap_tags_sorted", (rt["id"],))]
        # B5: worker 版本落后标记（设备级，取首个引擎的 worker_version）
        _dev_wv = runtimes[0].get("worker_version", "") if runtimes else ""
        _dev_wv_stale = False
        if _dev_wv:
            try:
                from src.kernel.worker_package import worker_code_version, normalize_worker_version
                _dev_wv_stale = normalize_worker_version(worker_code_version()) != normalize_worker_version(_dev_wv)
            except Exception:
                pass
        devices.append({"credential_id": cid, "name": cred.get("name", ""), "device_name": cred.get("device_name", ""),
                        "credential_status": cred.get("status", "active"), "last_seen_at": cred.get("last_seen_at"),
                        "worker_ip": cred.get("last_ip", ""), "scope": cred.get("scope", "global"),
                        "owner": cred.get("owner_name", ""),
                        "cred_type": cred.get("cred_type", "worker"), "platform": cred.get("platform", ""),
                        "provider_id": cred.get("provider_id", "") or "",
                        "platform_enabled": cred.get("platform_enabled", None),
                        "repo_key": from_repo_key(cred.get("repo_key", "")),
                        # Issue #5237：完整绑定集合（剥前缀）——前端卡片芯片/作用域弹窗
                        # 依赖本字段；漏发会把多仓凭据在设备视图退显成主仓库单值
                        "repo_keys": _bare_repo_keys(cred.get("repo_keys")),
                        "health": _device_health(cred.get("status", "active"), cred.get("last_seen_at"), now),
                        "worker_version": _dev_wv,
                        "worker_version_stale": _dev_wv_stale,
                        "max_concurrent": cred.get("max_concurrent", 0) or 0,
                        "runtimes": runtimes})

    # 本机直连引擎（credential_id=0）：关联到 runtime_credentials 中已有的主控机设备
    _local_hostname = ""
    try:
        _local_hostname = engine_host()
    except Exception:
        pass
    _device_by_name = {d.get("device_name", ""): d for d in devices}
    from src.domains.runtime.public import engine_mounts_to_credential as _mounts_to

    for rt in local_runtimes:
        if (rt.get("credential_id") or 0) != 0:
            continue
        # Issue #4807：本机直连设备仅在存在「已安装引擎」时展示。已卸载/未安装的
        # 残留 runtime 行不合成设备卡片（记录保留，不做物理删除；PATH 新增引擎被
        # 探测后 installed 回正，同一 hostname 的设备卡片自动恢复）。
        if not rt.get("installed"):
            continue
        # 已删除用户的本地引擎不展示
        rt_owner = (rt.get("owner_id") or "").strip()
        if rt_owner and rt_owner not in valid_users:
            continue
        # 健康态 + instance_name 派生（本机引擎 cid=0 用 host_name 作为 device_name）。
        # 独立 card dict：agent-runtimes 出口把同一批行对象同时传给设备视图，若此处直接
        # 改写 rt 的 name/instance_name，会把已收敛的 canonical name 又还原成展示名。
        _dev_rt = dict(rt)
        _dev_rt["health"] = _runtime_health(_dev_rt, now)
        _hn = _dev_rt.get("host_name") or _local_hostname or ""
        _dev_rt["instance_name"] = instance_name(_dev_rt["name"], _hn, 0)
        from src.domains.runtime.public import to_display as _td
        _dev_rt["name"] = _td(_dev_rt["name"])
        target_device = next((d for d in devices
                              if _mounts_to(0, _dev_rt.get("host_name"), d.get("device_name", ""))), None)
        if target_device:
            # Issue #473 范围筛选：本机引擎挂到已有主控机凭据设备时补充归属
            if not target_device.get("local_owner_id"):
                target_device["local_owner_id"] = rt_owner
            target_device["runtimes"].append({
                "id": _dev_rt["id"], "name": _dev_rt["name"], "version": _dev_rt.get("version", ""),
                "healthy": _dev_rt.get("healthy", False), "installed": _dev_rt.get("installed", False),
                "instance_name": _dev_rt.get("instance_name", _dev_rt.get("name", "")),
                "health": _dev_rt.get("health", "offline"),
                "local_skills": _dev_rt.get("local_skills", []),
                "skill_scan_result": _dev_rt.get("skill_scan_result", []),
                "agent_tags": _dev_rt.get("agent_tags", []),
                "scene_tags": _dev_rt.get("scene_tags", ["default"]),
                "alias": _dev_rt.get("alias", "")})
        else:
            _local_dev_key = "__local__"
            if _local_dev_key not in _device_by_name:
                _local_dev = {"credential_id": 0, "name": _hn or "本机直连",
                    "device_name": _hn or "本机直连",
                    "credential_status": "active", "last_seen_at": None,
                    "worker_ip": "127.0.0.1", "scope": "local",
                    "owner": "", "health": "online", "runtimes": [],
                    "local_owner_id": rt_owner}
                devices.append(_local_dev)
                _device_by_name[_local_dev_key] = _local_dev
            elif not _device_by_name[_local_dev_key].get("local_owner_id"):
                # 首个有主本机引擎补充归属（Issue #473 范围筛选判定用）
                _device_by_name[_local_dev_key]["local_owner_id"] = rt_owner
            _device_by_name[_local_dev_key]["runtimes"].append({
                "id": _dev_rt["id"], "name": _dev_rt["name"], "version": _dev_rt.get("version", ""),
                "healthy": _dev_rt.get("healthy", False), "installed": _dev_rt.get("installed", False),
                "instance_name": _dev_rt.get("instance_name", _dev_rt.get("name", "")),
                "health": _dev_rt.get("health", "offline"),
                "local_skills": _dev_rt.get("local_skills", []),
                "skill_scan_result": _dev_rt.get("skill_scan_result", []),
                "agent_tags": _dev_rt.get("agent_tags", []),
                "scene_tags": _dev_rt.get("scene_tags", ["default"]),
                "alias": _dev_rt.get("alias", "")})

    # 过滤空设备（无引擎且非 active 凭据）
    devices = [d for d in devices if d.get("runtimes") or (d.get("credential_id", 0) > 0 and d.get("credential_status") == "active")]

    # 本机设备 health 修正（本机设备判定复用单一来源 engine_mounts_to_credential：
    # credential_id=0 + host_name 为空 → 设备名即 engine_host()）
    for d in devices:
        if _mounts_to(0, None, d.get("device_name", "")):
            d["health"] = "online" if any(rt.get("health") == "online" for rt in d.get("runtimes", [])) else "offline"

    # Issue #4807：自注册本机 host 凭据设备同样按「无已安装引擎」整卡剔除。
    # 真实部署里本机既是 worker（runtime_credentials.device_name = engine_host()，
    # status=active）又是引擎宿主机：本机引擎全部未安装时，凭据卡片会以 runtimes=[]
    # 走过上面的「空设备过滤」凭据豁免，留下空卡片。整卡剔除判据：设备为本机 host 设备
    # 且其挂载引擎中无任何 installed=1。本机 host 判定复用单一来源
    # engine_mounts_to_credential / local_engine_device_name，不新增裸字符串比较。
    # 凭据行与 runtime 行一律保留（不物理删除）；引擎重装后 installed 回正、卡片自动恢复。
    devices = [d for d in devices
               if not (_mounts_to(0, None, d.get("device_name", ""))
                       and not any(bool(rt.get("installed")) for rt in d.get("runtimes", [])))]

    return devices

@router.get("/runtime-devices", operation_id="settings_runtime_devices", summary="List runtime devices (paginated)", description="Lists devices grouped by credential_id with hosted engines. Supports pagination via page/page_size and filtering via scope/type/q. total reflects the filtered count so the footer pager stays consistent with the displayed list (Issue #245). Issue #277: repo param filters repo-scoped devices to only the current repo. Issue #473: range param narrows the viewing scope - empty/all (default), repo (repo scope only), user (current user's user-scope + own local engines); invalid range values are rejected with 422.")
def get_runtime_devices(user: dict = Depends(require_org_member), page: int = 1, page_size: int = 20,
                        scope: str = "", type: str = "", q: str = "", repo: str = "",
                        range: RTRange = "", sandbox_type: str = ""):
    """设备级视图：按 credential_id 分组，返回每个设备及其承载的引擎列表。

    分页（Issue #185）：page/page_size 参数对设备列表切片，total 为过滤后设备总数。
    筛选（Issue #245）：scope/type/q 参数在分页切片前过滤，total 始终为筛选后总数，
    保证底部页码总条数与实际展示数据一致（修复前端二次过滤导致 total 不更新）。
    可见性过滤与 agent-runtimes 端点一致（global + personal + repo-level）。

    Issue #277 数据隔离：repo 参数非空时，repo scope 设备仅返回当前仓库的设备，
    避免跨仓库看到其他仓库的 worker 设备和引擎。

    Issue #338：个人组织视图下，个人归属 worker 设备（scope=user 且 owner=当前用户）
    不受凭据创建时绑定的 org_id 隔离（与 dashboard 个人组织视图语义一致）。
    """
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db as _db, db_lock as _dl
    import time as _time

    uid = str(user.get("id") or "")
    uname = user.get("username") or ""
    user_repos = {r["full_name"] for r in (user_db.get_user_repos(uid) if uid else [])}
    now = _time.time()

    # 凭据映射 + 可见性过滤（共享 helper，Issue #185 审查修复）
    # Issue #277 数据隔离：repo 参数非空时，repo scope 仅返回当前仓库的设备
    cred_map = _build_cred_map(_db, _dl, include_owner=uname)
    _visible_credential = _make_visible_credential_fn(uname, user_repos, repo_filter=repo)

    # 有效用户集合（用于过滤已删除用户的本机引擎）
    valid_users = set()
    with _dl:
        c = _db.cursor()
        try:
            c.execute("SELECT username FROM grape_accounts")  # D32-补丁
            valid_users = {r[0] for r in c.fetchall()}
        except Exception:
            pass

    # 本机引擎列表（一次性查询，传入 _build_runtime_devices 复用，消除 N+1 二次全量查询）
    _local_runtimes = _hide_local_engine_runtimes(user_db.get_agent_runtimes(scope=None))

    # 组织隔离：非个人组织只显示 org_id 匹配的引擎/凭据
    from src.domains.mgmt.user.org_db import is_org_personal
    _org_id = user.get("org_id", "")
    _is_personal_org = is_org_personal(_org_id) if _org_id else True
    _filter_org_id = "" if _is_personal_org else _org_id
    # Issue #3167：可见性比较统一字符串口径（与 get_agent_runtimes 同源缺陷同修）。
    _org_self_key = _org_key(_org_id)
    _org_filter_key = _org_key(_filter_org_id)
    if _filter_org_id:
        # Issue #371：非个人组织严格隔离分支为 repo scope 增加豁免（与 #338 个人组织分支同口径），
        # repo scope 设备对仓库成员可见，可见性由 _visible_credential 的 repo_key in user_repos 收敛。
        _local_runtimes = [rt for rt in _local_runtimes if not _org_key(rt) or _org_key(rt) == _org_filter_key
                           or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
        cred_map = {k: v for k, v in cred_map.items()
                    if (not _org_unassigned(v) and _org_key(v) == _org_filter_key)
                    or v.get("scope") == "repo"
                    # 个人档跟人走：自己的 worker 在任一组织视图都可见
                    or (v.get("scope") == "user" and (v.get("owner_name") or "") == uname)}
    elif _is_personal_org:
        # 个人组织：只保留 org_id=''（全局）和 org_id=自身 的凭据/引擎；
        # Issue #338：个人归属 worker 设备（scope=user 且 owner=当前用户）不受
        # 凭据创建时绑定的 org_id 隔离（与 dashboard 个人组织视图语义一致）
        # Issue #430：repo scope 设备豁免（与 #371 非个人组织分支同口径）——
        # 仓库级设备对仓库成员可见，可见性由 _visible_credential 的 repo_key in
        # user_repos 判定收敛，不越权。
        _local_runtimes = [rt for rt in _local_runtimes if _org_unassigned(rt)
                           or _org_key(rt) == _org_self_key
                           or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
        cred_map = {k: v for k, v in cred_map.items()
                    if _org_unassigned(v) or _org_key(v) == _org_self_key
                    or v.get("scope") == "repo"
                    or (v.get("scope") == "user" and (v.get("owner_name") or "") == uname)}

    # 构建设备列表（共享 helper）
    devices = _build_runtime_devices(_db, _dl, cred_map, _visible_credential,
                                     valid_users, _local_runtimes, now)

    # Issue #245: 筛选从迁移到后端——前端二次过滤会让 _rtDevTotal 与展示数据不一致
    # avail_scopes / avail_types 取自全部可见设备（不依赖当前筛选/页），供前端生成筛选标签，
    # 避免后端过滤后当前页只剩单一 scope/type 导致筛选标签消失无法切换
    _avail_scopes = list(set(
        ("local" if d.get("credential_id") == 0 else (d.get("scope") or "global"))
        for d in devices
    ))
    _avail_types = list(set(
        _t for d in devices for _t in _device_engine_types(d)
    ))

    # Issue #473 范围筛选：全部（默认）/ 仓库 / 个人，先于 type/q/scope 与分页（total 为组合筛选后总数）
    # PR #668 审查修复：本机设备（credential_id=0）归属按 local_owner_id（引擎 DB 行 owner_id）
    if range:
        devices = [d for d in devices
                   if _rt_in_range(d.get("scope") or "global", d.get("owner") or "",
                                   (d.get("credential_id") or 0) == 0, range, uname,
                                   local_owner=d.get("local_owner_id") or "")]

    # q 搜索：匹配 name/device_name/owner/worker_ip/runtimes[].name（与前端原 haystack 一致）
    if q:
        _qlow = q.lower()
        devices = [d for d in devices if _qlow in " ".join([
            d.get("name") or "", d.get("device_name") or "", d.get("owner") or "",
            d.get("worker_ip") or "",
            " ".join((r.get("name") or "") for r in d.get("runtimes", []))
        ]).lower()]

    # scope 筛选（credential_id=0 → local，否则取 d.scope；与 renderWorkers 原前端逻辑一致）
    if scope:
        devices = [d for d in devices if (
            ("local" if d.get("credential_id") == 0 else (d.get("scope") or "global")) == scope
        )]

    # Issue #4952：facets = q/scope/range 之后、type 过滤与分页切片之前的全量可见集
    # 去重结果（类型/场景/标签）。与 health_stats 同响应 piggyback。设备侧场景/标签
    # 取自承载引擎（本机引擎带 scene_tags；worker 引擎带 agent_tags）。
    facets = {
        "types": sorted({t for d in devices for t in _device_engine_types(d) if t}),
        "scenes": sorted({s for d in devices for r in d.get("runtimes", [])
                          for s in (r.get("scene_tags") or []) if s}),
        "tags": sorted({t for d in devices for r in d.get("runtimes", [])
                        for t in (r.get("agent_tags") or []) if t}),
    }

    # type 筛选：设备任一引擎名 includes(type)（小写，与前端 _availTypes 逻辑一致）
    if type:
        _tlow = type.lower()
        devices = [d for d in devices if any(
            _tlow in (r.get("name") or "").lower() for r in d.get("runtimes", [])
        )]

    # [沙箱迁移 i7] 平台筛选：sandbox_type=平台名只留该平台沙箱 worker；'non_sandbox' 归类所有非沙箱设备
    _avail_sandbox_types = list(set(
        (d.get("platform") or "") for d in devices if (d.get("cred_type") or "worker") == "sandbox" and d.get("platform")
    ))
    _has_non_sandbox = any((d.get("cred_type") or "worker") != "sandbox" for d in devices)
    if sandbox_type:
        if sandbox_type == "non_sandbox":
            devices = [d for d in devices if (d.get("cred_type") or "worker") != "sandbox"]
        else:
            devices = [d for d in devices if (d.get("cred_type") or "worker") == "sandbox" and d.get("platform") == sandbox_type]

    # 分页切片（total 为筛选后总数）
    total = len(devices)
    # Issue #472 全局口径：统计栏数据源 = 筛选后整体搜索结果的健康分布（与分页解耦）
    health_stats = _health_stats(devices)
    if page_size and page_size > 0:
        _page = max(page, 1)
        _offset = (_page - 1) * page_size
        paged_devices = devices[_offset:_offset + page_size]
        return {"devices": paged_devices, "total": total, "page": _page, "page_size": page_size,
                "avail_scopes": _avail_scopes, "avail_types": _avail_types,
                "facets": facets, "health_stats": health_stats,
                "avail_sandbox_types": _avail_sandbox_types, "has_non_sandbox": _has_non_sandbox}
    return {"devices": devices, "total": total,
            "avail_scopes": _avail_scopes, "avail_types": _avail_types,
            "facets": facets, "health_stats": health_stats,
            "avail_sandbox_types": _avail_sandbox_types, "has_non_sandbox": _has_non_sandbox}

def _device_engine_types(d: dict) -> list:
    """从设备的引擎列表派生引擎类型标签（与前端 _availTypes 的 includes 判定一致）。
    [B3 点 7] 清单经 registry.device_type_engines() descriptor 派生（原手抄
    _KNOWN 5 家元组）；includes 历史名扫描留代码。"""
    from src.domains.runtime.engine.descriptor import get_registry
    _engines = get_registry().device_type_engines()
    found = []
    for rt in d.get("runtimes", []):
        n = (rt.get("name") or "").lower()
        for _eng in _engines:
            if _eng in n and _eng not in found:
                found.append(_eng)
    return found

# 兼容别名：旧路径 /backend-agents（≥2 发布周期，见 agent-runtime-design.md §6.2）
@router.get("/backend-agents", operation_id="settings_backend_agents", summary="List backend agents (legacy alias)", description="Legacy alias for listing agent runtimes.")
def get_backend_agents(user: dict = Depends(require_no_session_token)):
    cached = user_db_get_backend_agents_alias()
    return {"backends": cached}

def user_db_get_backend_agents_alias():
    from src.domains.mgmt.user import db as user_db
    return user_db.get_backend_agents()

def _runtime_seed_desired_plugins(rt: dict) -> list[str]:
    """角色标签 → Agent 类型种子期望（Issue #5490：种子与控制台声明分源下发）。

    种子来自 agent-defaults，不受控制台写入影响；前端据此把种子 pill 标为
    不可移除，避免「移除后详情 GET 又并回」的复活假象。
    """
    from src.domains.mgmt.plugins.resolver import desired_plugins_for_tags
    try:
        return desired_plugins_for_tags(rt.get("agent_tags") or [])
    except Exception:
        return []


def _runtime_console_desired_plugins(rt: dict) -> list[str]:
    """控制台声明的期望插件（agent_runtimes.desired_plugins，挂点④）。

    PUT desired-plugins 的整体覆盖口径；仅为控制台列，不含角色标签种子。
    """
    from src.domains.mgmt.plugins.resolver import normalize_plugin_names
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT desired_plugins FROM agent_runtimes WHERE id=?",
                (rt.get("id"),)).fetchone()
        if row and row[0]:
            data = json.loads(row[0])
            return normalize_plugin_names(
                [(p.get("name") if isinstance(p, dict) else p) for p in data])
    except Exception:
        pass
    return []


def _runtime_desired_plugins(rt: dict) -> list[str]:
    """引擎详情下发 desired_plugins（Issue #3169 P2，Spec 四.4）。

    口径与后端 derive_plugin_health 同源：角色标签种子默认
    （resolver.desired_plugins_for_tags）∪ 控制台远程安装期望
    （agent_runtimes.desired_plugins，挂点④）。前端直接消费本字段，
    不再自行按 agent-defaults 重算，避免漏掉控制台来源而多报 missing。
    Issue #5490：详情同时下发种子/控制台两个来源，前端可区分不可移除的种子。
    """
    out = set(_runtime_seed_desired_plugins(rt))
    out.update(_runtime_console_desired_plugins(rt))
    return sorted(out)


@router.get("/agent-runtimes/{rid}", operation_id="settings_agent_runtime_detail", summary="Get agent runtime detail", description="Returns a single agent runtime by id with full engine-modal fields (health/health_score/tags/local_skills/alias/worker_name/worker_ip/scope/owner/desired_plugins). Visibility check reuses the agent-runtimes list logic (credential scope + org isolation + repo filter); invisible or missing ids return 404. Issue #364: frontend fallback for engines visible in the Workers device view but not in the Engines list page.")
def get_agent_runtime_detail(rid: int, user: dict = Depends(require_org_member_or_platform_admin), repo: str = ""):
    """单引擎详情（Issue #364）：按 agent_runtimes.id 精确返回。

    复用 get_agent_runtimes 的全量可见性过滤与字段派生（page_size=0 全量口径），
    保证详情与 Engines 列表可见性 100% 一致（credential scope + org 隔离 +
    repo 过滤 + 已删除用户/已吊销凭据过滤），未命中/不可见统一 404。
    Issue #3169：详情额外下发 desired_plugins（插件面板协商口径）。
    """
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo)
    for rt in result.get("runtimes", []):
        if rt.get("id") == rid:
            rt["desired_plugins_seed"] = _runtime_seed_desired_plugins(rt)
            rt["desired_plugins_console"] = _runtime_console_desired_plugins(rt)
            rt["desired_plugins"] = _runtime_desired_plugins(rt)
            return rt
    raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})


# Issue #5490：期望插件名白名单（小写字母/数字/连字符，可选 @owner/ 命名空间）。
# 与 registry 的插件名规则同族；只校验形态，不要求在架（缺件插件正是需要落队安装的对象）。
_DESIRED_PLUGIN_NAME_RE = re.compile(
    r"^(@[a-z0-9][a-z0-9-]*/)?[a-z0-9][a-z0-9-]*$")
#: 期望插件清单长度上限（B2 数值证据门 · PR #2871 Critical-1）：
#: `<undecided: 需控制台实测最大清单长度 / #5490 规格补充定值>`——
#: contracts/plugin.schema.json 的 maxItems（adapters=16 / commands=128）均为
#: **单包 manifest 字段**，不含「每引擎期望插件数」语义，不得挪用；Issue #5490
#: 规格正文未定值。默认 100 系工程临时上限（仅防清单无限增长），已登记
#: PR #2871 待决策清单；定值前可用 DESIRED_PLUGIN_MAX 收紧/放宽
#: （env_int 受控解析：非法/越界回退默认并告警，不阻塞路由导入）。
_DESIRED_PLUGIN_MAX = env_int(
    "DESIRED_PLUGIN_MAX", 100,
    why="每引擎期望插件清单长度上限（B2 待定值：临时工程上限，见 PR #2871 待决策清单）")


class AgentRuntimeDesiredPluginsBody(BaseModel):
    plugins: list[str] = []


def _normalize_desired_plugin_names(names) -> list[str]:
    """整体覆盖前的名称白名单校验（规范化去重 + 形态校验 + 数量上限）。"""
    from src.domains.mgmt.plugins.resolver import normalize_plugin_names
    norm = normalize_plugin_names(names)
    bad = [n for n in norm if not _DESIRED_PLUGIN_NAME_RE.match(n)]
    if bad:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"插件名不合法: {', '.join(bad)}"})
    if len(norm) > _DESIRED_PLUGIN_MAX:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"期望插件数量超过上限 {_DESIRED_PLUGIN_MAX}"})
    return norm


@router.put("/agent-runtimes/{rid}/desired-plugins",
            operation_id="settings_agent_runtime_desired_plugins_put",
            summary="Overwrite agent runtime desired plugins",
            description=("Issue #5490: console-editable desired plugin declaration. Overwrites "
                         "agent_runtimes.desired_plugins (full snapshot, not incremental); names "
                         "are normalized + whitelisted. Visibility reuses the runtime detail "
                         "filter (invisible/missing ids return 404). Only the declaration is "
                         "written — installed/disabled facts stay in grape_t_plugin_registry."))
@audited
def put_agent_runtime_desired_plugins(rid: int, body: AgentRuntimeDesiredPluginsBody,
                                     user: dict = Depends(require_org_member_or_platform_admin),
                                     repo: str = ""):
    """写入引擎期望插件（整体覆盖，幂等；Issue #5490）。"""
    names = _normalize_desired_plugin_names(body.plugins)
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo)
    if not any(rt.get("id") == rid for rt in result.get("runtimes", [])):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})
    try:
        _rt.set_desired_plugins(int(rid), names)
    except Exception as _we:
        log.warning(f"desired-plugins write failed runtime={rid}: {_we}")
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "期望插件写入失败，请稍后重试"}) from _we
    _audit_engine_tag_change("desired_plugins_set", int(rid), "", user,
                             plugins=list(names))
    return {"runtime_id": rid, "desired_plugins": names}

@router.post("/agent-runtimes/{rid}/health-reset", operation_id="settings_agent_runtime_health_reset", summary="Reset runtime health score", description="Resets a single runtime engine's health score (Issue #394). Writes agent_runtimes.health_reset_at as the pardon point so the health-score window restarts from the reset moment; previously accumulated failures are pardoned. Only repo-scope (repo members) and personal-scope (owner) worker engines are resettable; global engines return 403. Invisible or missing ids return 404.")
@audited
def reset_agent_runtime_health(rid: int, user: dict = Depends(require_org_member), repo: str = ""):
    """重置单个引擎的健康分（Issue #394）。

    权限：
    - 复用 get_agent_runtimes 的全量可见性过滤（与详情端点同口径），引擎不可见 → 404；
    - 仅仓库级（scope=repo）与个人级（scope=user）worker 设备引擎开放重置，
      全局引擎（scope=global）不开放 → 403。
    操作：写入 health_reset_at 赦免点 → 清缓存 → 强制重算（health_scorer.reset_health），
    返回重置后的健康分数据；log 审计留痕（operator / rid / 重置点 / 新健康分）。
    """
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo)
    rt = None
    for item in result.get("runtimes", []):
        if item.get("id") == rid:
            rt = item
            break
    if rt is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})
    if (rt.get("scope") or "global") not in ("user", "repo"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅仓库级/个人级 worker 设备的引擎支持重置健康分，全局引擎不开放"})
    from src.domains.runtime.public import reset_health
    data = reset_health(rid)
    if data is None:
        log.warning(f"health-reset failed for runtime={rid} operator={user.get('username') or user.get('id')}")
        raise HTTPException(status_code=503, detail={"code": 503, "message": "重置健康分失败，请稍后重试"})
    log.info(f"health-reset ok runtime={rid} operator={user.get('username') or user.get('id')} "
             f"health_reset_at={data.get('updated_at')} health_score={data.get('health_score')}")
    return {"runtime_id": rid, "health_reset_at": data.get("health_reset_at"),
            "health_score": data.get("health_score")}


@router.post("/agent-runtimes/{rid}/readd", operation_id="settings_agent_runtime_readd", summary="Re-add runtime engine to its scenes", description="Issue #2133 front-end one-click fallback for engine auto-recovery: rebuilds scene node bindings from the detach audit log, reconciles task bindings (terminalizes cancelled tasks, releases dangling dispatched bindings, converges busy slots) and clears spawn_failed degraded/alarm state. Idempotent; visibility reuses the engine list filter (invisible ids return 404).")
@audited
def readd_agent_runtime(rid: int, user: dict = Depends(require_org_member), repo: str = ""):
    """引擎一键加回（Issue #2133 前端兜底）。

    与心跳侧自动加回复用同一实现 ``recovery.recover_engine``：
    重建场景节点绑定 + 任务绑定对账 + 审计留痕；幂等可重复点击。
    """
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo)
    rt = None
    for item in result.get("runtimes", []):
        if item.get("id") == rid:
            rt = item
            break
    if rt is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})
    # 鉴权口径与 health-reset（上方端点）一致：全局引擎不开放成员级手动操作，
    # 仅仓库级/个人级 worker 设备的引擎可一键加回（I-c，QA 第2轮）。
    if (rt.get("scope") or "global") not in ("user", "repo"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅仓库级/个人级 worker 设备的引擎支持一键加回，全局引擎不开放"})
    from src.domains.runtime.public import recover_engine
    out = recover_engine(rid, trigger="manual", force=True)
    if not out.get("recovered"):
        log.warning(f"engine readd failed runtime={rid} operator={user.get('username') or user.get('id')} "
                    f"reason={out.get('reason', '')}")
        raise HTTPException(status_code=503, detail={"code": 503, "message": f"引擎加回失败: {out.get('reason', '')}"})
    log.info(f"engine readd ok runtime={rid} operator={user.get('username') or user.get('id')} "
             f"bindings={len(out.get('bindings') or [])} "
             f"terminalized={len(out.get('terminalized') or [])} "
             f"released={len(out.get('released') or [])}")
    return {"runtime_id": rid, **out}


@router.post("/agent-runtimes/refresh", operation_id="settings_agent_runtimes_refresh", summary="Refresh agent runtimes", description="Manually refreshes executors: discovers local engines, child-process probe, and persists to DB.")
@audited
def refresh_agent_runtimes(user: dict = Depends(require_org_member)):
    """手动刷新：发现本地引擎 + 子进程检测 + 写入 DB（探测统一走 local_probe，方案 C）

    P0 修复：save_agent_runtimes 可能因 MySQL Lock wait timeout (1205) 抛异常，
    这里接住返回 500 JSON 而非让异常冒泡导致 uvicorn 进程崩溃（→ 502）。
    """
    from src.domains.mgmt.user.local_runtimes import probe_and_persist_local_runtimes
    from src.kernel.config import log
    try:
        # Issue #4807：探测 → 扫描技能 → 完整快照落库收口到共享 helper，与
        # api/server_tasks.py 的 10 分钟周期循环同口径（此前两处各写一份，口径分叉：
        # 已卸载引擎的 installed 不会回落 0，本机直连设备卡片该隐藏却不隐藏）。
        # 响应仍只回已安装引擎，保持既有刷新口径。
        # Issue #5294：开关开启时写库已短路，响应同样置空（不把本次探测到的本机
        # 引擎回给前端，否则与「不识别」口径不一致）。
        from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
        if disable_recognize_local_engine():
            return {"runtimes": [], "disabled": True}
        return {"runtimes": probe_and_persist_local_runtimes()["installed"]}
    except Exception as e:
        log.warning(f"refresh_agent_runtimes failed: {e}")
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=f"刷新引擎状态失败: {e}")

# 兼容别名：旧路径 /backend-agents/refresh
@router.post("/backend-agents/refresh", operation_id="settings_backend_agents_refresh", summary="Refresh backend agents (legacy alias)", description="Legacy alias for refreshing agent runtimes.")
@audited
async def refresh_backend_agents(user: dict = Depends(require_org_member)):
    return refresh_agent_runtimes(user)

_SCOPE_ALIAS = {"user": "user", "personal": "user", "个人": "user", "repo": "repo", "仓库": "repo", "global": "global", "全局": "global"}

class RuntimeCredBody(BaseModel):
    name: str
    scope: str = "user"       # user(个人)/repo(仓库)/global(全局)，默认个人
    repo_key: str = ""        # scope=repo 时必填（目标仓库全名，如 owner/repo）
    # Issue #5237：scope=repo 时可一次绑定多个仓库（与 repo_key 并存，取并集，
    # 集合首个为主仓库）；空列表等价于只绑 repo_key。
    repo_keys: list[str] = []
    cred_type: str = "worker" # worker(普通设备)/sandbox(沙箱 worker)——[沙箱迁移] i7 移植
    platform: str = ""        # cred_type=sandbox 时必填（沙箱平台，如 cubesandbox/devbox）
    # [endpoint 直接入库] 平台连接信息——生成时直接写入 Provider（endpoint/api_key 加密），
    # 一键命令不再携带 --platform-* 参数；worker 上报降级为模板补报，不覆盖这些字段
    platform_endpoint: str = ""
    platform_api_key: str = ""
    # [平台差异字段 DevBox 对接] 平台专属配置随 adapter ui_schema 声明，前端按所选
    # 平台渲染 schema 字段后以 dict 整体提交（cubesandbox: ssl_cert_content；
    # devbox: gateway_url/gateway_ip/gateway_skip_tls_verify）。替代原 cube 专属
    # platform_ssl_cert_pem 单字段通道——旧通道把证书写进 extra_config["ssl_cert"]，
    # adapter validate_extra_config 不认该键静默丢弃，证书从未真正生效过。
    platform_extra_config: dict = {}
    # 沙箱实例并发数上限（grape_t_sandbox_provider_config.max_sandboxes）。生成时
    # 写 Provider；范围 1~20（与 sandbox-providers 面同口径，越界回落 10）。
    # 缺省 10；devbox 第四卡与通用沙箱凭据表单共用本通道。
    max_sandboxes: int = 10
    # Admin 全局 Worker attach 已有 Provider：只建 credential + mapping，不新建 Provider。
    provider_id: str = ""
    # Issue #6734：worker（凭据）维度总并发上限。0=不限额；>=1=同凭据下全部引擎
    # active 合计上限。创建时生效；-1=未提供（创建按 0 不限额，改名时不修改）。
    max_concurrent: int = -1

def _apply_credential_repo_keys(cid, repo_keys, scope: str = "") -> list[str]:
    """把绑定集合落到 runtime 域（Issue #5237），返回生效后的集合（已剥平台前缀）。

    绑定集合是授权与派发判定的事实源，写失败必须上抛（不静默丢集合）。
    """
    from src.kernel.repo_key import from_repo_key as _frk

    keys = _rt.set_credential_repos(int(cid), list(repo_keys or []), scope=scope or "")
    return [_frk(k) for k in keys]


def _normalize_scope(scope: str) -> str:
    s = _SCOPE_ALIAS.get((scope or "").strip().lower())
    if not s:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 user/repo/global（个人/仓库/全局）"})
    return s

def _is_platform_admin(user: dict) -> bool:
    """管理台 JWT（admin_accounts）才是平台管理员；org_role=admin 不算。

    `is_platform_admin` 是 `_resolve_user_or_platform_admin` 对已校验 admin JWT
    的回填标记（与 token_type 同源）；两种形态都只可能来自认证依赖，不接受
    请求体自报，因此任一为真即平台管理员。
    """
    _u = user or {}
    return (str(_u.get("token_type") or "") == "admin"
            or bool(_u.get("is_platform_admin")))


def _sb_ignore_verb() -> str:
    from src.kernel.mysql_compat import get_db_backend
    return "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"


def _sb_cred_id_int(value) -> int:
    """凭据 id 归一为整数；非法/缺失返回 0（单条脏行不得让鉴权 500）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _sb_provider_credential_ids(provider_ids, cursor=None) -> dict:
    """Provider → 有效凭据 id 的批量唯一解析（P1-4 单一事实源）。

    口径只在 ``src/domains/mgmt/provider_credential_ref`` 定义：
    ``provider_workers.role='primary'`` 优先，回退 ``runtime_credential_id``。
    权限/状态/可见性/模板入口一律经本函数，禁止再直读旧列。
    """
    from src.domains.mgmt.provider_credential_ref import (
        resolve_provider_credential_ids as _resolve,
    )
    return _resolve(list(provider_ids or []), cursor=cursor)


def _sb_provider_credential_id(provider_id, cursor=None):
    """单 Provider 版解析器；返回 0 表示无凭据（legacy/admin 直建）。"""
    _pid = str(provider_id or "").strip()
    if not _pid:
        return 0
    from src.domains.mgmt.provider_credential_ref import (
        resolve_provider_credential_id as _resolve_one,
    )
    return _resolve_one(_pid, cursor=cursor)


def _sandbox_provider_owner_context(runtime_credential_id) -> dict:
    """Provider 的 owner 凭据上下文 {scope, owner_name, org_id}。

    空 dict = 无法确定 owner（legacy Provider / 凭据行缺失 / 跨域读失败）：
    调用方必须按“仅平台管理员”处理（fail-closed）。
    """
    try:
        _rid = int(runtime_credential_id or 0)
    except (TypeError, ValueError):
        return {}
    if _rid <= 0:
        return {}
    try:
        return dict(_rt.runtime_credential_owner_context(_rid) or {})
    except Exception as _e:  # noqa: BLE001 - owner 读取失败 => 拒绝
        log.warning(f"sandbox provider owner lookup failed cred={_rid}: {_e}")
        return {}


def _provider_visible_to_user(provider_id: str, user: dict) -> bool:
    """P1-5：普通用户可见的 Provider = 全局只读 Provider 或自己 owner 的 Provider。"""
    try:
        from src.kernel.bulk_read import reader
        with reader() as _c:
            _row = _provider_repo.provider_row(_c, provider_id, ("id",))
    except Exception as _e:  # noqa: BLE001 - fail closed
        log.warning(f"provider visibility lookup failed provider={provider_id}: {_e}")
        return False
    if not _row:
        return False
    # P1-4：owner 判定必须用唯一解析器（mapping-only Provider 的旧列为 0）。
    _rid = _sb_provider_credential_id(provider_id)
    if not _rid:
        return True  # 平台全局 Provider：只读，模板仍只出 published
    _owner = _sandbox_provider_owner_context(_sb_cred_id_int(_rid))
    # Global/system provider: primary credential scope=global. Visible read-only to
    # every user; template listing must still force published_only for non-workers.
    if str(_owner.get("scope") or "") == "global":
        return True
    return bool(_owner) and _caller_owns_sandbox_provider(user, _owner)


def _visible_provider_ids_for_user(user: dict) -> list[str]:
    """用户模板列表可见 Provider 集合（全局 + 自己 owner）。"""
    from src.kernel.bulk_read import reader
    with reader() as c:
        _ids = _provider_repo.provider_ids(c)
    return [pid for pid in _ids if _provider_visible_to_user(pid, user)]


def _provider_config_owner_visible(provider_id, user: dict) -> bool:
    """P1-6：普通用户只能看自己 owner（Provider 有效凭据）的 Provider。

    P1-4：有效凭据经唯一解析器（primary 映射优先，回退旧列），mapping-only
    Provider 与旧列形态同权。
    """
    _rid = _sb_provider_credential_id(provider_id)
    if not _rid:
        return False
    _owner = _sandbox_provider_owner_context(_sb_cred_id_int(_rid))
    return bool(_owner) and _caller_owns_sandbox_provider(user, _owner)


def _caller_owns_sandbox_provider(user: dict, owner: dict) -> bool:
    """调用方是否是 Provider owner 凭据的同一人（同组织）。

    仅比较用户名不够：不同组织可能存在同名账号，必须同时校验组织口径。
    runtime_credentials.org_id='' 表示个人组织；调用方组织须也是个人组织。
    平台管理员由 `_is_platform_admin` 先行放行，不走本函数。
    """
    if not owner:
        return False
    _owner_name = str(owner.get("owner_name") or "").strip()
    _caller = str((user or {}).get("username") or "").strip()
    if not _owner_name or not _caller or _caller != _owner_name:
        return False
    _owner_org = str(owner.get("org_id") or "")
    _caller_org = str((user or {}).get("org_id") or "")
    if _owner_org:
        return _caller_org == _owner_org
    if not _caller_org:
        return True
    try:
        from src.domains.mgmt.user.org_db import is_org_personal
        return bool(is_org_personal(_caller_org))
    except Exception as _e:  # noqa: BLE001 - 组织解析失败 => 拒绝
        log.warning(f"sandbox provider attach: org resolve failed org={_caller_org}: {_e}")
        return False


@router.post("/runtime-credentials", operation_id="settings_runtime_credential_create", summary="Create runtime credential", description="Creates an rta_ credential; plaintext shown once, DB stores sha256. owner = current user (not selectable); scope defaults to personal.")
@audited
def create_runtime_credential(body: RuntimeCredBody,
                               user: dict = Depends(require_org_member_or_admin)):
    """生成 rta_ token：仅展示一次明文，DB 存 sha256。owner=当前登录用户（不可选），scope 默认个人。

    组织隔离：凭据创建时绑定当前组织 org_id。
    """
    import hashlib, secrets
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.org_db import is_org_personal
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "凭据名称不能为空"})
    scope = _normalize_scope(body.scope)
    # [Issue #4422 补充] 全局级凭据新发通道收口为运营管理台专属：global 凭据可接
    # 任意仓的任意任务，一旦外泄影响面是全平台——普通用户一律拒绝；平台管理员
    # （admin_accounts 体系，认证依赖已校验 JWT role=admin + token_version，与
    # grape_accounts 完全独立）经管理台 JWT 可发放，为运营管理台预留通道（#3855
    # 同款 token_type='admin' 能力限定模式）。既有 scope-change 端点已禁 global
    # （升级单向），两端口径一致。存量 global 凭据不受影响（仍可用/可 revoke，
    # 只是不能由普通用户新发）。
    _is_admin_ctx = str(user.get("token_type") or "") == "admin"
    if scope == "global" and not _is_admin_ctx:
        # I11：拒绝可观测（与 task_access 拒绝路径同构口径）——结构化 WARNING +
        # 惰性 Counter，运营可观察「普通用户尝试发放 global」的频率（install 失败
        # 或 prometheus 缺席时静默 no-op，不阻断拒绝语义）。
        try:
            from src.domains.insight.observability import registry as _obs_reg
            from prometheus_client import Counter as _PCounter
            global _GLOBAL_CRED_DENIED
            # I20：并发首次拒绝下两线程同时注册，后到者 Duplicated 被吞 → 该次
            # 拒绝不计。模块级锁保证安装与 inc 的原子性（task_access._LOCK 同款）。
            import threading as _thr
            with _GLOBAL_CRED_LOCK:
                if _GLOBAL_CRED_DENIED is None:
                    _GLOBAL_CRED_DENIED = _PCounter(
                        "grape_settings_global_cred_denied_total",
                        "Settings runtime-credential creations rejected because scope=global "
                        "was requested by a non-admin caller (global issuance is admin-console only).",
                        registry=_obs_reg)
                _GLOBAL_CRED_DENIED.inc()
        except Exception:  # noqa: BLE001 - 指观测不阻断拒绝
            pass
        log.warning("global credential issuance denied (non-admin caller): name=%s owner=%s",
                    name, user.get("username") or "")
        raise HTTPException(status_code=403, detail={"code": 403,
                          "message": "global scope credentials can only be issued from the admin console"})
    if _is_admin_ctx and scope != "global":
        # 管理台 JWT 不在 grape_accounts 体系，user/repo 凭据的 owner 语义
        # （=登录用户，创建不可选）在 admin 身份下无意义——管理台能力仅限发放
        # global 凭据（能力限定同 #3855 skills 端点先例）。
        raise HTTPException(status_code=403, detail={"code": 403,
                          "message": "admin console can only issue global scope credentials; user/repo credentials belong to logged-in users"})
    # [沙箱迁移] 凭据类型校验：sandbox 类型必须指定已注册的沙箱平台（后端注册表校验，不硬编码）
    cred_type = (body.cred_type or "worker").strip().lower()
    platform = (body.platform or "").strip().lower()
    _sb_extra_validated: dict = {}
    if cred_type not in ("worker", "sandbox"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"无效的凭据类型: {cred_type}（仅支持 worker/sandbox）"})
    if cred_type == "sandbox":
        from src.domains.runtime.public import get_cloud_registry
        _cloud = get_cloud_registry()
        if not platform or platform not in _cloud:
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"沙箱凭据必须指定有效平台（当前支持: {', '.join(sorted(_cloud))}）"})
        # [平台差异字段 DevBox 对接] 生成前按 adapter ui_schema 校验（required/类型/白名单），
        # fail-fast 400——不造"有凭据无平台"的孤儿凭据（造出后再回 warning，用户
        # 拿到 token 也装不了 worker）。必填项随各平台 schema 声明（当前两平台均无必填项）。
        try:
            from src.domains.runtime.public import (
                validate_sandbox_provider_extra_config as _sb_validate_extra,
            )
            _sb_extra_validated = _sb_validate_extra(platform,
                                                     body.platform_extra_config or {})
        except ValueError as _ve:
            raise HTTPException(status_code=400, detail={"code": 400, "message": str(_ve)})
    else:
        platform = ""
    # [P1-7] personal/repo DevBox 凭据禁止手填 API Key：DevBox 个人/仓库凭据的
    # API Key 只能由 AK/SK 经 relay 自动换发。自动换发路径（devbox.py）把换发档案
    # relay_key_id 随 platform_extra_config 传入，作为 platform_api_key 的来源标记；
    # 没有该档案的 key 视为手填，在落凭据/Provider 之前 400 拒绝，避免产生无法
    # 回收的孤儿 Key。global 由管理员配置 key，Cube 等其它平台均不受影响。
    _p1_manual_key = bool(str(body.platform_api_key or "").strip())
    _p1_exchange_archive = str(
        (_sb_extra_validated or {}).get("relay_key_id") or "").strip()
    if (cred_type == "sandbox" and platform == "devbox"
            and scope in ("user", "repo")
            and _p1_manual_key and not _p1_exchange_archive):
        log.warning("devbox personal/repo manual api key rejected: name=%s scope=%s owner=%s",
                    name, scope, user.get("username") or "")
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "DEVBOX_MANUAL_KEY_FORBIDDEN",
            "message": ("DevBox 个人/仓库凭据只能通过 AK/SK 自动换发，不支持手填 API Key；"
                        "请先在 General Settings 配置华为云 AK/SK，由平台换发凭据"),
        })
    # Admin 全局 Worker attach 已有 Provider：只建 credential + mapping，不新建 Provider。
    # 必须在发 token 前校验，避免造出“有凭据无 Provider”的孤儿。
    _attach_pid = (getattr(body, "provider_id", "") or "").strip()
    if cred_type == "sandbox" and _attach_pid:
        with db_lock:
            c = db.cursor()
            _prow = _provider_repo.provider_row(
                c, _attach_pid,
                ("platform", "enabled", "runtime_credential_id", "updated_by"))
            _attach_cred = _sb_provider_credential_id(_attach_pid, cursor=c)
        if not _prow:
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": f"Provider 不存在: {_attach_pid}"})
        if str(_prow[0] or "") != platform:
            raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PROVIDER_PLATFORM_MISMATCH",
                              "message": "Provider platform 与请求不一致"})
        # 平台管理员 attach 是恢复 disabled Provider 的显式修复路径（管理台
        # Global Worker 接入）；普通用户仍不得挂载已禁用 Provider。
        if not int(_prow[1] or 0) and not _is_platform_admin(user):
            raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PROVIDER_DISABLED",
                              "message": "Provider 已禁用"})
        # [P0 2026-12-19] 越权 attach：Provider 存在/enabled 不代表调用方有权挂载。
        # 仅平台 admin 或该 Provider 的 owner 凭据同一人可 attach；未知 owner
        # （无有效凭据 / 凭据缺失 / 跨域读失败）一律拒绝。P1-4：owner 取唯一
        # 解析器（primary 映射优先），mapping-only Provider 不再被判成 legacy。
        _provider_owner = _sandbox_provider_owner_context(_attach_cred)
        if not _is_platform_admin(user) and not _caller_owns_sandbox_provider(user, _provider_owner):
            log.warning(f"sandbox credential attach denied: caller={user.get('username') or '-'} "
                        f"provider={_attach_pid} "
                        f"owner={_provider_owner.get('owner_name') or 'unknown'} "
                        f"reason=provider_not_owned")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "PROVIDER_NOT_OWNED",
                "message": "只有平台管理员或该 Provider 的 owner 可以 attach Worker"})
    owner = user.get("username") or ""
    # I14（架构守护 3.0）：admin_accounts 用户名与 grape_accounts 登录名同字段
    # 不同命名空间——管理台发放的 global 凭据写带前缀 owner，避免与规则 4 的
    # legacy owner 锚（grape_accounts 登录名）同名碰撞时被跨命名空间匹配。
    if _is_admin_ctx:
        owner = f"admin:{owner}" if owner else "admin:console"
    repo_key = ""
    # Issue #5237：scope=repo 的多仓绑定集合（归一/去空/去重，集合首个为主仓库）。
    # repo_keys 与 repo_key 并存时取并集，兼容旧客户端只传单值。
    _repo_keys: list[str] = []
    if scope in ("repo", "user"):
        _repo_keys = _norm_repo_key_list(
            [*(body.repo_keys or []), (body.repo_key or "")])
        if scope == "repo" and not _repo_keys:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库范围凭据必须指定 repo_key"})
        repo_key = _repo_keys[0] if _repo_keys else ""
        # Issue #5237 授权边界：绑定仓库必须都在调用方可见仓库集合内（跨组织/越权 403）
        if scope == "repo":
            _assert_caller_owns_repos(user, _repo_keys)
    # 解析当前组织 org_id
    _org_id = user.get("org_id", "")
    _is_personal = is_org_personal(_org_id) if _org_id else True
    # [架构守护 3.0 · N1 整改] org_id 列实为 varchar(36)（D105 后新建 uuid7 组织
    # 可直存），原 int() 强转对 uuid 组织恒 ValueError→0 是过时口径。个人组织归
    # ''（D105 ''哨兵口径），非个人组织直存字符串 org_id——多组织用户在组织 A
    # 工作区建凭据不再丢组织上下文。存量回填（migrations_ddl org_id='' 回填轨）
    # 覆盖 '' 行，口径自洽。
    _cred_org_id = "" if _is_personal else str(_org_id or "")
    token = "rta_" + secrets.token_urlsafe(32)
    # Issue #6734：worker 总并发上限（-1=未提供 → 0 不限额；负数一律归 0）。
    try:
        _wmc_cred = int(getattr(body, "max_concurrent", -1) or 0)
    except (TypeError, ValueError):
        _wmc_cred = 0
    if _wmc_cred < 0:
        _wmc_cred = 0
    # P3-5f-3：runtime_credentials 在 runtime 域；重名判定由原语以返回值上报
    # （若让唯一约束异常冒泡，意图会被判为可重试失败而无限重放）
    from src.kernel.domain_read import runtime_lib as _rt_lib_cc
    from src.kernel import cross_write as _xw_cc
    _cc_out: dict = {}
    _cc_done = False
    _rt_cc = _rt_lib_cc(foreign_only=True)
    if _rt_cc is not None:
        _rt_cc_ok = _rt_cc
        _cc_hash = hashlib.sha256(token.encode()).hexdigest()
        _cc_owner_id = repo_key if scope == "repo" else ""

        # 同步直连，**不进幂等意图队列**：token 明文只在本次响应里出现一次，
        # 若落成可重放意图，排水重放时会造出无主凭据（孤儿 token，无法对账）。
        try:
            from src.kernel.sandbox_uid import new_provider_uid as _npuid_sb
            _cc_out.update(_rt_cc_ok.insert_runtime_credential(
                _cc_hash, name, scope, _cc_owner_id, owner, repo_key, _cred_org_id,
                cred_type=getattr(body, "cred_type", "worker") or "worker",
                platform=getattr(body, "platform", "") or "",
                credential_uid=_npuid_sb(),
                max_concurrent=_wmc_cred))
            _cc_done = True
        except Exception as _e_cc:
            log.warning(f"create_runtime_credential via lib failed, fallback to local SQL: {_e_cc}")
            _cc_done = False
    if _cc_done:
        if _cc_out.get("action") == "duplicate":
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
        cred_id = int(_cc_out.get("id") or 0)
    else:
        # runtime_credentials 归运行域：插入原语返回 {action, id}；唯一键冲突以 duplicate 返回（不抛）
        try:
            from src.kernel.sandbox_uid import new_provider_uid as _npuid_sb2
            _cc_res = _rt.insert_runtime_credential(
                hashlib.sha256(token.encode()).hexdigest(), name, scope,
                repo_key if scope == "repo" else "", owner, repo_key, _cred_org_id,
                cred_type=getattr(body, "cred_type", "worker") or "worker",
                platform=getattr(body, "platform", "") or "",
                credential_uid=_npuid_sb2(),
                max_concurrent=_wmc_cred)
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"生成失败: {e}"})
        if _cc_res.get("action") == "duplicate":
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
        cred_id = int(_cc_res.get("id") or 0)
    # Issue #5237：落多仓绑定集合。主仓库已由插入原语写入 repo_key/owner_id；集合变更时
    # 由 set_credential_repos 同步主仓库，保证引擎注册/场景同步等单值消费方与集合一致。
    # 写失败不静默：绑定集合是授权事实源，缺集合会让凭据在多仓下静默不可用。
    if scope == "repo" and cred_id > 0 and len(_repo_keys) > 0:
        try:
            _rt.set_credential_repos(cred_id, _repo_keys, scope="repo")
        except Exception as _e_rk:
            log.error(f"create_runtime_credential: 写入多仓绑定失败 cid={cred_id} "
                      f"repo_keys={_repo_keys}: {_e_rk}")
            # CS3-08：凭据行已落库但绑定集合失败 → 补偿删除半成品实体，
            # 否则用户按提示重试会命中同名唯一约束，只能先删再建。
            try:
                _rt.delete_runtime_credential(str(cred_id))
            except Exception as _e_rb:  # noqa: BLE001 - 补偿失败不能让原始错误丢失
                log.error(f"create_runtime_credential: 补偿删除失败 cid={cred_id}: {_e_rb}")
                raise HTTPException(status_code=500, detail={
                    "code": 500,
                    "message": f"凭据已创建但仓库绑定写入失败，且补偿删除失败，"
                               f"请手动删除后重试: {_e_rk}"})
            raise HTTPException(status_code=500, detail={
                "code": 500, "message": f"仓库绑定写入失败，已回滚新建凭据，请重试: {_e_rk}"})
    # [endpoint 直接入库] 沙箱凭据：同时在云沙箱 Provider 侧登记一条（幂等，按
    # runtime_credential_id 一凭据一 Provider）——生成时即写入平台连接信息（i7 移植）
    _sb_warnings: list[str] = []
    _sb_pid = ""
    # 沙箱实例并发数上限（RuntimeCredBody.max_sandboxes，devbox 第四卡/通用沙箱
    # 表单输入）：同 sandbox-providers 面口径钳制 1~20，越界回落 10。
    try:
        _sb_max = int(getattr(body, "max_sandboxes", 10) or 10)
    except (TypeError, ValueError):
        _sb_max = 10
    if _sb_max < 1 or _sb_max > 20:
        _sb_max = 10
    if cred_type == "sandbox":
        try:
            _sb_scope = "system" if scope == "global" else "user"
            _sb_uid = 0 if scope == "global" else (user.get("id") or 0)
            _sb_repo = repo_key if scope == "repo" else ""
            _sb_name = f"{platform}-{name}"
            from src.kernel.crypto import encrypt as _enc_sb
            _sb_endpoint = (body.platform_endpoint or "").strip().rstrip("/")
            _sb_key_enc = _enc_sb(body.platform_api_key.strip()) if (body.platform_api_key or "").strip() else ""
            _sb_extra = dict(_sb_extra_validated)
            _sb_pid = _attach_pid
            with db_lock:
                c = db.cursor()
                if not _sb_pid:
                    _legacy_pids = _provider_repo.provider_ids_by_runtime_credential(c, cred_id)
                    if _legacy_pids:
                        _sb_pid = _legacy_pids[0]
                        _provider_repo.update_provider_config(
                            c, _sb_pid, endpoint=_sb_endpoint, api_key_enc=_sb_key_enc,
                            extra_config=json.dumps(_sb_extra, ensure_ascii=False))
                    else:
                        from src.kernel.sandbox_uid import new_provider_uid as _npuid, new_row_uid as _nru
                        _sb_pid = _nru()
                        _provider_repo.register_provider_config(
                            c, provider_id=_sb_pid, platform=platform, endpoint=_sb_endpoint,
                            api_key_enc=_sb_key_enc,
                            extra_config=json.dumps(_sb_extra, ensure_ascii=False),
                            enabled=1, max_sandboxes=_sb_max, updated_by=owner,
                            runtime_credential_id=cred_id, provider_uid=_npuid(),
                            template_governance="review")
                # Provider 多 Worker 映射：新 Provider 的创建者写 primary；attach 写
                # member。attach 到一个没有 primary（runtime_credential_id=0 或悬空）
                # 的 Provider 时，新 Worker 扶正为 primary 并修复引用，Provider 才能
                # 离开「待修复」桶。旧库/旧 worker 的 runtime_credential_id 仍保留作
                # 回退查询。
                _role = "primary" if not _attach_pid else "member"
                if _attach_pid:
                    # P1-4：判断「是否已有 primary」用唯一解析器（primary 映射优先，
                    # 回退旧列）——mapping-only Provider 不会被误判成无 primary 而
                    # 把新 member 扶正成第二个 primary；旧列已指向凭据但尚无映射行
                    # 时保持该凭据为 primary，新接入者为 member（存量库语义）。
                    _attach_cid = _sb_provider_credential_id(_attach_pid, cursor=c)
                    if _attach_cid <= 0:
                        _role = "primary"
                        _provider_repo.update_provider_config(
                            c, _attach_pid, runtime_credential_id=cred_id)
                _provider_repo.insert_provider_worker(
                    c, provider_id=_sb_pid, credential_id=cred_id, role=_role,
                    created_by=owner or "admin", created_at="")
                db.commit()
            log.info(f"sandbox credential created, provider registered: cred={cred_id} platform={platform} "
                     f"provider_id={_sb_pid} endpoint={_sb_endpoint or '(empty)'}")
        except Exception as _sb_e:
            # 不再静默：凭据已建成，但平台登记失败会让凭据变成"有凭据无平台"的孤儿
            # （设备卡片没有 provider_id → 详情按钮消失，且沙箱任务无法使用该平台）。
            # 用 ERROR 记完整异常（含密钥/连接等内部细节只在日志里），响应只回稳定
            # warning code，由前端按 code 本地化提示——避免原文直出泄露内部信息、
            # 也不让英文界面吃中文句子。
            log.error(f"sandbox credential provider registration failed: {_sb_e}")
            _sb_warnings.append(SANDBOX_PROVIDER_REGISTRATION_FAILED)

    # 预构建 worker 安装包（异步）：凭据生成后即可一键安装，避免首次下载才打包
    # （首次构建含依赖 wheels 下载，耗时数秒至数分钟，放后台不阻塞响应）
    try:
        from src.kernel.worker_package import ensure_package_ready
        ensure_package_ready()
    except Exception as _e:
        log.warning(f"预构建 worker 安装包失败: {_e}")
    # [架构守护 3.0 · C3 整改] 凭据发放审计留痕：管理台发放 global（全平台可用，
    # 最高爆炸半径）必须可归因取证；user/repo 发放同批补齐（同一端点一套留痕口
    # 径）。detail 只记 id/name/scope/operator，不落 token 明文/哈希；ip 取请求
    # 来源（X-Forwarded-For 链尾为本机代理时由部署层保证可信）。
    try:
        from src.domains.mgmt.auth.audit import log_audit
        # create 端点签名无 Request 对象——user dict 里认证依赖已带 ip（api key/jwt
        # 解析时注入）；缺省时空串（log_audit 参数默认 ip=''）。
        log_audit("runtime_credential_issued",
                  user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  ip=str(user.get("ip") or user.get("client_ip") or ""),
                  detail={"cred_id": str(cred_id), "name": name, "scope": scope,
                          "owner": owner,
                          "admin_issued": _is_admin_ctx})
    except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断发放（token 只展示一次，阻断会造出无主凭据）
        log.warning("runtime credential audit log failed: %s", _ae)
    resp = {"token": token, "id": cred_id, "name": name, "scope": scope, "owner": owner,
            "cred_type": cred_type, "platform": platform, "provider_id": _sb_pid,
            "message": "token 仅展示一次，请立即保存"}
    if _sb_warnings:
        resp["warnings"] = _sb_warnings
    return resp

@router.put("/runtime-credentials/{cid}", operation_id="settings_runtime_credential_rename", summary="Rename runtime credential", description="Renames a credential (worker name); globally unique, duplicates rejected. owner/scope unchanged.")
@audited
def rename_runtime_credential(cid: str, body: RuntimeCredBody, user: dict = Depends(require_no_session_token)):
    """改名凭据（worker 名）：全局唯一，重名拒绝。owner/scope 不可改。"""
    from src.kernel.session_manager import db, db_lock
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "凭据名称不能为空"})
    with db_lock:
        c = db.cursor()
        try:
            # P3-5f-3：runtime_credentials 在 runtime 域（改名仅动 active 行）
            from src.kernel.domain_read import runtime_lib as _rt_lib_rn
            from src.kernel import cross_write as _xw_rn
            def _assert_rename_ok(_rn_rc: int) -> None:
                """受影响行=0 时区分「不存在 / 非 active / 同名幂等」。
                MySQL 只计数**实际变更**的行，把名字改成同值是 0 行；不能据此判失败，
                否则「只改 max_concurrent」的 PUT 会先撞 400。
                """
                if _rn_rc:
                    return
                st = _rt.read_one_any("runtime_credential_name_status", (cid,))
                if not st:
                    raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
                if (st[1] or "") != "active":
                    raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可改名"})
                # active 且 0 行 = 名称未变（同名幂等）→ 放行，继续同步 max_concurrent。

            _rn_n: dict = {}
            _rn_done = False
            _rt_rn = _rt_lib_rn(foreign_only=True)
            if _rt_rn is not None:
                _rt_rn_ok = _rt_rn

                def _apply_rn() -> None:
                    _rn_n["n"] = _rt_rn_ok.rename_runtime_credential(str(cid), name)

                _rn_done = _xw_rn.submit_if_lib(
                    _rt_rn_ok, "runtime", "runtime_credential_rename", f"rc-rename:{cid}:{name}",
                    {"cid": str(cid), "name": name}, _apply_rn, log)
            if _rn_done:
                _assert_rename_ok(int(_rn_n.get("n") or 0))
            else:
                # runtime_credentials 归运行域：改名写原语返回受影响行（任意拓扑）
                _assert_rename_ok(_rt.rename_runtime_credential(str(cid), name))
            # Issue #6734：同一 PUT 通道可同步 worker 总并发上限（-1=未提供→不修改，
            # 0=不限额）。不能写 `x or -1`：0 会被吞成 -1 导致无法清空上限。
            try:
                _mc_new = int(getattr(body, "max_concurrent", -1))
            except (TypeError, ValueError):
                _mc_new = -1
            if _mc_new >= 0:
                _rt.set_runtime_credential_max_concurrent(str(cid), _mc_new)
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            msg = str(e)
            if ("UNIQUE" in msg or "1062" in msg or "Duplicate" in msg) and "runtime_credentials.name" in msg:
                # sqlite: "UNIQUE constraint failed: ..."; MySQL: (1062, "Duplicate entry ... for key 'runtime_credentials.name'")
                # 只认 "UNIQUE" 字样在 MySQL 下匹配不到 → 误报 500（2026-08-17 实测）
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"改名失败: {e}"})
    return {"message": f"凭据已改名为 {name}"}

class RuntimeCredMaxConcurrentBody(BaseModel):
    # Issue #6734：worker（凭据）维度总并发上限。0=不限额；>=1=同凭据下全部引擎 active
    # 合计上限。独立更新入口，不与改名耦合（避免 MySQL 同名改名 affected=0 的 400）。
    max_concurrent: int = 0

@router.put("/runtime-credentials/{cid}/max-concurrent", operation_id="settings_runtime_credential_max_concurrent", summary="Set worker max concurrency", description="Sets the worker-level total concurrency cap for a credential (0 = unlimited). Independent of rename; owner/scope unchanged.")
@audited
def set_runtime_credential_max_concurrent(cid: str, body: RuntimeCredMaxConcurrentBody, user: dict = Depends(require_org_member)):
    """设置凭据的 worker 维度总并发上限（0=不限额）。仅凭据 owner 可改，仅 active 凭据可改。

    独立于改名通道：走 ``_any_cursor(write=True)``（单库/三库同一路由），不再复用改名
    结果做影响行判定。
    [架构守护 3.0 · #4348 A9 整改] 鉴权链与同文件 scope 端点同口径：
    ``require_org_member`` + 凭据归属校验（owner_name 必须等于调用方 username），
    修复先前仅 ``require_no_session_token``、任意已认证用户可改他人凭据并发上限
    （设 1 满载 / 设 0 解除限额引发 OOM）的越权面。
    """
    from src.kernel.session_manager import db, db_lock
    val = int(body.max_concurrent or 0)
    if val < 0:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "max_concurrent 不能为负数"})
    with db_lock:
        st = _rt.read_one_any("runtime_credential_owner_status", (cid,))
        if not st:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        # [架构守护 3.0 · #4348 A9] 归属校验与 scope/revoke 端点同款：仅 owner 可改。
        if (st[0] or "") != (user.get("username") or ""):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可修改并发上限"})
        if (st[1] or "") != "active":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可改并发上限"})
        # [架构守护 3.0 · #4348 C3] 写前取旧值供审计（old/new）；缺列（未迁移老库）
        # 时旧值按 0 记录，不阻断写。
        # [架构守护 3.0 · #4348 A11 整改] 旧值取数改走 runtime owner 的具名查询
        # `runtime_credential_max_concurrent`（_rt.read_one_any），禁止 mgmt 路由
        # `db.cursor()` 直连 runtime_credentials 表：三库拓扑下 mgmt 连接读不到
        # 该表，异常被吞后 old 值静默失真为 0，且形成 mgmt→runtime 跨域通道。
        _mc_old = 0
        try:
            _r_old = _rt.read_one_any("runtime_credential_max_concurrent", (cid,))
            if _r_old:
                _mc_old = int(_r_old[0] or 0)
        except Exception as _e_old:  # noqa: BLE001 - 审计旧值读取失败不阻断主写
            log.warning(f"set_runtime_credential_max_concurrent: old value read failed "
                        f"cid={cid}: {_e_old}")
        try:
            _rt.set_runtime_credential_max_concurrent(str(cid), val)
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"保存并发上限失败: {e}"})
    # [架构守护 3.0 · #4348 C3 整改] 写操作落审计（口径对齐 runtime_credential_issued）：
    # 记 cid、old/new、operator；审计失败不阻断写、只留 warning。
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_max_concurrent_set",
                  user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  ip=str(user.get("ip") or user.get("client_ip") or ""),
                  detail={"cid": str(cid), "old": _mc_old, "new": val})
    except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断写
        log.warning("runtime credential max-concurrent audit log failed: %s", _ae)
    return {"message": f"并发上限已设为 {val}", "max_concurrent": val}

class CredScopeBody(BaseModel):
    scope: str = "user"
    repo_key: str = ""
    # Issue #5237：切换为 repo 时可一次给出完整绑定集合（全量替换，集合首个为主仓库）
    repo_keys: list[str] = []

@router.put("/runtime-credentials/{cid}/scope", operation_id="settings_runtime_credential_scope", summary="Change credential scope", description="Switches a credential scope (repo/personal). Owner-only, active-only; global is not allowed.")
@audited
def change_credential_scope(cid: str, body: CredScopeBody, user: dict = Depends(require_org_member)):
    """切换凭据 scope（仓库/个人）。仅 owner 可操作，仅 active 凭据可改。不允许设为 global。"""
    from src.kernel.session_manager import db, db_lock
    scope = _normalize_scope(body.scope)
    if scope == "global":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "不允许设为全局，仅可切换仓库/个人"})
    raw_key = (body.repo_key or "").strip()
    # Issue #5237 A9：绑定集合只属于 repo 作用域。非 repo 传入仓库键会写出
    # 与 scope 不符的绑定行，令非成员借绑定表命中看到凭据——入口直接拒绝。
    if scope != "repo" and (raw_key or any(
            str(_item or "").strip() for _item in (body.repo_keys or []))):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "repo_key_not_allowed",
            "message": "非仓库作用域不允许指定 repo_key/repo_keys"})
    # Issue #5237：全量替换绑定集合（repo_keys 与 repo_key 并存时取并集，集合首个为主仓库）
    _scope_keys: list[str] = _norm_repo_key_list(
        [*(body.repo_keys or []), raw_key])
    if scope == "repo" and not _scope_keys:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库 scope 需填写 repo_key"})
    # Issue #5237 授权边界：切换 scope 时绑定集合同样必须都在调用方可见仓库内
    if scope == "repo":
        _assert_caller_owns_repos(user, _scope_keys)
    repo_key = _scope_keys[0] if _scope_keys else ""
    # Issue #371：切换 scope 时同步 org_id，消除「scope 已改但 org_id 仍是旧归属」的脏数据。
    # - repo scope：org_id 对齐到仓库所属组织（managed_repos.org_id 权威单一来源），无组织归属时置 ''；
    #   这样非个人组织视图按 org_id 过滤时 repo scope 引擎不会被错误滤除。
    # - user scope：org_id 对齐到当前操作者所在组织（用户在该组织下操作，设备应在该组织下可见）；
    #   个人组织操作时 org_id=个人组织 ID，非个人组织操作时 org_id=该组织 ID。
    _new_org_id = ""
    if scope == "repo" and repo_key:
        try:
            from src.domains.mgmt.user.org_db import get_org_id_by_repo_key
            _new_org_id = get_org_id_by_repo_key(repo_key)
        except Exception as _e:
            log.warning(f"change_credential_scope: resolve org_id for repo_key={repo_key} failed: {_e}")
            _new_org_id = ""
    elif scope == "user":
        _new_org_id = user.get("org_id") or ""
    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_ff9c0b_f
        _ru_lib_ff9c0b = _ru_lib_ff9c0b_f(foreign_only=True)
        if _ru_lib_ff9c0b is not None:
            row = _ru_lib_ff9c0b.read_one("runtime_credentials_ff9c0b", (cid,))
        else:
            # runtime_credentials 归运行域：具名查询（任意拓扑）
            row = _rt.read_one_any("runtime_credential_owner_status", (cid,))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        _owner, _status = row[0] or "", row[1] or ""
        if _status != "active":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可改 scope"})
        _uname = user.get("username") or ""
        if _owner != _uname:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可修改 scope"})
        # Issue #371：同步 scope/repo_key/owner_id/org_id 一次性落库。
        # - repo scope：owner_id=repo_key（与 worker 注册路径一致，Workers 页对 repo 设备的可见性
        #   判断走 from_repo_key(owner_id) in user_repos，owner_id 为空 → 同仓库其他成员永远看不到）；
        # - user scope：owner_id 清空（user scope 注册时按 owner_name 从 grape_accounts 重算，不依赖此字段）。
        _new_owner_id = repo_key if (scope == "repo" and repo_key) else ""
        # Issue #5237 C3：切换 scope 会全量重写绑定集合（授权/派发边界随之改变），
        # 审计需要旧集合做对比，必须在覆写前取。
        _old_scope_keys = [from_repo_key(k) for k in _rt.credential_repo_keys(int(cid)) or []]
        # P3-5f-2：凭据行 + 引擎行 + 重名合并全在 runtime 域 → 一个组合原语（同步直连，切 scope 要立刻生效）
        from src.kernel.domain_read import runtime_lib as _rt_lib_csc
        _rt_csc = _rt_lib_csc(foreign_only=True)
        if _rt_csc is not None:
            _csc = _rt_csc.change_credential_scope(str(cid), scope, repo_key or "",
                                                   _new_owner_id, _new_org_id)
            log.info(f"Credential scope changed via lib: cid={cid} scope={scope} "
                     f"repo_key={repo_key} org_id={_new_org_id} engines={_csc.get('engines')} "
                     f"merged={_csc.get('merged')}")
            _applied = _apply_credential_repo_keys(cid, _scope_keys, scope)
        else:
            # 凭据行 + 引擎行 + 同凭据重名合并是一个运行域组合原语（一次事务）；
            # 单库拓扑回落进程库，三库拓扑走 owner 连接 —— 与 lib 分支同一实现。
            _csc = _rt.change_credential_scope(str(cid), scope, repo_key or "",
                                               _new_owner_id, _new_org_id)
            log.info(f"Credential scope changed: cid={cid} scope={scope} repo_key={repo_key} "
                     f"engines={_csc.get('engines')} merged={_csc.get('merged')}")
            _applied = _apply_credential_repo_keys(cid, _scope_keys, scope)
    # Issue #5237 架构守护 C3：切换 scope 直接改变授权/派发边界，普通 log 无
    # append-only 链；detail 只记 cid/旧新集合/scope/operator，不落密钥。
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_scope_changed",
                  user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  ip=str(user.get("ip") or user.get("client_ip") or ""),
                  detail={"cred_id": int(cid),
                          "scope": scope,
                          "old_repo_keys": _old_scope_keys,
                          "new_repo_keys": _applied,
                          "operator": str(user.get("username") or "")})
    except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断已生效的 scope 写入
        log.warning("runtime credential scope audit log failed: %s", _ae)
    log.info(f"Credential scope changed: cid={cid} scope={scope} repo_key={repo_key} org_id={_new_org_id} "
             f"repo_keys={_applied}")
    return {"scope": scope, "repo_key": repo_key, "repo_keys": _applied}

class CredReposBody(BaseModel):
    # Issue #5237：全量替换绑定集合（集合首个为主仓库；空列表拒绝——repo 凭据至少绑一仓）
    repo_keys: list[str] = []

@router.put("/runtime-credentials/{cid}/repos",
            operation_id="settings_runtime_credential_repo_bindings",
            summary="Update credential repo bindings",
            description="Replaces the bound repository set of a repo-scoped credential. Owner-only, active-only, repo scope only.")
@audited
def update_credential_repos(cid: str, body: CredReposBody, user: dict = Depends(require_org_member)):
    """全量替换 repo 作用域凭据的绑定仓库集合（Issue #5237）。

    授权边界 = 绑定集合 ∪ 项目成员：增删绑定即改变该凭据可被哪些仓库的流水线
    与引擎派发使用，因此仅 owner 可改、仅 active 可改、仅 repo 作用域可改。
    """
    _cid = int(cid or 0)
    if _cid <= 0:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "凭据 id 无效"})
    # 全量替换语义——去空/去重后至少保留一个仓库，避免把凭据改成「无主仓库」导致
    # 派发断链（不再需要仓库凭据请改用 scope 切换为个人）。
    _keys: list[str] = _norm_repo_key_list(body.repo_keys or [])
    if not _keys:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "至少需要绑定一个仓库"})
    # Issue #5237 授权边界：全量替换后的绑定集合同样必须都在调用方可见仓库内
    _assert_caller_owns_repos(user, _keys)
    row = _rt.read_one_any("runtime_credential_scope_owner_status", (_cid,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
    _cscope, _cowner, _cstatus = (row[0] or ""), (row[1] or ""), (row[2] or "")
    if _cstatus != "active":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可修改绑定仓库"})
    if _cscope != "repo":
        raise HTTPException(status_code=400, detail={"code": 400,
                          "message": "仅仓库作用域凭据支持绑定仓库（个人/全局作用域不适用）"})
    if _cowner != (user.get("username") or ""):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可修改绑定仓库"})
    _old_keys = [from_repo_key(k) for k in _rt.credential_repo_keys(_cid)]
    _applied = _apply_credential_repo_keys(_cid, _keys, "repo")
    log.info(f"Credential repo bindings updated: cid={_cid} repo_keys={_applied} "
             f"by={user.get('username') or ''}")
    # Issue #5237 架构守护 C3：全量替换绑定集合直接改变授权/派发边界，普通 log 无
    # append-only 链；detail 只记 cid/旧新集合/operator，不落密钥。
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_repos_updated",
                  user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  ip=str(user.get("ip") or user.get("client_ip") or ""),
                  detail={"cred_id": _cid,
                          "old_repo_keys": _old_keys,
                          "new_repo_keys": _applied,
                          "operator": str(user.get("username") or "")})
    except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断已生效的绑定写入
        log.warning("runtime credential repos audit log failed: %s", _ae)
    return {"id": _cid, "repo_key": _applied[0] if _applied else "",
            "repo_keys": _applied}

@router.get("/runtime-credentials", operation_id="settings_runtime_credentials", summary="List runtime credentials", description="Lists runtime credentials without token_hash/plaintext.")
def list_runtime_credentials(user: dict = Depends(require_org_member)):
    """凭据列表（不含 token_hash / 明文），按组织过滤。

    非个人组织只显示 org_id 匹配的凭据（不含 global），外加**本人个人档**凭据
    （个人资源跟人走：自己在任一组织视图下都能看到/管理自己的 worker）；
    个人组织显示全部（兼容现有行为）。
    """
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.org_db import is_org_personal
    org_id = user.get("org_id", "")
    _uname = user.get("username") or ""
    _is_personal = is_org_personal(org_id) if org_id else True
    _own_rows: list = []
    if org_id and not _is_personal and _uname:
        try:
            _own_rows = [
                r for r in (_rt.read_all_any("runtime_credentials_list") or [])
                if str(r[3] or "").strip().lower() == "user"
                and str(r[5] or "").strip() == _uname]
        except Exception as _e_own:  # noqa: BLE001 - 补读失败不阻断列表（退回旧隔离）
            log.debug(f"list_runtime_credentials: own user creds read failed: {_e_own}")
            _own_rows = []
    _rc_lib = _creds_via_lib()
    if _rc_lib is not None:
        _rows = list(_rc_lib.list_runtime_credentials(org_id or "", _is_personal))
        _seen = {row.get("id") for row in _rows}
        for r in _own_rows:
            if r[0] in _seen:
                continue
            _rows.append({"id": r[0], "name": r[1], "device_name": r[2], "scope": r[3],
                          "owner_id": r[4], "owner_name": r[5], "status": r[6],
                          "last_seen_at": r[7], "created_at": r[8], "repo_key": r[9]})
        return {"credentials": [
            {**row, "last_seen_at": normalize_event_time(row["last_seen_at"]),
             "created_at": normalize_event_time(row["created_at"]),
             "repo_key": from_repo_key(row["repo_key"] or ""),
             # Issue #5237：完整绑定集合（剥平台前缀，前端展示/增删用）
             "repo_keys": _bare_repo_keys(row.get("repo_keys"))}
            for row in _rows
        ]}
    with db_lock:
        c = db.cursor()
        if org_id and not _is_personal:
            # 非个人组织：org_id 匹配 + 本人个人档（个人资源跟人走）
            _rc_rows = list(_rt.read_all_any("runtime_credentials_by_org", (org_id,)))
            _seen_ids = {r[0] for r in _rc_rows}
            _rc_rows.extend(r for r in _own_rows if r[0] not in _seen_ids)
        else:
            # 个人空间：平台全局 + 仓库档 + 只属于自己的个人档
            # （个人资源跟人走；他人个人凭据不进入任何视图）
            _rc_rows = [
                r for r in (_rt.read_all_any("runtime_credentials_list") or [])
                if str(r[3] or "").strip().lower() in ("global", "repo")
                or (str(r[3] or "").strip().lower() == "user"
                    and str(r[5] or "").strip() == _uname)]
        # Issue #5237：绑定集合一次批量取（按 credential_id 分组，避免逐行查询）
        _rc_bound = _rt.credential_repo_map([int(r[0]) for r in _rc_rows if r and r[0]])
        _rc_out = []
        for r in _rc_rows:
            _keys = list(_rc_bound.get(int(r[0]), []))
            if str(r[3] or "") == "repo":
                for _raw in (r[9] or "", r[4] or ""):
                    _key = str(_raw or "").strip()
                    if _key and _key not in _keys:
                        _keys.append(_key)
            _rc_out.append(
                {"id": r[0], "name": r[1], "device_name": r[2] or "", "scope": r[3],
                 "owner_id": r[4], "owner": r[5] or "", "status": r[6],
                 "last_seen_at": normalize_event_time(r[7]),
                 "created_at": normalize_event_time(r[8]),
                 "repo_key": from_repo_key(r[9] or ""),
                 "max_concurrent": int(r[10] or 0) if len(r) > 10 else 0,
                 "repo_keys": _bare_repo_keys(_keys)})
        return {"credentials": _rc_out}

def _cleanup_scene_engine_runtime_ids(rid_list: list):
    """清理场景配置中引用了即将被删除的 runtime_id 的 engine_runtime_ids（Issue #250）。

    扫描 devops_pipeline_scene 所有活跃场景的 nodes_json，
    从每个 node 的 engine_runtime_ids 中移除在 rid_list 中的 ID，回写 DB。

    引擎绑定真实性同步：实现已抽至 engine_select.cleanup_scene_engine_bindings（与
    离线超阈值解绑共用），本函数保留为薄包装（调用点不变，行为等价）。
    """
    from src.domains.runtime.public import cleanup_scene_engine_bindings
    cleanup_scene_engine_bindings(rid_list)


def _sb_revoke_cleanup(cid: int, owner_name: str = "") -> dict:
    """[沙箱凭据] 吊销级联：清理该凭据关联的沙箱 Provider（纯 DB，v3 收缩版）。

    [次序修复 12-02] owner_name：吊销主流程 purge 凭据行先于本函数——relay Key
    回收要反查 owner 的 AK/SK，行删了反查必空，必须由调用方在 purge 前捕获传入
    （空串=未捕获，回收钩子兜底反查，行存在时可命中）。

    [沙箱迁移 i7 漏移植恢复 2026-11-11] —— i7 settings.py:2060 段，此前整段丢失
    （§清单高危点位二次丢失）。2026-10-30 用户裁定（spec §8.1 终版）：不主动 kill
    平台侧沙箱——沙箱有平台超时回收，主动杀使吊销依赖平台可达性，全部收缩掉。
    运行中沙箱由吊销端点前置弹窗确认（409 + confirm=true），用户知情后自行决定。

    级联（全本地 DB，无平台调用）：
    1. 删 grape_t_engine_template_binding + grape_t_sandbox_templates（该 Provider 的）
    2. 删 grape_t_sandbox_provider_config 行
    3. grape_t_cloud_sandboxes 保留（用户裁定：系统识别到的运行沙箱记录是用户去平台
       手动清理的对账依据）——仅 state 置 orphaned、provider 清零防悬空 JOIN
    4. 孤儿 Provider 兜底（悬空 runtime_credential_id 的行，历史产物残留）
    """
    result = {"deleted_templates": 0, "provider_deleted": False, "orphan_providers": 0}
    from src.kernel.session_manager import db, db_lock
    # [CS7-02] relay Key 回收在 devbox 内做外呼（urlopen timeout=30），必须在任何
    # db_lock 之外执行；持锁跨网络 IO 会阻塞其它吊销/写路径。此调用自读
    # provider_config.extra_config（无档案返回 None），此刻行尚未删除，语义不变
    # （自动换发凭据才回收，手填外部 Key 无 relay_key_id 不碰）。
    # relay 删除失败不阻断本地吊销——结果对象带指引供 UI 弹窗提示手动清理。
    try:
        from .devbox import revoke_relay_key_for_credential
        _relay_cleanup = revoke_relay_key_for_credential(cid, owner_name)
        if _relay_cleanup is not None:
            result["relay_key_cleanup"] = _relay_cleanup
    except Exception as _re:
        log.warning(f"revoke-cleanup relay key recycle failed (non-blocking): {_re}")
    try:
        with db_lock:
            c = db.cursor()
            _prov_ids = _provider_repo.provider_ids_by_runtime_credential(c, cid)
            prov = _prov_ids[0] if _prov_ids else None
            # [吊销文案分流] 关联 Provider 存在 = 沙箱凭据（普通 worker 凭据无 Provider 关联）
            # ——吊销端点据此决定 toast 是否带"机器侧旧 worker 实例将自动退出"
            result["cred_type"] = "sandbox" if prov else "worker"
            if prov:
                provider_id = prov
                c.execute("SELECT COUNT(*) FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
                result["deleted_templates"] = c.fetchone()[0] or 0
                c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (provider_id,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
                _provider_repo.delete_provider_config(c, provider_id)
                # 沙箱记录保留：state 置 orphaned（凭据已删无人再更新），provider 清零防悬空。
                # G-02：该表归 runtime，mgmt 不得直连——经 runtime public 原语执行
                try:
                    _rt.mark_cloud_sandboxes_orphaned_by_provider(provider_id)
                except Exception as _se:
                    log.warning(f"revoke-cleanup mark sandboxes orphaned failed: {_se}")
                result["provider_deleted"] = True
            # 孤儿 Provider 兜底：runtime_credential_id 悬空的行整体清理。
            # G-02：runtime_credentials 归 runtime——存活 id 集经 public 具名查询取
            _cred_ids = [int(r[0]) for r in (_rt.read_all_any("runtime_credential_all_ids", ()) or [])]
            _orphans = _provider_repo.delete_orphan_provider_configs(c, _cred_ids)
            result["orphan_providers"] = _orphans if _orphans > 0 else 0
            db.commit()
        log.info(f"revoke-cleanup: cred={cid} provider={prov if prov else 0} "
                 f"templates={result['deleted_templates']} orphans={result['orphan_providers']}")
    except Exception as e:
        log.warning(f"revoke-cleanup for cred {cid} failed (non-blocking): {e}")
    return result


@router.post("/runtime-credentials/{cid}/revoke", operation_id="settings_runtime_credential_revoke", summary="Revoke runtime credential", description="Revokes and deletes a worker credential: removes the credential row and cascades its agent_runtimes via the unified explicit cleanup chain (pool/capabilities/session/binding/scene references cleaned with a reconciliation report); runtime_session bindings are reset. For sandbox credentials (spec 8.1 v3): returns 409 with active_sandboxes when running sandbox records exist unless confirm=true (platform sandboxes are NOT killed — they time out on the platform or are cleaned manually per preserved grape_t_cloud_sandboxes records); provider/templates deleted in DB, grape_t_cloud_sandboxes rows preserved as orphaned.")
@audited
def revoke_runtime_credential(cid: int, confirm: bool = False, user: dict = Depends(require_no_session_token), request: Request = None):
    """吊销并删除 worker 记录：删 runtime_credentials 行 + 级联删其 agent_runtimes 行。

    [架构守护 3.0 · #2644 第2轮 A9 整改] admin_override/operator 曾作为本路由签名的
    标量参数——FastAPI 会把非模型/非 Depends 的标量入参绑定为 **query 参数**，
    导致任意登录用户可 `?admin_override=true` 越权吊销任意凭据。现签名只保留
    cid/confirm/user/request（confirm 本就是既有公开语义：沙箱二次确认），
    管理特权走私有 impl 的 keyword-only 参数（不经 HTTP 暴露）。
    """
    return _revoke_runtime_credential_impl(cid, confirm=confirm, user=user, request=request)


def _revoke_runtime_credential_impl(cid: int, *, confirm: bool = False, user: dict = None, request: Request = None,
                                    admin_override: bool = False, operator: "int | str" = ""):
    """吊销实现（私有，非路由）：admin_override 仅由管理台路由在服务端内部显式传入，
    operator 为管理员 id（C7 强制吊销审计归属用）。绝不可作为 HTTP 可见参数。"""
    """吊销并删除 worker 记录：删 runtime_credentials 行 + 级联删其 agent_runtimes 行。

    2026-08-17 用户指示「吊销=删除」：删除后 token 即刻失效（_auth_credential
    查不到 → 401）、凭据名释放可复用（全局唯一键不再被 revoked 行占用）。
    级联清理（Issue #646 统一显式清理链 + 对账报告，RESTRICT FK 兜底防漏）：
    - agent_runtimes：该凭据注册的引擎行一并删除（删除前先显式清理引用）
    - agent_type_runtime_pool / engine_capabilities：引用行显式删除
    - devops_agent_session.runtime_id：置 0（dashboard 红字「无 engine」，如实反映）
    - devops_agent_runtime_binding：绑定行删除
    - devops_pipeline_scene.nodes_json：清理 engine_runtime_ids 悬空引用（Issue #250）
    - 历史 agent_tasks：按快照语义保留 uid+名称，恢复走 /api/events/{seq}/redispatch
      （pick_engine 重新绑定后 requeue，见 engine-selection-claim-pool-2026-08.md）。
    """
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_3cd287_f
        _ru_lib_3cd287 = _ru_lib_3cd287_f(foreign_only=True)
        if _ru_lib_3cd287 is not None:
            _row = _ru_lib_3cd287.read_one("runtime_credentials_3cd287", (cid,))
        else:
            # runtime_credentials 归运行域：具名查询（任意拓扑）
            _row = _rt.read_one_any("runtime_credential_owner_name", (cid,))
        if not _row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        # [次序修复 12-02] purge 会删掉凭据行：owner 先捕获，供沙箱级联里 relay Key
        # 回收反查 AK/SK 用（凭据行删除后反查必空）。
        _row_owner_name = (_row[0] or "") if _row else ""
        # [沙箱迁移 i7] cred_type 归运行域：具名查询取凭据形态（沙箱 409 门禁/吊销文案用）
        _cred_type = "worker"
        try:
            _ct_row = _rt.read_one_any("runtime_credential_type_by_id", (cid,))
            _cred_type = ((_ct_row[0] if _ct_row else "") or "worker").lower()
        except Exception:
            _cred_type = "worker"
        # 扫雷⑨-H2：归属校验（仅 owner 可吊销，对齐同文件 scope 端点范式）。
        # [架构守护 A9 整改] 本校验上移至沙箱门禁之前：reconcile 台账 stale 标记与
        # C7 强制吊销审计都是写操作，放在归属校验之后会让任意登录用户对他人的
        # cid 发起 confirm=true 时先产生跨租户写再吃 403（污染台账状态 + 注入
        # 「从未发生的吊销」审计记录）。
        _owner = _row[0] or ""
        # [架构守护 3.0 · #2644 A9 整改] 管理台吊销走显式 admin_override 能力参数
        # （require_admin 已在外层完成管理员鉴权），不再伪造 owner 身份通过本校验；
        # operator 记录实际操作的管理员（供强制吊销的 C7 审计归属），身份语义不再
        # 混入同一个 user dict（id=管理员/username=凭据 owner 的伪装形态已废弃）。
        if not admin_override and _owner != (user.get("username") or ""):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可吊销"})
        # 前置门禁（仅沙箱凭据，spec §8.1 v3）：running 沙箱记录存在 → 409 弹窗
        if _cred_type == "sandbox":
            try:
                # G-02：grape_t_cloud_sandboxes 归 runtime、sandbox_provider_config 归 mgmt。
                # 原具名查询用子查询跨库读（必然失败），改为两步编排。
                # [Issue #4453 S-C4 吊销死锁] 先懒清扫僵尸行再计数：egress 断言失败/
                # worker 被杀留下的 creating/running 僵尸行会永久堵死吊销（单凭据多实例现场：
                # <credential_id redacted>）。reconcile 只 UPDATE 台账（不删行、不调平台），随后
                # cloud_sandboxes_active_count 用同一活性三态判据计数——门禁与计数同源。
                # 保留 fail-open：算不出活性就允许吊销（方向正确，宁可放过不误堵）。
                # [架构守护 A9 整改] owner 校验必须先于本门禁块：reconcile 的台账 stale 标记与
                # C7 强制吊销审计都是写操作，若放在 owner 校验之后执行，任意持 USER_SCOPE 的
                # 登录用户对他人的 cid 发起 confirm=true 会在吃 403 之前先污染他人台账状态、
                # 并注入一条「从未发生的吊销」审计记录（跨租户写早于归属校验）。
                from src.domains.mgmt import public as _mg_pids
                from src.domains.runtime import public as _rt_cnt
                _pids = _mg_pids.sandbox_provider_ids_by_credential(cid)
                try:
                    _rt_cnt.reconcile_stale_cloud_sandboxes(_pids)
                except Exception as _rc_e:  # noqa: BLE001 - 清扫失败不阻断计数
                    log.warning(f"revoke {cid}: stale reconcile failed (non-blocking): {_rc_e}")
                _active = _rt_cnt.cloud_sandboxes_active_count(_pids)
                if _active > 0 and not confirm:
                    raise HTTPException(status_code=409, detail={
                        "code": 409, "active_sandboxes": _active,
                        "message": f"当前有 {_active} 个活跃沙箱（任务未结束）"})
                if _active > 0 and confirm:
                    # [Issue #4453 S-C7] 强制吊销必须留痕：前端 409 后带 confirm=true 二次
                    # 确认才走到这里；v3 裁定「吊销不 kill 平台箱」→ 这些箱会变成孤儿，
                    # 必须有日志可查（谁在什么时候带着几个活跃箱强制吊销的）。
                    log.warning(f"revoke {cid}: FORCED with {_active} active sandbox(es) — "
                                f"platform sandboxes stay alive (orphaned) per v3 policy")
                    # C7 审计落账（detail 只记数量与凭据 id，不记明文）：
                    try:
                        from src.domains.mgmt.auth import audit as _c7_audit
                        _c7_audit.log_audit(
                            "runtime_credential_force_revoke",
                            operator_id=((user.get("id") if isinstance(user, dict) else 0) or 0)
                                        if not admin_override else operator,
                            ip=(request.client.host if request is not None and request.client else ""),
                            detail={"credential_id": cid, "active_sandboxes": _active,
                                    **({"admin_override": True} if admin_override else {})})
                    except Exception as _c7e:  # noqa: BLE001 - 审计失败不阻断吊销主流程
                        log.warning(f"forced revoke audit failed for cred {cid}: {_c7e}")
            except HTTPException:
                raise
            except Exception as _gate_e:  # noqa: BLE001 - fail-open：宁可放过不误堵（有意取舍）
                # Informational 3 留痕：成因二分——僵尸行/判据类错误 vs 台账表或
                # 拓扑不可读（后者意味着活性判据整体失明，需可观测）。
                _msg = str(_gate_e)
                if "1146" in _msg or "doesn't exist" in _msg or "table" in _msg.lower():
                    log.warning(f"revoke gate: sandbox ledger unreadable for cred {cid} "
                                f"(fail-open): {_gate_e}")
                else:
                    log.info(f"revoke gate: active-count check failed for cred {cid} "
                             f"(zombie-row/judgement path, fail-open): {_gate_e}")
        # P3-5f-2：吊销是安全动作，必须**立刻**生效（token 不能有窗口期）→ 同步直连组合原语，
        # 不排队等排水。runtime 半区（会话摘绑 + 能力 + 引擎行 + 凭据行）一次事务完成；
        # mgmt 半区（场景 nodes_json 悬空引用）由本函数收尾提交。
        from src.kernel.domain_read import runtime_lib as _rt_lib_purge
        _rt_purge = _rt_lib_purge(foreign_only=True)
        if _rt_purge is not None:
            _purged = _rt_purge.purge_runtime_credential(str(cid))
            _purged_rids = [int(x) for x in (_purged.get("rids") or [])]
            if _purged_rids:
                from src.domains.runtime.public import cleanup_scene_engine_bindings as _csb_purge
                # commit=False：修掉"在调用方事务中途提前提交"的旧缺陷
                _csb_purge(_purged_rids, commit=False)
            db.commit()
            log.info(f"revoke {cid} via lib: engines={_purged.get('engines')} "
                     f"sessions={_purged.get('sessions')} chat_sessions={_purged.get('chat_sessions')} "
                     f"caps={_purged.get('caps')}")
            # [内部缺陷编号脱敏·revoke级联] 沙箱级联是吊销契约（docstring/spec §8.1 v3）的一部分，
            # 与走哪条 purge 分支无关——统一在临界区外收尾（见下），避免 relay Key 回收的
            # 外呼网络 IO 持 db_lock。
        else:
            # 运行域半区（会话摘绑 + 能力 + 引擎行 + 凭据行）是 owner 域的组合原语，一次事务：
            # 单库拓扑回落进程库，三库拓扑走 owner 连接，与 lib 分支同一实现。
            _purged = _rt.purge_runtime_credential(str(cid))
            _purged_rids = [int(x) for x in (_purged.get("rids") or [])]
            if _purged_rids:
                # mgmt 半区：清理场景 nodes_json 里对被删 runtime 的悬空引用（Issue #250）
                _cleanup_scene_engine_runtime_ids(_purged_rids)
            log.info(f"revoke {cid}: engines={_purged.get('engines')} "
                     f"sessions={_purged.get('sessions')} chat_sessions={_purged.get('chat_sessions')} "
                     f"caps={_purged.get('caps')}")
    # 沙箱链级联（模板/绑定/Provider 删除 + 沙箱记录置 orphaned + 孤儿兜底）连同 relay Key
    # 回收（devbox urlopen 外呼）——必须在 db_lock 之外执行，否则吊销链持锁跨网络 IO。
    # prov/templates/binding 删除与台账 orphaned 仍是本地 DB；relay 回收读 extra_config
    # 在删除之前（行仍在）。
    _sb_cleanup = _sb_revoke_cleanup(cid, _row_owner_name)
    log.info(f"revoke {cid} sandbox cleanup: {_sb_cleanup}")
    # [DevBox 第四卡] relay Key 回收结果透传（status=failed 时 UI 弹窗指引手动清理）
    return {"message": f"凭据 {cid} 已吊销并删除", **({"cred_type": _sb_cleanup["cred_type"]} if _sb_cleanup.get("cred_type") else {}), **({"relay_key_cleanup": _sb_cleanup["relay_key_cleanup"]} if _sb_cleanup.get("relay_key_cleanup") else {})}

class ExecModeBody(BaseModel):
    mode: str

@router.get("/execution-mode", operation_id="settings_execution_mode_get", summary="Get execution mode", description="Returns the current execution mode.")
def get_execution_mode_api(user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import get_execution_mode
    return {"mode": get_execution_mode()}

@router.get("/pipeline-mode", operation_id="settings_pipeline_mode_get", summary="Get pipeline mode", description="Returns the current pipeline mode.")
def get_pipeline_mode_api(user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import is_plugin_mode
    return {"mode": "plugin" if is_plugin_mode() else "legacy"}

@router.put("/pipeline-mode", operation_id="settings_pipeline_mode_set", summary="Set pipeline mode", description="Sets the pipeline mode.")
@audited
def set_pipeline_mode_api(body: dict, user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import set_meta_value
    mode = (body.get("mode") or "").strip().lower()
    if mode not in ("plugin", "legacy"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "mode 必须为 plugin 或 legacy"})
    set_meta_value("pipeline_mode", mode)
    return {"message": f"管线模式已切换为 {'插件模式' if mode == 'plugin' else '传统模式'}", "mode": mode}

@router.put("/execution-mode", operation_id="settings_execution_mode_set", summary="Set execution mode", description="Sets the execution mode.")
@audited
def set_execution_mode_api(body: ExecModeBody, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import set_execution_mode
    if body.mode not in ("auto", "direct", "queue_remote"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "mode 必须为 auto/direct/queue_remote（queue_local 已废除）"})
    set_execution_mode(body.mode)
    return {"message": f"执行模式已切换为 {body.mode}", "mode": body.mode}

class EngineTagBody(BaseModel):
    tag: str
    priority: int = 50

class EngineTagUpdateBody(BaseModel):
    priority: int = 50
    enabled: int = 1

def _sync_agent_tags(rid: int, cursor):
    """engine_capabilities 变更后，回写 agent_runtimes.agent_tags（JSON 快照）。

    agent_tags 是 engine_capabilities 中 enabled=1 的 tag 列表的 JSON 表示，
    供前端展示用。此函数确保两表一致。
    """
    from src.kernel.domain_read import runtime_lib as _runtime_lib_sync
    _rtl_sync = _runtime_lib_sync()
    if _rtl_sync is not None:
        tags = _rtl_sync.list_engine_tags(rid, enabled_only=True)
    else:
        # engine_capabilities / agent_runtimes 均归运行域：具名查询 + 写原语（任意拓扑）
        tags = [r[0] for r in _rt.read_all_any("engine_cap_tags_sorted", (rid,))]
    # P3-5f-2：agent_tags 写在 runtime 域（同域进程或 lib 不可用时回落调用方 cursor）
    from src.kernel.domain_read import runtime_lib as _rt_lib_tags
    from src.kernel import cross_write as _xw_tags
    _rt_tags = _rt_lib_tags(foreign_only=True)
    if _rt_tags is not None:
        _rt_tags_ok = _rt_tags
        if _xw_tags.submit_if_lib(
                _rt_tags_ok, "runtime", "agent_tags_set", f"agent-tags:{rid}",
                {"runtime_id": int(rid), "tags": list(tags)},
                lambda: _rt_tags_ok.set_agent_tags(int(rid), list(tags)), log):
            return
    _rt.set_agent_tags(int(rid), list(tags))

def _audit_engine_tag_change(action: str, rid: int, tag: str, user: dict,
                             request: Request | None = None, **extra) -> None:
    """标签写入审计（Issue #3396 F2 / C3）。

    audit_logs 归 mgmt，本文件即 mgmt 域，直接经 auth.audit 写；detail 只记标识与
    变更值，不含任何凭据原文。审计失败只告警，不回滚已提交的标签写入。
    """
    try:
        from src.domains.mgmt.auth import audit as _auth_audit
        _auth_audit.log_audit(
            "engine_tag_change",
            operator_id=user.get("id") or 0,
            ip=(request.client.host if request is not None and request.client else ""),
            detail={"runtime_id": rid, "tag": tag, "action": action,
                    "operator": user.get("username") or "", **extra})
    except Exception as _ae:
        log.warning(f"engine tag audit failed: action={action} rid={rid} tag={tag}: {_ae}")


@router.get("/agent-runtimes/{rid}/tags", operation_id="settings_engine_tags", summary="List engine tags", description="Lists an engine's tags.")
def get_engine_tags(rid: int, user: dict = Depends(require_no_session_token)):
    """获取引擎的标签列表"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _runtime_lib_et
            _rtl_et = _runtime_lib_et()
            if _rtl_et is not None:
                rows = [(r[0], r[1], r[2], r[3], None, None)
                        for r in _rtl_et.list_engine_capabilities(rid)]
            else:
                from src.kernel.domain_read import runtime_lib as _ru_lib_440c87_f
                _ru_lib_440c87 = _ru_lib_440c87_f(foreign_only=True)
                if _ru_lib_440c87 is not None:
                    rows = _ru_lib_440c87.read_all("engine_capabilities_440c87", (rid,))
                else:
                    # engine_capabilities 归运行域：具名查询（任意拓扑）
                    rows = _rt.read_all_any("engine_caps_by_runtime", (rid,))
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    return {"tags": [
        {"id": r[0], "tag": r[1], "priority": r[2],
         "enabled": bool(r[3]), "created_at": r[4], "updated_at": r[5]}
        for r in rows
    ]}

@router.post("/agent-runtimes/{rid}/tags", operation_id="settings_engine_tag_create", summary="Add engine tag", description="Adds an engine tag (idempotent: updates if present).")
@audited
def add_engine_tag(rid: int, body: EngineTagBody, request: Request,
                   user: dict = Depends(require_settings_runtime_owner_or_admin)):
    """为引擎添加标签（幂等：已有则更新）"""
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    tag = (body.tag or "").strip().lower()
    # 值域单一来源（架构守护 M3）：与 PUT tags / 派发守卫共用 role_tag_domain()，
    # 新增角色时不会只有一侧更新。单标签接口不接受 'all'（全能由 PUT tags 折叠产生）。
    from src.domains.runtime.public import role_tag_domain as _role_domain
    _roles = [r for r in _role_domain() if r != "all"]
    if tag not in _roles:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"无效标签: {tag}，可选: {'/'.join(_roles)}"})
    with db_lock:
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _rt_lib_ex2
            _ex2 = _rt_lib_ex2(foreign_only=True)
            _ex_hit = (_ex2.read_one("runtime_exists", (rid,)) is not None) if _ex2 is not None else None
            if _ex_hit is None:
                # agent_runtimes 归运行域：具名查询（任意拓扑）
                _ex_hit = _rt.read_one_any("runtime_exists_any", (rid,)) is not None
            if not _ex_hit:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在"})
            from src.kernel.domain_read import runtime_lib as _rt_ins
            _rti = _rt_ins()
            if _rti is not None:
                from src.kernel import cross_write as _xw_ins
                _xw_ins.submit("runtime", "engine_cap_upsert", f"cap-upsert:{rid}:{tag}",
                               {"rid": rid, "tag": tag, "priority": body.priority},
                               lambda: _rti.upsert_engine_capability(rid, tag, priority=body.priority))
            else:
                # engine_capabilities 归运行域：可移植两段式 upsert（原 ON DUPLICATE 只在 MySQL 合法）
                _rt.upsert_engine_capability(rid, tag, priority=body.priority)
            _sync_agent_tags(rid, c)
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    log.info(f"Engine tag added: runtime={rid} tag={tag} priority={body.priority}")
    _audit_engine_tag_change("add", rid, tag, user, request, priority=body.priority)
    return {"message": f"标签 {tag} 已添加", "tag": tag}

@router.put("/agent-runtimes/{rid}/tags/{tag}", operation_id="settings_engine_tag_update", summary="Update engine tag", description="Updates an engine tag configuration.")
@audited
def update_engine_tag(rid: int, tag: str, body: EngineTagUpdateBody, request: Request,
                            user: dict = Depends(require_settings_runtime_owner_or_admin)):
    """修改引擎标签配置"""
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    tag = tag.strip().lower()
    with db_lock:
        if not int(body.enabled or 0):
            _guard_last_role_or_400(rid, tag)
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _rt_upd
            _rtu = _rt_upd()
            if _rtu is not None:
                from src.kernel import cross_write as _xw_upd
                _updated = {"n": 0}

                def _apply_upd():
                    _updated["n"] = _rtu.update_engine_capability(rid, tag, body.priority, body.enabled)

                _xw_upd.submit("runtime", "engine_cap_update", f"cap-upd:{rid}:{tag}",
                               {"rid": rid, "tag": tag, "priority": body.priority,
                                "enabled": body.enabled}, _apply_upd)
                _rowcount_upd = _updated["n"]
            else:
                # engine_capabilities 归运行域：写原语返回受影响行（任意拓扑）
                _rowcount_upd = _rt.update_engine_capability(rid, tag, body.priority, body.enabled)
            if _rowcount_upd == 0:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "标签不存在"})
            _sync_agent_tags(rid, c)
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    _audit_engine_tag_change("update", rid, tag, user, request,
                              priority=body.priority, enabled=body.enabled)
    return {"message": f"标签 {tag} 已更新"}

def _guard_last_role_or_400(rid: int, tag: str) -> None:
    """不允许把最后一个角色行删掉/停用（空角色行在 Issue #3396 后是 fail-closed）。

    判定走运行域 public 具名原语 `removing_leaves_no_role`（mgmt 不直连 runtime 表）。
    """
    # QA 复审 Info：派生行（engine:/scene:/scope:）与领域外标签不参与「最后一个角色」判定，
    # 也不该被它挡住 —— 零角色行的引擎删派生行必须照常成功。存在性先判，交给上层 404。
    try:
        from src.domains.runtime.public import role_tag_domain as _role_domain
        if tag not in _role_domain():
            return
        from src.domains.runtime.public import engine_cap_tag_exists as _tag_exists
        if not _tag_exists(rid, tag):
            return
    except Exception as _de:  # noqa: BLE001
        log.warning(f"engine tag guard pre-check failed (rid={rid} tag={tag}): {_de}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "ROLE_GUARD_UNAVAILABLE",
            "message": "暂时无法校验标签状态，已拒绝本次修改，请稍后重试",
        })
    try:
        from src.domains.runtime.public import removing_leaves_no_role as _no_role
        _empty = _no_role(rid, tag)
    except Exception as _ge:  # noqa: BLE001
        # QA 架构守护 I3：守卫自身故障必须 fail-closed——放行等于让「禁止清空」失效，
        # 与守卫目标相反。这里拒绝本次操作（503，可重试），而不是静默删除。
        log.warning(f"engine tag last-role guard failed (rid={rid} tag={tag}): {_ge}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "ROLE_GUARD_UNAVAILABLE",
            "code_note": "last-role guard unavailable, refusing to change tags",
            "message": "暂时无法校验角色数量，已拒绝本次修改，请稍后重试",
        }) from _ge
    if _empty:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "EMPTY_ROLE_TAGS",
            "message": "至少要保留一个角色（「全能」或任一角色），不能全部取消——空角色会让该引擎对任何任务都不再可选",
        })


@router.delete("/agent-runtimes/{rid}/tags/{tag}", operation_id="settings_engine_tag_delete", summary="Delete engine tag", description="Deletes an engine tag.")
@audited
def delete_engine_tag(rid: int, tag: str, request: Request,
                      user: dict = Depends(require_settings_runtime_owner_or_admin)):
    """删除引擎标签（不允许删掉最后一个角色行，见 2026-11-23 裁定）"""
    from src.kernel.session_manager import db, db_lock
    tag = tag.strip().lower()
    # QA I3：判定与删除放在同一把锁内，避免 check-then-act 竞态（并发两次删除各看到 2 行）
    with db_lock:
        _guard_last_role_or_400(rid, tag)
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _rt_del
            _rtd = _rt_del()
            if _rtd is not None:
                from src.kernel import cross_write as _xw
                _deleted = {"n": 0}

                def _apply_del():
                    _deleted["n"] = _rtd.delete_engine_capability(rid, tag)

                _xw.submit("runtime", "engine_cap_delete",
                           f"cap-del:{rid}:{tag}", {"rid": rid, "tag": tag}, _apply_del)
                _rowcount_del = _deleted["n"]
            else:
                # engine_capabilities 归运行域：写原语返回受影响行（任意拓扑）
                _rowcount_del = _rt.delete_engine_capability(rid, tag)
            if _rowcount_del == 0:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "标签不存在"})
            _sync_agent_tags(rid, c)
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    log.info(f"Engine tag deleted: runtime={rid} tag={tag}")
    _audit_engine_tag_change("delete", rid, tag, user, request)
    return {"message": f"标签 {tag} 已删除"}

class EventActionFilterBody(BaseModel):
    event_type: str
    action: str
    allow: int = 0              # 0=过滤 1=放行 2=副作用-only
    actor: str = "any"          # user / bot / any
    require_changes: str = ""   # JSON 数组字符串，如 '["description"]'
    block_changes: str = ""     # JSON 数组字符串，命中即过滤，如 '["assignees","labels"]'
    handle_side_effect: str = ""
    priority: int = 0
    enabled: int = 1

class EventActionFilterUpdateBody(BaseModel):
    allow: int | None = None
    actor: str | None = None
    require_changes: str | None = None
    block_changes: str | None = None
    handle_side_effect: str | None = None
    priority: int | None = None
    enabled: int | None = None

@router.get("/event-action-filters", operation_id="settings_event_action_filters", summary="List event action filter rules", description="Lists all event action filter rules (hot-reloadable).")
def list_event_action_filters(user: dict = Depends(require_no_session_token)):
    """查看全部事件 action 过滤规则（可配置热生效）。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            # 兼容旧表（无 block_changes）
            cols = [r[1] for r in c.execute("PRAGMA table_info(event_action_filter)").fetchall()]
            if "block_changes" in cols:
                c.execute("SELECT id, event_type, action, allow, actor, require_changes, block_changes, handle_side_effect, "
                          "priority, enabled FROM event_action_filter ORDER BY event_type, action")
                rows = c.fetchall()
            else:
                # event_action_filter 归本域（mgmt）：直接本域查询，不再经 runtime lib
                c.execute("SELECT id, event_type, action, allow, actor, require_changes, '', handle_side_effect, "
                          "priority, enabled FROM event_action_filter ORDER BY event_type, action")
                rows = c.fetchall()
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    return {"rules": [
        {"id": r[0], "event_type": r[1], "action": r[2], "allow": r[3], "actor": r[4] or "any",
         "require_changes": r[5] or "", "block_changes": r[6] or "", "handle_side_effect": r[7] or "",
         "priority": r[8], "enabled": r[9]}
        for r in rows
    ]}

@router.post("/event-action-filters", operation_id="settings_event_action_rule_create", summary="Add event action filter rule", description="Adds an event action filter rule (idempotent: skips an existing event_type x action combo).")
@audited
def add_event_action_rule(body: EventActionFilterBody, user: dict = Depends(require_no_session_token)):
    """新增事件 action 过滤规则（幂等：同 event_type×action 已存在则跳过）。"""
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT 1 FROM event_action_filter WHERE event_type=? AND action=?", (body.event_type, body.action))
            if c.fetchone():
                raise HTTPException(status_code=409, detail={"code": 409, "message": "该事件/动作规则已存在"})
            # P3-5h：event_action_filter 在 runtime 域
            from src.kernel.domain_read import mgmt_lib as _rt_lib_ar
            from src.kernel import cross_write as _xw_ar
            _ar_done = False
            _ar_fields = {
                "event_type": body.event_type, "action": body.action, "allow": body.allow,
                "actor": body.actor, "require_changes": body.require_changes,
                "block_changes": body.block_changes,
                "handle_side_effect": body.handle_side_effect,
                "priority": body.priority, "enabled": body.enabled,
            }
            _rt_ar = _rt_lib_ar(foreign_only=True)
            if _rt_ar is not None:
                _rt_ar_ok = _rt_ar
                _ar_done = _xw_ar.submit_if_lib(
                    _rt_ar_ok, "mgmt", "event_action_filter_add",
                    f"eaf-add:{body.event_type}:{body.action}",
                    {**_ar_fields, "created_at": now},
                    lambda: _rt_ar_ok.add_event_action_filter(_ar_fields, now), log)
            if not _ar_done:
                c.execute(
                    "INSERT INTO event_action_filter (event_type, action, allow, actor, require_changes, block_changes, handle_side_effect, priority, enabled, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (body.event_type, body.action, body.allow, body.actor, body.require_changes,
                     body.block_changes, body.handle_side_effect, body.priority, body.enabled, now, now))
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    return {"message": "规则已添加", "event_type": body.event_type, "action": body.action}

@router.put("/event-action-filters/{rule_id}", operation_id="settings_event_action_rule_update", summary="Update event action filter rule", description="Updates an event action filter rule (allow/actor/changes/side-effect/priority/enabled; hot within 30s).")
@audited
def update_event_action_rule(rule_id: int, body: EventActionFilterUpdateBody,
                             user: dict = Depends(require_no_session_token)):
    """修改事件 action 过滤规则（改 allow/actor/changes/副作用/优先级/启用，热生效 ≤30s）。"""
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    sets, params = [], []
    for field in ("allow", "actor", "require_changes", "block_changes", "handle_side_effect", "priority", "enabled"):
        val = getattr(body, field)
        if val is not None:
            sets.append(f"{field}=?")
            params.append(val)
    if not sets:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "无可更新字段"})
    sets.append("updated_at=?")
    params.append(now)
    params.append(rule_id)
    # P3-5h：event_action_filter 在 runtime 域（写走 lib 时仍要 rowcount 判 404）
    from src.kernel.domain_read import mgmt_lib as _rt_lib_ur
    from src.kernel import cross_write as _xw_ur
    _ur_fields = {f: getattr(body, f) for f in
                  ("allow", "actor", "require_changes", "block_changes",
                   "handle_side_effect", "priority", "enabled")
                  if getattr(body, f) is not None}
    _ur_n: dict = {}
    _ur_done = False
    _rt_ur = _rt_lib_ur(foreign_only=True)
    if _rt_ur is not None:
        _rt_ur_ok = _rt_ur

        def _apply_ur() -> None:
            _ur_n["n"] = _rt_ur_ok.update_event_action_filter(int(rule_id), _ur_fields, now)

        _ur_done = _xw_ur.submit_if_lib(
            _rt_ur_ok, "mgmt", "event_action_filter_update",
            f"eaf-upd:{rule_id}", {"rule_id": int(rule_id), "fields": _ur_fields,
                                   "updated_at": now}, _apply_ur, log)
    if _ur_done:
        if int(_ur_n.get("n") or 0) == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "规则不存在"})
    else:
        with db_lock:
            c = db.cursor()
            try:
                c.execute(f"UPDATE event_action_filter SET {', '.join(sets)} WHERE id=?", params)
                if c.rowcount == 0:
                    raise HTTPException(status_code=404, detail={"code": 404, "message": "规则不存在"})
                db.commit()
            except HTTPException:
                raise
            except Exception as e:
                db.rollback()
                raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})

    try:
        from src.api import event_rule
        event_rule.load_event_action_rule(force=True)
    except Exception:
        pass
    return {"message": "规则已更新"}

@router.delete("/event-action-filters/{rule_id}", operation_id="settings_event_action_rule_delete", summary="Delete event action filter rule", description="Deletes an event action filter rule (no rules = allow all).")
@audited
def delete_event_action_rule(rule_id: int, user: dict = Depends(require_no_session_token)):
    """删除事件 action 过滤规则（删除后无规则=放行）。"""
    from src.kernel.session_manager import db, db_lock
    # P3-5h：event_action_filter 在 runtime 域（写走 lib 时仍要 rowcount 判 404）
    from src.kernel.domain_read import mgmt_lib as _rt_lib_dr
    from src.kernel import cross_write as _xw_dr
    _dr_n: dict = {}
    _dr_done = False
    _rt_dr = _rt_lib_dr(foreign_only=True)
    if _rt_dr is not None:
        _rt_dr_ok = _rt_dr

        def _apply_dr() -> None:
            _dr_n["n"] = _rt_dr_ok.delete_event_action_filter(int(rule_id))

        _dr_done = _xw_dr.submit_if_lib(
            _rt_dr_ok, "mgmt", "event_action_filter_delete", f"eaf-del:{rule_id}",
            {"rule_id": int(rule_id)}, _apply_dr, log)
    if _dr_done:
        if int(_dr_n.get("n") or 0) == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "规则不存在"})
    else:
        with db_lock:
            c = db.cursor()
            try:
                c.execute("DELETE FROM event_action_filter WHERE id=?", (rule_id,))
                if c.rowcount == 0:
                    raise HTTPException(status_code=404, detail={"code": 404, "message": "规则不存在"})
                db.commit()
            except HTTPException:
                raise
            except Exception as e:
                db.rollback()
                raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    try:
        from src.api import event_rule
        event_rule.load_event_action_rule(force=True)
    except Exception:
        pass
    return {"message": "规则已删除"}

# ===== 内测申请代理（转发到 Admin Console）=====
class BetaApplySendCodeBody(BaseModel):
    email: str


class BetaApplyCheckAccountBody(BaseModel):
    accountType: str = ""
    accountName: str = ""


class BetaApplyBody(BaseModel):
    accountType: str
    accountName: str
    email: str = ""
    identityType: str = ""
    phone: str = ""
    reason: str = ""
    surveyData: dict = {}
    # Issue #4481：系统邮件已配置时必须携带该邮箱的验证码（前端发码后回填）。
    code: str = ""
    # Issue #6300 A 档：归属核验凭据（可选）——「验证我的账号」OAuth 回调签发，
    # 验签+核对渠道/账号名一致后转发上游并带 verified 标记；未携带=未核验路径。
    verifyToken: str = ""


#: 限流类错误码：客户端该退避重试 → 429。其余错误码是「服务端/上游故障」→ 5xx。
_RATE_LIMIT_ERROR_CODES = frozenset({"RATE_LIMITED", "IP_LIMITED"})
#: 服务端故障错误码 → HTTP 状态。分开映射是为了让运维从状态码就能定位故障面：
#: 502=上游邮件服务（SMTP/Resend）发不出去，503=验证码落库失败（本地库不可用）。
_SERVER_FAULT_ERROR_CODES = {
    "CODE_SEND_FAILED": 502,
    "CODE_STORE_FAILED": 503,
}


def _verification_failure(verdict: dict) -> HTTPException:
    """验证码发码失败 → HTTPException（限流 429 / 服务端故障 5xx 分流）。

    复审（PR #2378 Required）：此前一律映射 429——邮件服务故障被伪装成「被限流」，
    客户端会按限流策略无意义退避重试，运维也无法从状态码区分「客户端太快」与
    「邮件服务挂了」。错误码与状态码现在同口径：`RATE_LIMITED` / `IP_LIMITED` → 429，
    `CODE_SEND_FAILED` → 502，`CODE_STORE_FAILED` → 503，未知码按上游故障 502 处理
    （不能用 429 兜底，否则又会把故障标成限流）。
    """
    verdict = verdict or {}
    error_code = verdict.get("error_code") or "CODE_SEND_FAILED"
    if error_code in _RATE_LIMIT_ERROR_CODES:
        status = 429
    else:
        status = _SERVER_FAULT_ERROR_CODES.get(error_code, 502)
    default_message = "请求过于频繁，请稍后再试" if status == 429 else "验证码服务暂不可用，请稍后重试"
    detail = {"code": status, "error_code": error_code,
              "message": verdict.get("message") or default_message}
    if status == 429:
        retry_after = verdict.get("retry_after")
        if retry_after:
            detail["retry_after"] = int(retry_after)
    return HTTPException(status_code=status, detail=detail)


# ── 申请提交的滥用防护（PR #2378 Required）────────────────────────────────
# 申请入口是匿名公开端点，且提交会触发一次向 Admin Console 的转发 + 一封邮件。
# 邮件未配置时验证码不是必经环节，提交本身没有自然的频率上限——没有这层，一个
# 客户端可以无限刷申请、把邮件/审批链路当放大器。
# 口径：进程内固定窗口计数（四进程拓扑下实际上限 = 进程数 × 限额），按 IP 与
# 「平台 + 账号名」两个维度各自设限；验证码落库计数仍由 `verification` 承担。
# 数值口径（架构守护 B2 policy bound）：窗口与容量为策略上界/既有值，非实测最终值。
#   _SUBMIT_WINDOW_SECONDS=600 沿用 `verification.WINDOW_SECONDS` 的项目既有值。
#   _SUBMIT_HITS_MAX_KEYS=4096 为进程内字典的防御性上界（内存封顶，非业务语义）。
#   _SUBMIT_MAX_PER_IP=20 <undecided: 需线上申请提交量分布与恶意刷量基线的观测数据>
#   _SUBMIT_MAX_PER_ACCOUNT=5 <undecided: 需正常申请人重复提交频次与刷量基线的观测数据>
# 两个限值为策略上界，测量数据到位后收敛为最终值（见 docs/issue-4481/spec.md
# Pending decisions；调整前后须以观测数据回归，不得凭直觉改）。
_SUBMIT_WINDOW_SECONDS = 600
_SUBMIT_MAX_PER_IP = 20
_SUBMIT_MAX_PER_ACCOUNT = 5
_SUBMIT_HITS_MAX_KEYS = 4096
_submit_hits: "dict[str, list[float]]" = {}
_submit_hits_lock = threading.Lock()


def _submit_now() -> float:
    """提交限流的时钟（单一取时点；测试用它注入固定时间）。"""
    return time.time()


def _submit_guard(ip: str, account_key: str, ip_prefix: str = "ip") -> "dict | None":
    """提交频率闸：超限返回拒绝 detail，放行返回 None。

    ``ip_prefix`` 用于隔离不同用途的 IP 桶（如匿名账号探测用 ``check-ip``），
    共享限值但互不吃配额。
    """
    now = _submit_now()
    buckets = []
    if ip:
        buckets.append((ip_prefix + ":" + ip, _SUBMIT_MAX_PER_IP))
    if account_key:
        buckets.append(("acct:" + account_key, _SUBMIT_MAX_PER_ACCOUNT))
    if not buckets:
        return None
    cutoff = now - _SUBMIT_WINDOW_SECONDS
    with _submit_hits_lock:
        if len(_submit_hits) > _SUBMIT_HITS_MAX_KEYS:
            # 进程内计数必须防无界增长：整窗没动静的键直接丢（计数为零价值）
            for key in [k for k, v in _submit_hits.items() if not v or v[-1] < cutoff]:
                _submit_hits.pop(key, None)
        for key, limit in buckets:
            hits = [ts for ts in _submit_hits.get(key, []) if ts >= cutoff]
            if len(hits) >= limit:
                _submit_hits[key] = hits
                return {"code": 429, "error_code": "SUBMIT_RATE_LIMITED",
                        "message": "提交过于频繁，请稍后再试",
                        "retry_after": max(1, int(_SUBMIT_WINDOW_SECONDS - (now - hits[0])))}
            hits.append(now)
            _submit_hits[key] = hits
    return None


@router.post("/beta-apply/send-code")
@audited
def beta_apply_send_code(body: BetaApplySendCodeBody, request: Request = None):
    """内测申请邮箱验证码（Issue #4481）。

    - 系统邮件已配置：发码并回 `email_configured=True`，前端要求填码后才能提交；
    - 未配置：不发码、不报错，回 `email_configured=False` + 提示，申请可照常提交。
    """
    from src.domains.mgmt.auth.client_ip import get_client_ip
    from src.domains.mgmt.auth.email_service import is_email_configured
    from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy
    from src.domains.mgmt.auth import verification as auth_verification
    from src.kernel import beta_apply_metrics as ba_metrics

    email = (body.email or "").lower().strip()
    if not ProviderEmailPolicy.is_valid(email):
        ba_metrics.record_send_code("email_invalid")
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "EMAIL_INVALID",
                                                     "message": "邮箱格式不正确"})
    if not is_email_configured():
        ba_metrics.record_send_code("email_not_configured")
        # 不回中文 message：前端按 email_configured 走 i18n（zh/en 各自文案），
        # 否则英文界面会看到后端写死的中文提示（D1 守卫）。
        return {"success": True, "email_configured": False}

    from src.domains.mgmt.auth.beta_apply_email import email_crypto_ready
    if not email_crypto_ready():
        # C1（Issue #4481 复审）：申请邮箱必须密文落库，密钥缺失时不出码——
        # 宁可明确报错，也不降级成明文存储或「验证了却记不下来」。
        ba_metrics.record_send_code("crypto_unavailable")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "CRYPTO_UNAVAILABLE",
            "message": "申请服务暂不可用（服务端未配置加密密钥），请联系管理员"})

    verdict = auth_verification.send_code(email, "beta_apply", get_client_ip(request))
    ba_metrics.record_send_code(ba_metrics.send_code_result_from_verdict(verdict))
    if not verdict.get("ok"):
        raise _verification_failure(verdict)
    return {"success": True, "email_configured": True}


@router.post("/beta-apply/check-account")
@audited
def beta_apply_check_account(body: BetaApplyCheckAccountBody, request: Request = None):
    """匿名只读探测平台账号是否存在（Issue #5297）。

    返回 ``{status: found|not_found|unknown, provider}``；不落任何记录。
    复用提交频率闸，但使用独立桶（``check-ip:`` IP 桶 + ``check:`` 账户桶），
    与正式提交的 ``ip:`` / ``acct:`` 桶隔离——探测不消耗正式提交配额。
    """
    from src.domains.mgmt.auth.client_ip import get_client_ip
    from src.domains.mgmt.auth.providers import check_login_exists
    from src.kernel import beta_apply_metrics as ba_metrics

    account_type = (body.accountType or "").strip().lower()
    account_name = (body.accountName or "").strip()
    limited = _submit_guard(
        get_client_ip(request),
        f"check:{account_type}:{account_name.lower()}" if account_name else "",
        ip_prefix="check-ip",
    )
    if limited:
        ba_metrics.record_check("rate_limited")
        raise HTTPException(status_code=429, detail=limited)
    if not account_type or not account_name:
        ba_metrics.record_check("invalid")
        return {"status": "unknown", "provider": account_type}
    check = check_login_exists(account_type, account_name) or {}
    status = str(check.get("status") or "unknown")
    # A13（PR #2840 审查）：探测口径必须可观测——found/not_found/unknown 三类结果
    # 决定「账号存在性闸」的误伤率，只落日志等于看不见（同 Issue #4219 的教训）。
    ba_metrics.record_check(status if status in ba_metrics.CHECK_RESULTS else "unknown")
    return {"status": status, "provider": account_type}

@router.post("/beta-apply/submit")
@audited
def beta_apply_submit(body: BetaApplyBody, request: Request = None):
    """第三方内测申请提交——转发到 Admin Console 的 /api/admin/beta-apply/submit。

    Issue #4481：系统邮件已配置时先校验申请邮箱验证码（预校验不消费）→ 转发成功后再
    正式消费；转发失败不烧码，用户可原地重试。未配置时跳过校验并在响应里
    回 `email_configured=False` / `email_verified=False` 供前端提示。

    Issue #4961：`reason`（申请理由）必填——trim 后为空直接 400 `REASON_REQUIRED`，
    防止绕过前端直连接口提交无理由申请；转发上游用的是 trim 后的值。

    仅在「邮箱已验证」且转发成功时本地留痕（`grape_t_beta_apply_email`），
    供 OAuth 建号/登录后同步到账号安全邮箱。

    安全口径（PR #2378 Critical）：本端点是**匿名公开**的，`accountType/accountName`
    由申请人自填，服务端此刻拿不到任何「这个平台账号属于谁」的证据；验证码只证明
    「申请人能收该邮箱的信」，不证明「该邮箱属于该平台账号」。因此这里写的留痕仅
    是候选记录，**所有权在同步时由 OAuth 平台回传的邮箱把关**（见
    `auth/beta_apply_email.sync_beta_apply_email`）——伪造 accountName 的记录不会
    改写任何人的账号邮箱。本端点自身只做滥用防护（频率闸）与输入卫生。
    """
    import httpx
    from src.domains.mgmt.auth.client_ip import get_client_ip
    from src.kernel.config import ADMIN_CONSOLE_URL, ADMIN_BETA_APPLY_API_KEY
    from src.domains.mgmt.auth.email_service import is_email_configured
    from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy
    from src.domains.mgmt.auth import verification as auth_verification
    from src.kernel import beta_apply_metrics as ba_metrics

    if not ADMIN_CONSOLE_URL:
        ba_metrics.record_submit("not_configured")
        raise HTTPException(status_code=503, detail={"code": 503, "message": "内测申请服务未配置"})
    if not ADMIN_BETA_APPLY_API_KEY:
        ba_metrics.record_submit("not_configured")
        raise HTTPException(status_code=503, detail={"code": 503, "message": "内测申请服务未配置"})

    reason = (body.reason or "").strip()
    if not reason:
        # Issue #4961：申请理由必填。入口先 trim 再判空（纯空格同为空）；闸门置于
        # 频率闸/验码预校验之前——非法输入不转发上游、不烧验证码、不占用户提交配额。
        ba_metrics.record_submit("reason_required")
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "REASON_REQUIRED",
            "message": "请填写申请理由",
        })

    account_type = (body.accountType or "").strip().lower()
    account_name_key = (body.accountName or "").strip().lower()
    limited = _submit_guard(get_client_ip(request),
                            f"{account_type}:{account_name_key}" if account_name_key else "")
    if limited:
        ba_metrics.record_submit("rate_limited")
        raise HTTPException(status_code=429, detail=limited)

    # Issue #5297：账号存在性闸置于验码/转发之前——不存在时不转发、不烧验证码、
    # 不写留痕；unknown（超时/429/无匿名端点）fail-open 放行，与审批侧同口径。
    from src.domains.mgmt.auth.providers import check_login_exists
    account_check = check_login_exists(account_type, (body.accountName or "").strip()) \
        if account_type else {}
    if (account_check or {}).get("status") == "not_found":
        ba_metrics.record_submit("username_not_found")
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "BETA_APPLY_USERNAME_NOT_FOUND",
            "message": "该平台账号不存在，请检查后重试",
        })

    # ── Issue #6300 A 档：归属核验凭据验签 ─────────────────────────────
    # 「验证我的账号」签发的凭据在此验签：通过 → 转发上游带 verified=True；未携带
    # → 未核验路径照常放行（C 档手填不取消）；验签失败/不一致 → 400 不转发
    # 不烧验证码（凭据无效说明账号名被篡改过，这正是本单要拦的归属错位面）。
    from src.domains.mgmt.auth.beta_apply_verify import verify_credential
    verified = False
    if (body.verifyToken or "").strip():
        v_ok, v_reason = verify_credential(
            (body.verifyToken or "").strip(),
            account_type,
            (body.accountName or "").strip())
        if v_ok:
            verified = True
            ba_metrics.record_verify("accepted")
            # 架构闸 C3：验签通过也要可审计（谁在何时用哪条凭据为哪个 login 过核验）
            try:
                from src.domains.mgmt.auth import audit as auth_audit
                auth_audit.log_audit(
                    "beta_apply_verify_accepted", user_id=0,
                    detail={"result": "accepted", "provider": account_type,
                            "login": auth_audit.mask_identifier(
                                (body.accountName or "").strip())})
            except Exception:  # noqa: BLE001 - 审计失败不影响提交链路
                pass
        else:
            # reason 归一进指标枚举（expired/reused/…→invalid/mismatch*→mismatch）
            # VERIFY_RESULTS 只声明 expired/reused/invalid/mismatch；标签
            # 取值必须落在枚举内，否则以枚举为口径的看板/告警漏计攻击面。
            if v_reason == "crypto_unavailable":
                # 基础设施故障（加密密钥缺失）与配置缺失（Admin Console 未
                # 配置）是两类故障，verify/submit 两侧各自独立标签，避免误导排查。
                ba_metrics.record_verify("crypto_unavailable")
                ba_metrics.record_submit("crypto_unavailable")
                raise HTTPException(status_code=503, detail={
                    "code": 503, "error_code": "CRYPTO_UNAVAILABLE",
                    "message": "申请服务暂不可用（服务端未配置加密密钥），请联系管理员"})
            _vr = "mismatch" if str(v_reason).startswith("mismatch") else (
                v_reason if v_reason in ("expired", "reused") else "invalid")
            ba_metrics.record_verify(_vr)
            ba_metrics.record_submit("verify_invalid")
            try:
                from src.domains.mgmt.auth import audit as auth_audit
                auth_audit.log_audit(
                    "beta_apply_verify_rejected", user_id=0,
                    detail={"reason": _vr,
                            "provider": account_type,
                            "login": auth_audit.mask_identifier(
                                (body.accountName or "").strip())})
            except Exception:  # noqa: BLE001 - 审计失败不影响提交链路
                pass
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "error_code": "BETA_APPLY_VERIFY_INVALID",
                "message": "账号核验凭据无效或不匹配，请重新验证账号",
            })
    else:
        ba_metrics.record_verify("present")

    email = (body.email or "").lower().strip()
    email_configured = is_email_configured()
    if email_configured:
        from src.domains.mgmt.auth.beta_apply_email import email_crypto_ready
        if not email_crypto_ready():
            ba_metrics.record_submit("not_configured")
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "CRYPTO_UNAVAILABLE",
                "message": "申请服务暂不可用（服务端未配置加密密钥），请联系管理员"})
        # 预校验（consume=False）：Admin Console 瞬时失败时用户可重试，不被白烧验证码
        verdict = auth_verification.verify_code(email, "beta_apply",
                                                (body.code or "").strip(), consume=False)
        if not verdict.get("ok"):
            ba_metrics.record_submit("code_invalid")
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "error_code": verdict.get("error_code") or "CODE_INVALID",
                "message": verdict.get("message") or "验证码不正确",
            })

    try:
        resp = httpx.post(
            f"{ADMIN_CONSOLE_URL}/api/admin/beta-apply/submit",
            headers={"X-API-Key": ADMIN_BETA_APPLY_API_KEY, "Content-Type": "application/json"},
            json={
                "accountType": body.accountType,
                "accountName": body.accountName,
                "email": body.email,
                "identityType": body.identityType,
                "phone": body.phone,
                "reason": reason,
                "surveyData": body.surveyData,
                # Issue #6300 D 档：审核侧区分已核验/未核验——上游 Admin Console
                # 透传进申请记录；已核验按核验值回写白名单，未核验维持人工复核。
                "verified": verified,
                "verifiedProvider": account_type if verified else "",
            },
            timeout=10.0
        )
    except httpx.TimeoutException:
        ba_metrics.record_submit("forward_failed")
        raise HTTPException(status_code=504, detail={"code": 504, "message": "内测申请服务超时"})
    except Exception as e:  # noqa: BLE001 - 转发失败统一记账后转 502
        ba_metrics.record_submit("forward_failed")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"内测申请服务不可达: {e}"})

    try:
        data = resp.json()
    except Exception:
        data = {}
    payload = data if isinstance(data, dict) else {"raw": data}
    # 上游契约：成功回 `success`，业务拒绝回 `error`（前端按这两键分流）。两者都要看——
    # 只判 HTTP 2xx 会把「申请被拒」的记录也标成已验证，进而把没通过的邮箱同步进账号。
    forwarded_ok = 200 <= int(getattr(resp, "status_code", 200) or 200) < 300 \
        and payload.get("success", True) is not False \
        and not payload.get("error")

    email_verified = False
    if forwarded_ok and email_configured:
        # 转发成功 → 正式消费验证码（二次调用 consume=True，命中同一未使用行）。
        # 以**消费结果**为留痕依据：预校验到消费之间若被并发请求抢先用掉该码，
        # 本次申请就不该被标记「已验证」（否则留痕会带着未经本请求验证的邮箱）。
        consumed = auth_verification.verify_code(
            email, "beta_apply", (body.code or "").strip(), consume=True)
        email_verified = bool(consumed.get("ok"))
        if not email_verified:
            log.warning(f"beta_apply submit: code consume lost after forward "
                        f"(email={email}, error={consumed.get('error_code')})")
    if forwarded_ok and ProviderEmailPolicy.is_valid(email):
        from src.domains.mgmt.auth.beta_apply_email import record_application

        record_application(body.accountType, body.accountName, email,
                           email_verified=email_verified,
                           ip=get_client_ip(request))
    # Issue #6300：转发成功即作废核验凭据（单次性锚点）。作废与邮箱策略
    # 无因果（旧实现挂在 is_valid 分支里时，邮箱不合规的提交验签通过
    # 后凭据在 TTL 内可重复提交）——与「转发成功」同层执行。
    if forwarded_ok and verified:
        from src.domains.mgmt.auth.beta_apply_verify import consume_credential
        consume_credential((body.verifyToken or "").strip())

    payload.setdefault("success", forwarded_ok)
    payload["email_configured"] = bool(email_configured)
    payload["email_verified"] = email_verified
    payload["verified"] = bool(verified)   # Issue #6300：归属核验结果透出
    ba_metrics.record_submit("ok" if forwarded_ok else "forward_failed")
    if not email_configured:
        payload.setdefault("email_verify_message", "当前未开启邮箱验证")
    return payload

def _cascade_pat_clear(user: dict, provider: str) -> dict:
    """D105k：清除 PAT 的正确级联（四象限矩阵，2026-11-09 用户裁定）。

    - 有 OAuth 绑定（has_oauth_token）：只清 PAT 凭据（供给 ② OAuth 自动接管，
      ei OAuth token 保留=回落能力）
    - 无 OAuth：PAT 即该平台唯一供给 → 平台级解绑级联：删 ei 归属行（PAT 行
      非登录凭据）+ revoke 凭据 + D42 user_repos 缓存清理（供给没了列表不残留）

    返回 {oauth_kept: bool}。
    """
    from src.domains.mgmt.auth.grape_account_db import (
        get_user_identities, delete_external_identity)
    from src.domains.platform.public import on_pat_deleted
    # 破坏性写前必须 strict 读：「读失败」≠「没有绑定」——非 strict 读把异常吞成
    # 空列表，会让下面的 has_oauth 判假 → 误删真正的 OAuth 身份行并清其 token
    # （无密码账号就此变成 0 种登录方式）。读不出来就整体放弃，不做任何变更。
    try:
        idents = get_user_identities(user["id"], strict=True)
    except Exception as _read_err:
        log.warning(f"_cascade_pat_clear: identity read failed, abort without writes "
                    f"(user={user['id']}, provider={provider}): {_read_err}")
        raise HTTPException(status_code=500, detail={
            "code": 500,
            "message": "读取平台绑定失败，未做任何变更，请稍后重试",
        })
    ident = next((i for i in idents if i["provider"] == provider), None)
    has_oauth = bool(ident and ident.get("has_oauth_token"))
    # 清 PAT 不是登录方式变更：有 OAuth 时身份行原样保留，无 OAuth 时删的是
    # PAT 归属行（access_token 恒空）——两种形态都不减少可用登录方式，
    # 因此这里不能套「至少保留一种登录方式」前置闸（会把本行本身数成最后
    # 一种方式，无密码账号清 PAT 恒 400）。真正的登录保底在身份解绑路径
    # （grape_auth.unbind_provider → UnbindGuard/KeepOnePredicate 原子裁决）。
    # 清 PAT 只撤 PAT 凭据：revoke_provider_credentials 会连 kind='oauth' 一起删，
    # 把该平台的 OAuth 刷新 fallback 一并清掉（与「清 PAT 就只清 PAT」不符；
    # oauth 凭据行的撤销归身份解绑路径）。PAT 行可能是迁移前的 `<p>_pat`
    # 复合键，delete_credential 内部已做新旧键双删。
    from src.domains.mgmt.user.db import delete_credential as _delete_credential
    _delete_credential(user["id"], provider, kind="pat")
    if ident is not None and not has_oauth:
        # 删的是 PAT 归属行而非登录凭据：keep-one 判据会把这一行数成最后
        # 一种登录方式而恒拒绝（原子 UPDATE rowcount=0 → 静默不删），
        # 变成「接口 200 但归属行残留」，故显式关闭。
        delete_external_identity(user["id"], provider, require_keep_one=False)
        # D42：user_repos 缓存清理（仅平台级解绑；OAuth 共存时供给②接管，列表保留）
        try:
            from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
            with _sm_dl:
                _c = _sm_db.cursor()
                _pfx = f"{provider}:"
                _c.execute(
                    "DELETE FROM user_repos WHERE user_id=? AND substr(repo_key, 1, ?) = ?",
                    (user["id"], len(_pfx), _pfx))
                _sm_db.commit()
        except Exception as _e:
            log.warning(f"_cascade_pat_clear: user_repos cleanup failed (user={user['id']}, "
                        f"provider={provider}): {_e}")
    # D109：清 PAT 是"凭据来源消失"事件，必须让关系表同步（hook 内部现查其它来源：
    # 有 OAuth 保有 → 关系行保留；无 OAuth → revoke）。此路径不经过 delete_credential，
    # 漏掉这一步就会出现「PAT 清空、无 OAuth，但用户仍在项目页而进不了引导页」。
    try:
        on_pat_deleted(str(user["id"]), str(provider))
    except Exception as _e:
        log.warning(f"_cascade_pat_clear: platform-link hook skipped: {_e}")
    return {"oauth_kept": has_oauth}

def _pr_web_path_of(provider: str) -> str:
    """PR/MR 网页路径段：统一走平台卡方言/能力位派生（不按 provider 写死）。"""
    from src.domains.mgmt.repo_web_urls import pr_path_segment
    return pr_path_segment(provider)


@router.get("/vcs/platforms", operation_id="settings_vcs_platforms",
            summary="List visible vcs platforms (builtin + configured)")
def list_vcs_platforms_public():
    # D109 读路径：平台目录以对象模型为权威（grape_t_repo_platforms + caps），
    # 平台卡只是导入源（migrated 前/表未就绪时兜底）——见 kernel.platform_object.registry。
    from src.domains.platform.public import platform_descriptors
    # 平台可见性唯一口径（2026-11-15 方案甲）：平台行 `enabled`。
    # 判据单一实现见 src/domains/platform/visibility.py（/repos/member 403 也用同一份）。
    # meta.vcs_platforms_hidden 已退役（迁移 202611170021 把名单写成 enabled=0 并删键）。
    from src.domains.platform.public import is_platform_visible
    out = []
    for row in platform_descriptors():
        provider = str(row.get("provider") or "")
        if not provider or not is_platform_visible(provider):
            continue
        out.append({
            "provider": provider,
            "name": row.get("name") or provider,
            "host": row.get("host") or "",
            "scheme": row.get("scheme") or "https",
            "dialect": row.get("dialect") or "",
            "pat_create_url": row.get("pat_create_url") or "",
            "brand_color": row.get("brand_color") or "",  # 空=前端兜底
            # 前端 PR/MR 链接路径段（provider 模块能力位，避免前端按平台名/方言猜）
            "pr_web_path": _pr_web_path_of(provider),
        })
    return {"platforms": out}

# 展示字段陈旧无害。该端点四台合计实测约每 14 秒一次请求，取 20 倍余量；条目按引擎计、
# 不按可见集合，所以分页/筛选各自命中同一份结果，跨用户共享。
_RECENT_MODELS_TTL = 300.0
# 在册引擎实测 125 个（单 owner 最多 118 个）；触顶整体清空后下一次请求全量聚合一次。
_RECENT_MODELS_CACHE_MAX = 512
_recent_models_cache: dict[int, tuple[float, list[dict]]] = {}
_recent_models_cache_lock = threading.Lock()


def _recent_models_by_runtime(runtime_ids: list[int | None]) -> dict[int, list[dict]]:
    """按 runtime_ids 批量聚合 obs_llm_usage 的最近实际使用模型（top N）。

    单条 GROUP BY（engine_id × model 维度一次查询，避免 N+1），
    top N 在应用层排序（count desc → last_used desc）。
    返回 {runtime_id: [{model, count, last_used_at}, ...]}；无用量/异常返回空 dict。
    安全约束（Issue #865 Spec）：仅聚合模型名字段，不取 base_url/api_key。
    """
    ids = sorted({int(rid) for rid in (runtime_ids or []) if rid})
    if not ids:
        return {}
    # 引擎列表首屏每次都要这份聚合，而它是一条 GROUP BY 全表聚合的查询（生产实测
    # 单条 484ms，占该端点进程内耗时的近七成）。「最近使用模型」是展示字段，
    # _RECENT_MODELS_TTL 内的陈旧无害。缓存键取单个引擎 id：列表请求各自带一页的
    # 引擎集合，用集合当键会让每页、每种筛选各 miss 一次。
    _now = time.time()
    out: dict[int, list[dict]] = {}
    _missing: list[int] = []
    with _recent_models_cache_lock:
        for _rid in ids:
            _hit = _recent_models_cache.get(_rid)
            if _hit is not None and _now - _hit[0] <= _RECENT_MODELS_TTL:
                out[_rid] = copy.deepcopy(_hit[1])
            else:
                _missing.append(_rid)
    if not _missing:
        return out
    from src.kernel.session_manager import db, db_lock
    merged: dict[int, dict[str, dict]] = {}
    try:
        # obs_llm_usage 归 insight：聚合走该域原语（任意拓扑；只取模型名字段）
        from src.domains.insight import public as _insight_public  # noqa: PLC0415
        # 走 provider（GSB，mgmt → insight）；失败回落 insight 域原语
        try:
            from src.kernel.gsb.provider import get_service as _gs
            _rows = _gs("insight").aggregate_llm_usage(_missing)
        except Exception as _ge:  # noqa: BLE001
            from src.kernel.config import log as _lg
            _lg.debug(f"settings: provider aggregate_llm_usage failed, fallback: {_ge}")
            _rows = _insight_public.aggregate_llm_usage(_missing)
        for eng_id, m_key, m_raw, cnt, last_used in _rows:
                # 归一名（空/unknown 回落 raw，仍无效归一哨兵）与总览同一口径
                # （insight.effective_model，Issue #6456）。
                model = _insight_public.effective_model(m_key, m_raw)[:120]
                if model == _insight_public.model_unknown():
                    # 哨兵行不进「最近使用模型」：面板拿不到真名交前端
                    # recent_models_empty 占位（zh/en i18n），后端不放展示文案。
                    continue
                # 归一名相同的分组行（SQL 按 model_key/model_raw 分组，('unknown','unknown')
                # 与 ('','') 归一后同为哨兵）按归一名作 dict 键合并计数，避免 Top N 出现
                # 重复模型名；合并键与存储值同为截断后的名字，同名超长名不会因截断拆出多行。
                by_model = merged.setdefault(int(eng_id or 0), {})
                row = by_model.get(model)
                if row is None:
                    by_model[model] = {"model": model, "count": int(cnt or 0),
                                       "last_used_at": last_used or ""}
                else:
                    row["count"] += int(cnt or 0)
                    if (last_used or "") > row["last_used_at"]:
                        row["last_used_at"] = last_used or ""
    except Exception as e:
        log.warning(f"recent_models aggregation failed: {e}")
        return out
    _fresh: dict[int, list[dict]] = {}
    for eng_id, by_model in merged.items():
        rows = sorted(by_model.values(), key=lambda r: (-r["count"], r["last_used_at"]))
        _fresh[eng_id] = rows[:_RECENT_MODELS_TOP_N]
    # 没有用量历史的引擎也落空结果，否则每页都会为同一批引擎重复聚合。
    for _rid in _missing:
        _fresh.setdefault(_rid, [])
    with _recent_models_cache_lock:
        if len(_recent_models_cache) + len(_fresh) > _RECENT_MODELS_CACHE_MAX:
            _recent_models_cache.clear()
        for _rid, _val in _fresh.items():
            _recent_models_cache[_rid] = (_now, copy.deepcopy(_val))
    out.update(_fresh)
    return out

def _attach_engine_models(runtimes: list[dict]) -> None:
    """为列表/详情的引擎行附加模型字段（Issue #865）。

    - recent_models：obs_llm_usage 聚合（批量单查，无 N+1）
    - 配置模型：DB model_name（worker 上报）；本机直连（credential_id=0）且未上报时
      服务端读本机配置兜底（model_source=local_config，复用 worker 同一解析器）
    仅附加模型名字段，绝不输出 base_url/api_key/环境变量值。
    """
    # Issue #3414：自部署机若连 public 门面本身都陈旧/缺符号，
    # ``from src.domains.runtime.public import detect_engine_model`` 会抛 ImportError →
    # /agent-runtimes 500 → 引擎绑定/派单链路整体断裂（新任务 runtime_id=0 永久 queued）。
    # 说明：public wrapper 调用期的 engine_model 导入已由下方内层 try/except 兜住；
    # 本外层降级只覆盖「public 门面自身导入失败」这一场景。模型附加是增强字段，
    # 按 engine_model 自身降级原则（任何解析失败返回空串）此处必须 fail-open：
    # 导入失败仅告警，跳过 local_config 兜底，recent_models（DB 聚合）照常附加。
    try:
        from src.domains.runtime.public import detect_engine_model
    except Exception as e:
        log.warning(f"agent-runtimes: engine_model import degraded (Issue #3414): {e}")
        detect_engine_model = None
    recent = _recent_models_by_runtime([rt.get("id") for rt in runtimes])
    for rt in runtimes:
        rt["recent_models"] = recent.get(rt.get("id"), [])
        if detect_engine_model is None:
            continue
        if not (rt.get("model_name") or "") and (rt.get("credential_id") or 0) == 0:
            try:
                _m = detect_engine_model(rt.get("name") or "")
            except Exception:
                _m = ""
            if _m:
                rt["model_name"] = _m
                rt["model_source"] = "local_config"

# D43/S63：存量 PAT 专用字段平台集合（S52：这些平台走专用字段路径，数据非分支）
_LEGACY_PAT_FIELD_PROVIDERS = {"gitcode", "github"}

_RECENT_MODELS_TOP_N = 3
# =============================================================================
# ===== [沙箱迁移] 沙箱模板 / Provider 管理 API（自旧分支 settings.py 移植）=====
# =============================================================================


# ===== 沙箱模板管理（admin only） =====

class SandboxTemplateBody(BaseModel):
    """沙箱模板创建/编辑 body。v3：加 provider_id，engines 废弃写空。

    engines 前端现为三态对象 {et: 'preinstalled'|'install'}（绑定走 bind-engine API），
    此字段接收但忽略（str|dict|list 皆可，防 422）。
    """
    name: str
    provider: str = ""
    template_id: str
    provider_id: str = ""
    alias: str = ""
    description: str = ""
    engines: str | dict | list = "[]"
    preinstalled: str = "{}"
    disk_size_mb: int = 0
    enabled: int = 1


def _require_admin(user: dict):
    """[沙箱迁移] 校验 admin 权限（适配 main：admin_accounts 而非 user_accounts.is_admin）。"""
    from src.domains.mgmt.routes.sandbox_admin import _require_admin as _sa_admin
    _sa_admin(user)



def _org_key(v) -> str:
    """org_id 归一为可比较字符串（Issue #3167）。

    历史库 runtime_credentials / agent_runtimes 的 org_id 存在 integer 行（旧
    insert 未做 TEXT 归一），直接参与可见性比较时两处翻车：
      ① int 值调 .strip() 抛 AttributeError → 引擎/设备端点必现 500；
      ② '2' == 2 恒 False（不报错）→ 本应可见的引擎/设备被静默过滤。
    故统一在此归一：
      - 未归属哨兵族（None/''/0/0.0/False/'0'/'None'，含空白形态）一律折叠为 ''；
      - 真实归属值归一为去空白字符串（5 / '5' / ' 5 ' → '5'）。
    接受行 dict（取 org_id 字段）或裸 org_id 值，供端点判定与 _org_unassigned 共用。
    """
    from src.kernel.org_scope import normalize_org_id

    return normalize_org_id(v)


def _org_unassigned(v) -> bool:
    """org_id 未归属判定：''（D105 第三批哨兵）与历史脏值 '0'/'None'（旧 int 列
    时代 insert 归一遗留）同权——可见性过滤必须把未归属凭据对个人组织放行，
    否则 s3/s4 这类 global 凭据在个人组织视图下会整批消失（实测根因）。
    Issue #3167：类型归一集中在 _org_key，历史 integer 行不再抛 .strip()。"""
    return _org_key(v) == ""


def _sb_cred_brief_map() -> dict:
    """沙箱 Provider 端点族的凭据速查 map（G-02 收敛后的唯一 rc 读取口）。

    runtime_credentials 归 runtime——mgmt 侧不得直连；经 runtime public 具名
    查询取全量 brief（管理面小表，单请求一次）。返回 {cred_id: (name, scope,
    owner_name, owner_id, repo_key)}；public 不可用（如单库测试拓扑异常）时降级
    空 map，调用方按凭据缺失口径处理（与旧行为的 LEFT JOIN NULL 行对齐）。
    """
    try:
        rows = _rt.read_all_any("sandbox_provider_cred_brief_map", ())
        return {int(r[0]): ((r[1] or ""), (r[2] or ""), (r[3] or ""), (r[4] or ""), (r[5] or "")) for r in rows}
    except Exception as e:
        log.warning(f"sandbox cred brief map unavailable: {e}")
        return {}


def _sb_provider_ids_by_name(name: str) -> list[str]:
    """provider 名 → grape_t_sandbox_provider_config.id 列表（id 为 UUIDv4 TEXT）。

    provider 名的两种历史语义都兼容（与 GET /sandbox-providers 的 name 同源）：
      · 凭据 brief 名（runtime_credentials.name，经 _sb_cred_brief_map）
      · platform 字符串（老 key_file 时代的 provider 标识）
    无匹配返回空列表——调用方按 WHERE 1=0 处理（GT-STT-03 空集互等语义）。
    该表按 platform 标识、无 provider 列（grape#6666）；id 一律以字符串原样
    传出，provider_id 列同为 TEXT，禁止对 UUID 主键做 int() 强转。
    """
    from src.kernel.bulk_read import reader
    _sb_brief = _sb_cred_brief_map()
    out: list[str] = []
    with reader() as c:
        _rows = _provider_repo.provider_id_platform_rows(c)
    # P1-4：名称匹配同样用唯一解析器（mapping-only Provider 的旧列为 0）。
    _cred_map = _sb_provider_credential_ids([str(r[0]) for r in _rows])
    for r in _rows:
        _cid = _sb_cred_id_int(_cred_map.get(str(r[0]), 0))
        b = _sb_brief.get(_cid) if _cid else None
        nm = (b[0] if b else "") or ""
        if nm == name or (r[1] or "") == name:
            out.append(str(r[0]))
    return out


def _sb_cred_report_owner(cred_id: int, user) -> bool:
    """[沙箱凭据] 判定当前用户是否为「沙箱凭据上报 Provider」的管理者（i7 移植）：

    该凭据的 owner_name 与当前用户一致（或 admin）。
    凭据上报的 Provider 即使 scope=system（凭据选全局）也应可操作模板
    （绑定引擎/编辑/启停/删除）——权限单一条件：凭据 owner（系统类别已删除）。
    """
    if (user.get("is_admin") or 0):
        return True
    try:
        row = _rt.read_one_any("runtime_credential_owner_name_by_id", (cred_id,))
        return bool(row and (row[0] or "") == (user.get("username") or ""))
    except Exception:
        return False


@router.get("/sandbox-templates", operation_id="settings_sandbox_templates_list", summary="List sandbox templates")
def list_sandbox_templates(request: Request, provider: str = "", provider_id: str = "",
                           q: str = "", page: int = 1, page_size: int = 20,
                           runtime: int = 0, published_only: int = 0):
    """列出沙箱模板。支持 provider 筛选、搜索、分页。
    
    认证：rta_ runtime 凭据（cloud_worker）或 session token / API key（前端用户）
    授权：rta_ 凭据任意 scope（global/user/repo——按自己 Provider 过滤模板）；
    前端用户正常认证即可
    
    cloud_worker 拉取时 JOIN grape_t_sandbox_provider_config.enabled——跳过凭据已禁用的 provider 的模板。
    这样 cloud_worker 不会注册无法创建沙箱的模板（provider 凭据被禁用 = 无 api_key 可用）。
    前端用户查询时返回全部模板（管理界面需展示所有模板，包括禁用凭据的 provider 的模板）。
    
    搜索（q）：按 name / description 模糊匹配。
    分页：page/page_size，page_size=0 时不分页（兼容 cloud_worker 旧逻辑）。
    """
    from src.api.deps import get_current_user_or_api_key, _extract_api_token
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_PREFIX, API_KEY_PREFIX
    from src.kernel.session_manager import db, db_lock
    import hashlib
    
    token = _extract_api_token(request) if request else ""
    if not token:
        raise HTTPException(status_code=401, detail={"code": 401, "message": "Not logged in"})
    _user: dict = {}
    _is_admin = False
    
    # rta_ runtime 凭据——任意 scope 可读（user/repo 只见自己 Provider 的模板）
    _is_cloud_worker = False
    if token.startswith("rta_"):
        _sha = hashlib.sha256(token.encode()).hexdigest()
        row = _rt.read_one_any("runtime_credential_scope_by_token", (_sha,))
        if not row:
            raise HTTPException(status_code=401, detail={"code": 401, "message": "Invalid runtime credential"})
        # [scope 打通 2026-10-30 用户裁定] user/repo 沙箱凭据同权拉模板——不再 403 硬拦。
        # 原 global-only 是历史设计(当时只有全局池 cloud_worker); 现在 user/repo 凭据
        # 有自己的 Provider(生成凭据时登记), 走下方 _rt_cred_id 过滤天然只见自己的模板。
        # BOLA: 引擎/任务链路(claim/heartbeat/BOLA 校验)本就 scope 感知, 无需此处拦截。
        _is_cloud_worker = True
        _rt_cred_id = row[0]  # [沙箱凭据] cloud_worker 的凭据 id——模板按 Provider 来源过滤
    else:
        # session token / API key / JWT —— 原有流程（user 用于 admin/owner 判定）
        _user = get_current_user_or_api_key(request) or {}
        _is_admin = _is_platform_admin(_user)
        _rt_cred_id = 0  # 非凭据链路，不过滤
    # 搜索条件（cloud_worker 和前端用户共用）
    q = (q or "").strip()
    search_conditions = []
    search_params = []
    if q:
        search_conditions.append("(name LIKE ? OR description LIKE ?)")
        search_kw = f"%{q}%"
        search_params.extend([search_kw, search_kw])
    # v3：provider_id 筛选（优先于 provider 字符串）
    if provider_id:
        search_conditions.append("provider_id=?")
        search_params.append(provider_id)
    # Admin-created global providers (runtime_credential_id=0) are read-only
    # in the user console. Detect before building search_where so direct API
    # calls cannot bypass the published-only filter.
    if provider_id and not _is_cloud_worker and not _is_admin:
        if not _provider_visible_to_user(provider_id, _user):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "PROVIDER_NOT_VISIBLE",
                "message": "provider is not visible to this user"})
    if not _is_cloud_worker and not _is_admin:
        # P1-5：普通用户默认只看 published，且只看全局/自己 owner 的 Provider。
        published_only = 1
        _visible_pids = _visible_provider_ids_for_user(_user)
        if not _visible_pids:
            search_conditions.append("1=0")
        else:
            search_conditions.append(
                "provider_id IN (" + ",".join(["?"] * len(_visible_pids)) + ")")
            search_params.extend(_visible_pids)
    if published_only:
        search_conditions.append("review_status='published'")
    search_where = (" AND " + " AND ".join(search_conditions)) if search_conditions else ""
    
    use_paging = page_size and page_size > 0
    total = 0
    # P1-5：用户面只暴露模板必要字段，不把内部列（别名/磁盘/预装等）整行下发。
    _USER_TPL_COLS = ("id, template_id, provider_id, name, description, review_status, "
                      "source_status, probe_status, probe_error, enabled, created_at, updated_at")
    # cloud_worker：同样显式列（不用 t.*）——内部列不下发，schema 漂移也不会放大成
    # 整行外泄；列表必须覆盖 Worker 注册消费的字段（engines/preinstalled/disk/uid）。
    _WORKER_TPL_COLS = ("t.id, t.template_id, t.provider_id, t.name, t.description, "
                        "t.engines, t.preinstalled, t.disk_size_mb, t.enabled, "
                        "t.review_status, t.source_status, t.probe_status, t.probe_error, "
                        "t.template_uid, t.created_at, t.updated_at")
    
    from src.kernel.bulk_read import reader
    with reader() as c:
        if _is_cloud_worker:
            # cloud_worker：JOIN grape_t_sandbox_provider_config——跳过凭据已禁用的 provider 的模板
            # + 跳过模板自身 enabled=0 的行（禁用模板的引擎不应注册；provider_id 关联按 v3 语义，
            #  旧 t.provider 字符串 JOIN 会跨实例误匹配同平台所有 Provider）
            # BOLA：rta_ 凭据只看自己名下的 Provider。?provider_id= 只是过滤条件，不是
            # 授权豁免——必须与 provider_ids_by_credential(凭据) 求交，否则任一凭据都能
            # 列举同平台其他凭据的模板（越权读）。
            _owned_pids: set = set()
            if _rt_cred_id:
                _owned_pids = {str(_p) for _p in
                               _provider_repo.provider_ids_by_credential(c, _rt_cred_id)}
                _owned_pids |= {str(_p) for _p in
                                _provider_repo.provider_ids_by_runtime_credential(
                                    c, _rt_cred_id)}
            if provider_id:
                # [删 provider 列] 字符串筛选改 provider_id(?provider_id 参数既有)
                if str(provider_id) not in _owned_pids:
                    # 区分「不存在」(404) 与「存在但不属于本凭据」(403)；两者都不下发模板。
                    _exists = bool(_provider_repo.provider_row(c, str(provider_id), ("id",)))
                    raise HTTPException(
                        status_code=403 if _exists else 404,
                        detail={"code": 403 if _exists else 404,
                                "error_code": ("PROVIDER_NOT_VISIBLE" if _exists
                                               else "PROVIDER_NOT_FOUND"),
                                "message": ("provider is not owned by this credential"
                                            if _exists else "provider not found")})
                base_where = "WHERE t.provider_id=? AND (pc.enabled IS NULL OR pc.enabled=1) AND t.enabled=1"
                base_params = [provider_id]
            elif _is_cloud_worker and _rt_cred_id:
                # [沙箱凭据] cloud_worker 只展开自己的 Provider（runtime_credential_id=自己）
                # + 无凭据来源的 Provider（cred_id=0，key_file 时代老链路如 cube）——
                # 否则同平台多 Provider 时每个 worker 都注册所有引擎（test-cube 误挂 cube 引擎根因）
                # [删系统类别] cred_id=0 分支删除——Provider 只能由凭据生成（无凭据 Provider 不存在）
                # 映射反查经唯一数据访问口（by_credential）；空集用 1=0 表达，
                # 避免 IN () 语法错误，语义与旧子查询空集一致（恒不命中）。
                _owned_list = sorted(_owned_pids)
                _mapped_where = ("pc.id IN (" + ",".join("?" * len(_owned_list)) + ")"
                                 if _owned_list else "1=0")
                base_where = ("WHERE (pc.enabled IS NULL OR pc.enabled=1) AND t.enabled=1 "
                              f"AND (pc.runtime_credential_id=? OR {_mapped_where})")
                base_params = [_rt_cred_id, *_owned_list]
            else:
                base_where = "WHERE (pc.enabled IS NULL OR pc.enabled=1) AND t.enabled=1"
                base_params = []
            if runtime:
                base_where += " AND t.review_status='published'"
            full_where = base_where + search_where
            full_params = base_params + search_params
            
            if use_paging:
                c.execute(f"SELECT COUNT(*) FROM grape_t_sandbox_templates t LEFT JOIN grape_t_sandbox_provider_config pc ON t.provider_id = pc.id {full_where}", tuple(full_params))
                total = c.fetchone()[0]
                offset = (page - 1) * page_size
                c.execute(
                    f"SELECT {_WORKER_TPL_COLS} FROM grape_t_sandbox_templates t "
                    f"LEFT JOIN grape_t_sandbox_provider_config pc ON t.provider_id = pc.id "
                    f"{full_where} ORDER BY t.id LIMIT ? OFFSET ?",
                    tuple(full_params + [int(page_size), int(offset)]))
            else:
                c.execute(
                    f"SELECT {_WORKER_TPL_COLS} FROM grape_t_sandbox_templates t "
                    f"LEFT JOIN grape_t_sandbox_provider_config pc ON t.provider_id = pc.id "
                    f"{full_where} ORDER BY t.id",
                    tuple(full_params))
        else:
            # 前端用户：返回全部模板（管理界面需展示所有模板）
            if provider:
                # [删 provider 列] 字符串筛选改 provider_id 解析（grape#6666）
                _pids = _sb_provider_ids_by_name(provider)
                if _pids:
                    _ph = ",".join("?" * len(_pids))
                    base_where = f"WHERE provider_id IN ({_ph})"
                    base_params = _pids
                else:
                    base_where = "WHERE 1=0"
                    base_params = []
            else:
                base_where = ""
                base_params = []
            full_where = base_where + search_where if base_where else (search_where.replace(" AND ", "WHERE ", 1) if search_where else "")
            full_params = base_params + search_params
            
            if use_paging:
                c.execute(f"SELECT COUNT(*) FROM grape_t_sandbox_templates {full_where}", tuple(full_params))
                total = c.fetchone()[0]
                offset = (page - 1) * page_size
                c.execute(
                    f"SELECT {_USER_TPL_COLS} FROM grape_t_sandbox_templates {full_where} "
                    f"ORDER BY id LIMIT ? OFFSET ?",
                    tuple(full_params + [int(page_size), int(offset)]))
            else:
                c.execute(
                    f"SELECT {_USER_TPL_COLS} FROM grape_t_sandbox_templates {full_where} ORDER BY id",
                    tuple(full_params))
        cols = [d[0] for d in c.description]
        rows = [dict(zip(cols, r)) for r in c.fetchall()]
    # v3：补 platform/provider_name/scope（从 grape_t_sandbox_provider_config JOIN 取）
    if rows:
        _provider_ids = set(r.get("provider_id", 0) for r in rows if r.get("provider_id"))
        if _provider_ids:
            # [删 name 列] provider_name=凭据名——引擎名 provider 段跟随凭据名，凭据
            # 改名 → 60s 内引擎名换新（rename-cleanup 兜底清旧行）。
            # G-02：runtime_credentials 归 runtime——rc 列改自 brief map（mgmt 不直连）
            with reader() as c:
                _spc_rows = _provider_repo.provider_rows_by_ids(c, _provider_ids)
            _brief = _sb_cred_brief_map()
            # P1-4：模板展示的凭据名/scope 也经唯一解析器（mapping-only 不再空白）。
            _pc_cred = _sb_provider_credential_ids([str(r[0]) for r in _spc_rows])
            _pc_map = {}
            for r in _spc_rows:
                _cid_p = _sb_cred_id_int(_pc_cred.get(str(r[0]), 0))
                _b_p = _brief.get(_cid_p) or ("", "")
                _pc_map[r[0]] = {
                    "provider_name": (_b_p[0] if _cid_p else "") or "",
                    "platform": r[1] or "",
                    "scope": (_b_p[1] if _cid_p else "system"),
                    "provider_uid": r[3] or "",
                }
            for r in rows:
                _pc = _pc_map.get(r.get("provider_id", 0), {})
                r["platform"] = _pc.get("platform", "")
                r["provider_name"] = _pc.get("provider_name", "")
                r["scope"] = _pc.get("scope", "system")
                r["provider_uid"] = _pc.get("provider_uid", "")
        # v3.1：engines 从 grape_t_engine_template_binding 取（模板行的 engines 列已废弃恒 '[]'）——
        # 前端 Engines 列与 cloud_worker 引擎注册都消费这里
        if rows:
            with reader() as c:
                c.execute("SELECT provider_id, engine_type, template_id FROM grape_t_engine_template_binding")
                _bind_rows = c.fetchall()
            _tpl_ids = set(r.get("id", 0) for r in rows)
            _bind_map = {}
            for _pid, _et, _tid in _bind_rows:
                if _tid in _tpl_ids:
                    _bind_map.setdefault(_tid, []).append(_et)
            for r in rows:
                _engines = _bind_map.get(r.get("id", 0), [])
                r["engines"] = json.dumps(_engines) if _engines else "[]"
    # 与 Admin API 共用同一套模板可用性判定（两个 API，一套模型）。
    from src.domains.mgmt.sandbox_template_model import apply_template_model as _apply_tpl_model
    rows = [_apply_tpl_model(r) for r in rows]
    # [i5 契约 #2] template_uid/provider_uid 出口——旧库缺列降级 ''（迁移前启动的响应不塌）
    for r in rows:
        if "template_uid" not in r:
            r["template_uid"] = ""
        if "provider_uid" not in r:
            r["provider_uid"] = ""
    
    if use_paging:
        return {"templates": rows, "total": total, "page": page, "page_size": page_size}
    return {"templates": rows}


@router.post("/sandbox-templates", operation_id="settings_sandbox_template_create", summary="Create sandbox template")
@audited
def create_sandbox_template(body: SandboxTemplateBody, user: dict = Depends(require_no_session_token)):
    """v3：创建沙箱模板。权限按 Provider scope 校验（非 admin only）。写 provider_id + provider。"""
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        # v3：校验 Provider 权限
        # [d1e242cba 对账漏改修复 2026-10-30] 同 PUT 端点: 2 列 SELECT 访问 prow[2]
        prow = _provider_repo.provider_row(c, body.provider_id, ("platform",))
        if not prow:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        # [删系统类别 2026-10-30] 权限单一条件：凭据 owner。
        # P1-4：有效凭据经唯一解析器（primary 映射优先，回退旧列）。
        _provider_cred = _sb_provider_credential_id(body.provider_id, cursor=c)
        if not (_provider_cred and _sb_cred_report_owner(_provider_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        _brief = _sb_cred_brief_map()
        _provider_name = (_brief.get(int(_provider_cred), ("",))[0] if _provider_cred else "") or body.provider or ""
        from src.kernel.sandbox_uid import new_row_uid as _nru_tpl
        tpl_id = _nru_tpl()
        from src.domains.mgmt import public as _mg_pub_del
        try:
            _mg_pub_del.clear_sandbox_template_tombstone(body.provider_id, body.template_id, cursor=c)
        except Exception as _cte:  # noqa: BLE001 - 旧库无墓碑表时保持可建
            log.debug(f"create template tombstone clear skipped: {_cte}")
        c.execute(
            # [删 provider 列] INSERT 去掉该列
            "INSERT INTO grape_t_sandbox_templates (id, name, provider_id, template_id, alias, description, "
            "engines, preinstalled, disk_size_mb, enabled, template_uid, created_at, updated_at, created_by, updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # 新建模板默认 enabled=1（用户显式创建即生效；启用/禁用走操作栏 toggle）
            (tpl_id, body.name, body.provider_id, body.template_id, body.alias, body.description,
             "[]", body.preinstalled, body.disk_size_mb, 1, _nru_tpl(),
             _now, _now, user.get("username", ""), user.get("username", "")))
        db.commit()
    # 异步校验（不阻塞创建）
    _enqueue_template_check(tpl_id)
    return {"status": "created", "id": tpl_id}


@router.put("/sandbox-templates/{tpl_id}", operation_id="settings_sandbox_template_update", summary="Update sandbox template")
@audited
def update_sandbox_template(tpl_id: str, body: SandboxTemplateBody, user: dict = Depends(require_no_session_token)):
    """v3：更新沙箱模板。权限按 Provider scope 校验。"""
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        # v3：校验 Provider 权限
        c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        tpl_row = c.fetchone()
        if not tpl_row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        # template_id 不可变：与库内不一致时拒绝（防止 PUT 改绑到其他平台模板）
        _cur_tid = tpl_row[1] or ""
        if (body.template_id or "") != _cur_tid:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"template_id 不可修改（库内: {_cur_tid}，请求: {body.template_id}）。"
                           f"如需更换请删除后重新登记"})
        # [d1e242cba 对账漏改修复 2026-10-30] SELECT 2 列却访问 prow[2] → tuple index
        # out of range(绑定引擎保存 PUT 500 根因, 模板 58/62 实证); name 列已删,
        # provider 名改关联子查询取凭据名
        prow = _provider_repo.provider_row(
            c, tpl_row[0] or body.provider_id, ("platform",))
        # [删系统类别] 权限单一条件：凭据 owner；P1-4 经唯一解析器。
        _provider_cred = _sb_provider_credential_id(
            tpl_row[0] or body.provider_id, cursor=c)
        if not (_provider_cred and _sb_cred_report_owner(_provider_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        _brief = _sb_cred_brief_map()
        _provider_name = (_brief.get(int(_provider_cred), ("",))[0] if _provider_cred else "") or body.provider or ""
        # enabled 不随编辑更新（走操作栏 toggle；编辑表单已无该项）
        c.execute(
            # [删 provider 列] provider 列已删——UPDATE 去掉
            "UPDATE grape_t_sandbox_templates SET name=?, template_id=?, alias=?, description=?, "
            "preinstalled=?, disk_size_mb=?, updated_at=?, updated_by=? WHERE id=?",
            (body.name, body.template_id, body.alias, body.description,
             body.preinstalled, body.disk_size_mb,
             _now, user.get("username", ""), tpl_id))
        db.commit()
        if c.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
    _enqueue_template_check(tpl_id)
    return {"status": "updated"}


@router.delete("/sandbox-templates/{tpl_id}", operation_id="settings_sandbox_template_delete", summary="Delete sandbox template")
@audited
def delete_sandbox_template(tpl_id: str, user: dict = Depends(require_no_session_token)):
    """v3：删除沙箱模板。权限按 Provider scope 校验。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        tpl_row = c.fetchone()
        if not tpl_row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        # P1-4：有效凭据经唯一解析器（primary 映射优先，回退旧列）。
        _provider_cred = _sb_provider_credential_id(tpl_row[0], cursor=c)
        # [删系统类别] 权限单一条件：凭据 owner
        if not (_provider_cred and _sb_cred_report_owner(_provider_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        from src.domains.mgmt import public as _mg_pub_del
        from datetime import datetime as _dt, timezone as _tz
        _now_del = _dt.now(_tz.utc).isoformat()
        try:
            _mg_pub_del.record_sandbox_template_tombstone(
                str(tpl_row[0] or ""), str(tpl_row[1] or ""),
                created_by=str(user.get("username") or ""), now=_now_del, cursor=c)
        except Exception as _tomb_e:  # noqa: BLE001 - 墓碑写失败不阻断删除
            log.warning(f"delete template tombstone write failed tpl={tpl_id}: {_tomb_e}")
        c.execute("DELETE FROM grape_t_engine_template_binding WHERE template_id=?", (tpl_id,))
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        db.commit()
    return {"status": "deleted"}


@router.get("/sandbox-providers", operation_id="settings_sandbox_providers",
            summary="List sandbox providers",
            description="Lists system + current user's sandbox providers. api_key is masked. Supports search and pagination.")
def list_sandbox_providers(q: str = "", page: int = 1, page_size: int = 20,
                           user: dict = Depends(require_no_session_token)):
    """v3 §3.1.1：列出 Provider（系统 + 当前用户）。api_key 脱敏。支持搜索和分页。"""
    from src.kernel.session_manager import db, db_lock
    q = (q or "").strip()
    search_where = ""
    use_paging = page_size and page_size > 0
    from src.kernel.bulk_read import reader
    # G-02：runtime_credentials 归 runtime——可见性/搜索/展示三用的 rc 列全部经 brief
    # map 在 Python 侧合并（mgmt 不直连）；spc 本地全量取（管理面小表），过滤+分页
    # 在内存完成，语义与旧 JOIN 逐条对齐：
    #   可见 = 凭据缺失(cred_id=0) 或 (scope='global' 或 owner_name=当前用户)；
    #   搜索 = 凭据名/endpoint/platform 之一 LIKE。
    _brief = _sb_cred_brief_map()
    _me = (user.get("username") or "")
    with reader() as c:
        _all_rows = _provider_repo.provider_list_rows(c)
    # P1-4 单一事实源：有效凭据 = primary 映射优先，回退 runtime_credential_id。
    _cred_id_map = _sb_provider_credential_ids([str(r[0]) for r in _all_rows])
    def _vis(r):
        cid = _sb_cred_id_int(_cred_id_map.get(str(r[0]), 0))
        if not cid:
            return True  # 旧 LEFT JOIN 凭据缺失行 / admin 直建：可见（历史 key_file 形态）
        b = _brief.get(int(cid))
        if b is None:
            return True  # 凭据已删（吊销保留孤儿）：旧 JOIN 行 rc.* 为 NULL → 可见
        return b[1] == 'global' or b[2] == _me
    def _match(r):
        if not q:
            return True
        cid = _sb_cred_id_int(_cred_id_map.get(str(r[0]), 0))
        b = _brief.get(int(cid)) if cid else None
        name = (b[0] if b else "") or (r[9] or "")
        return (q in name) or (q in (r[2] or "")) or (q in (r[1] or ""))
    _filt = [r for r in _all_rows if _vis(r) and _match(r)]
    total = len(_filt)
    rows = []
    if use_paging:
        offset = (page - 1) * page_size
        rows = _filt[offset:offset + int(page_size)]
    result = []
    for r in rows:
        extra = json.loads(r[4]) if r[4] else {}
        cid = _sb_cred_id_int(_cred_id_map.get(str(r[0]), 0))
        b = _brief.get(int(cid)) if cid else None
        # cid=0 is an Admin-managed system provider (no runtime credential).
        # It must stay global and keep the provider-config name; treating the
        # missing credential row as "user" made global workers look personal.
        _is_system = (cid == 0)
        # Credential row gone (revoked/orphan): scope is unknown, so treat it as
        # global for masking purposes instead of falling back to "expose everything".
        _cred_missing = bool(cid and b is None)
        _scope = ((b[1] if b else "") or ("global" if (_is_system or _cred_missing) else ""))
        _mask_global = ((_scope == "global" or _cred_missing)
                        and not _is_platform_admin(user))
        result.append({
            # Provider display name wins; fall back to the credential name for
            # legacy user-provider rows whose name column is empty.
            "id": r[0], "name": ((r[9] or "") or (b[0] if b else "")),
            "platform": r[1], "endpoint": ("" if _mask_global else r[2]),
            "api_key": "***" if r[3] else "",
            "extra_config": ({} if _mask_global else extra),
            "enabled": r[5], "scope": _scope,
            "user_id": (b[3] if b else ""),
            "repo_key": (b[4] if b else ""), "max_sandboxes": r[6] or 10,
            "updated_at": str(r[7]) if r[7] else "",
            # 凭据行已删时不再把裸 id 交给调用方（普通用户面会据此深链到不存在的
            # 凭据）；缺失事实用 credential_ref_state 表达，id 归零。P2-6：数字
            # 凭据 id 是内部标识，普通用户面一律不返回（管理员排障仍可见）。
            "runtime_credential_id": (0 if (_cred_missing or not _is_platform_admin(user))
                                      else (cid or 0)),
            "credential_ref_state": ("none" if not cid
                                    else ("missing" if _cred_missing else "ok")),
            "credential_name": (b[0] if b else ""),
        })
    return {"providers": result, "total": total, "page": page, "page_size": page_size}


@router.post("/sandbox-providers", operation_id="settings_sandbox_provider_create",
             summary="Create a sandbox provider")
@audited
def create_sandbox_provider(body: dict, user: dict = Depends(require_no_session_token)):
    """v3 §3.1.2：新增 Provider。不生成 credential（v3 生命周期独立）。"""
    name = (body.get("name") or "").strip()
    platform = _validate_platform((body.get("platform") or "").strip())
    endpoint = (body.get("endpoint") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "name 不能为空"})
    if not endpoint:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "endpoint 不能为空"})

    api_key_plain = body.get("api_key") or ""
    extra = body.get("extra_config") or {}
    extra = _validate_extra_config(platform, extra)
    extra_json = json.dumps(extra, ensure_ascii=False)
    enabled = 1 if body.get("enabled", True) else 0
    repo_key = (body.get("repo_key") or "").strip()
    max_sandboxes = int(body.get("max_sandboxes", 10))
    if max_sandboxes < 1 or max_sandboxes > 20:
        max_sandboxes = 10
    # 级别三选（scope_level）：user=用户级 / repo=仓库级 / global=全局
    # 全局走 scope='system'（仅 admin 可建）；仓库级 scope='user'+repo_key；用户级 scope='user'
    _scope_level = (body.get("scope_level") or "user").strip().lower()
    if _scope_level not in ("user", "repo", "global"):
        _scope_level = "user"
    if _scope_level == "repo" and not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库级 Provider 需要 repo_key"})
    if _scope_level == "global":
        try:
            _require_admin(user)
        except HTTPException:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅管理员可创建全局 Provider"})

    from src.kernel.crypto import encrypt
    from src.kernel.session_manager import db, db_lock
    api_key_enc = encrypt(api_key_plain) if api_key_plain else ""
    _uid = user.get("id", 0)
    _scope = "system" if _scope_level == "global" else "user"

    with db_lock:
        c = db.cursor()
        # [删 name 列] 唯一性由一凭据一 Provider 的 UPSERT 语义保证（创建入口=生成凭据）；手工端点的同名校验随列删除
        # 校验数量上限
        # [删系统类别 2026-10-30] 手工创建整体废弃——Provider 只能由「生成沙箱凭据」诞生
        # （cred_id NOT NULL 约束下手工创建无法满足关联；WebUI 入口已删，API 同步关停）
        raise HTTPException(status_code=410, detail={"code": 410, "message": "Provider 只能通过生成沙箱凭据创建（手工创建已废弃）"})


@router.put("/sandbox-providers/{provider_id}", operation_id="settings_sandbox_provider_update",
             summary="Update a sandbox provider")
@audited
def update_sandbox_provider(provider_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    """v3 §3.1.3：更新 Provider。级别规则：全局(system)可降级为用户/仓库级；用户/仓库级不可升为全局。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = _provider_repo.provider_row(c, provider_id, ("api_key_enc", "endpoint"))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        _old_key = row[0]
        _old_endpoint = row[1]
        # P1-4：owner 判定经唯一解析器（primary 映射优先，回退旧列）。
        _sb_cred = _sb_provider_credential_id(provider_id, cursor=c)
        # 级别变更规则（与生成凭据功能同款语义）：
        # - 当前全局(system) → 可降级 user/repo（仅 admin 操作）
        # - 当前用户级/仓库级(user) → 不可升为全局
        # [删系统类别 2026-10-30] 权限单一条件：凭据 owner；级别(scope_level)参数废弃——
        # 范围在凭据上改（重新生成凭据），平台编辑只管接入配置（endpoint/key/extra/上限/启停）
        if not (_sb_cred and _sb_cred_report_owner(_sb_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})

        endpoint = (body.get("endpoint") or "").strip()
        if not endpoint:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "endpoint 不能为空"})

        # platform 不可改，从 DB 取
        _prow = _provider_repo.provider_row(c, provider_id, ("platform", "extra_config"))
        platform = _prow[0]
        # [P1-7] 自动换发的 DevBox Provider 以 extra_config.relay_key_id 标识；其
        # api_key_enc 由 AK/SK 换发链维护，手工覆盖会让运行 Key 与 relay 档案脱钩
        # （吊销回收失败/错 Key）。档案以库内旧值为准，避免请求体覆盖时丢失判据。
        try:
            _p1_stored_extra = json.loads(_prow[1] or "{}")
        except Exception:
            _p1_stored_extra = {}
        if not isinstance(_p1_stored_extra, dict):
            _p1_stored_extra = {}
        _p1_relay_key_id = str(_p1_stored_extra.get("relay_key_id") or "").strip()
        _p1_api_key_input = body.get("api_key")
        # extra_config 语义（与 api_key 同款）：
        # - 缺省（None）或空对象 {} → 保留 DB 旧值。前端编辑表单从平台 schema 动态组装
        #   extra_config，schema 未定义的字段（如 proxy_node_ip）不在表单里——空对象是
        #   常态，不能据此清空（曾两次清空 proxy_node_ip → 云沙箱 DNS 失败）
        # - 非空 → 覆盖 + 校验
        _body_extra = body.get("extra_config")
        if _body_extra:
            extra = _validate_extra_config(platform, _body_extra)
        else:
            try:
                extra = json.loads(_prow[1] or "{}")
            except Exception:
                extra = {}
            if not extra:
                extra = {}
        extra_json = json.dumps(extra, ensure_ascii=False)

        if (platform == "devbox" and _p1_relay_key_id
                and _p1_api_key_input is not None
                and str(_p1_api_key_input).strip()):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "error_code": "DEVBOX_RELAY_KEY_IMMUTABLE",
                "message": (f"该 DevBox Provider 的 API Key 由 AK/SK 自动换发"
                            f"（relay_key_id={_p1_relay_key_id}），不支持手工覆盖；"
                            "如需更换请通过 AK/SK 重新换发，或删除后重建"),
            })
        # 空串不清空自动换发密钥：保留 relay 档案对应的运行 Key（表单留空即不改）。
        _p1_skip_key = bool(platform == "devbox" and _p1_relay_key_id
                            and _p1_api_key_input is not None
                            and not str(_p1_api_key_input).strip())

        from src.kernel.crypto import encrypt
        api_key_plain = body.get("api_key")
        if _p1_skip_key:
            api_key_enc = _old_key
        elif api_key_plain is not None:
            api_key_enc = encrypt(api_key_plain) if api_key_plain else ""
        else:
            api_key_enc = _old_key

        # [范围由凭据承担] scope_level/repo_key 参数废弃——级别在凭据上改

        enabled_val = body.get("enabled")
        max_sandboxes = int(body.get("max_sandboxes", 10))
        if max_sandboxes < 1 or max_sandboxes > 20:
            max_sandboxes = 10

        # [旧 valid 失效] DevBox 接入配置（api_key/endpoint）实际变更 → 旧校验结论
        # 不再成立：落库仍由本函数完成，随后重置 pending 并入队 validate_cred。
        # 非 DevBox（Cube 等）不强制校验，行为不变；配置未变（只改 extra/上限/启停）
        # 不重置，避免把已 valid 的 Provider 无谓打回 pending。
        _conn_changed = (endpoint != str(_old_endpoint or "")
                         or api_key_enc != str(_old_key or ""))
        _revalidate_needed = bool(platform == "devbox" and _conn_changed)

        _upd = {"endpoint": endpoint, "api_key_enc": api_key_enc,
                "extra_config": extra_json, "max_sandboxes": max_sandboxes,
                "updated_by": user["username"]}
        if enabled_val is not None:
            _upd["enabled"] = 1 if enabled_val else 0
        _provider_repo.update_provider_config(c, provider_id, **_upd)
        db.commit()
    log.info(f"provider updated: user={user['username']} id={provider_id}")
    if _revalidate_needed:
        # pending + 幂等入队 validate_cred（无 Worker 时保持 queued，不伪造 valid）。
        from src.domains.mgmt.public import requeue_provider_validation
        requeue_provider_validation(provider_id, int(_sb_cred or 0),
                                    created_by=str(user.get("username") or ""))
    return {"message": "Provider 已更新"}


@router.put("/sandbox-providers/{provider_id}/toggle", operation_id="settings_sandbox_provider_toggle",
             summary="Toggle a sandbox provider")
@audited
def toggle_sandbox_provider(provider_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    """v3 §3.1.5：启停 Provider。

    [沙箱凭据口径对齐 64a02adde] 沙箱凭据生成的 Provider（global 凭据 → scope=system），
    其 owner 判定走 _sb_cred_report_owner（凭据 owner_name=当前用户或 admin）——
    [删系统类别 2026-10-30] 权限单一条件：凭据 owner——系统预置类别已删除。
    """
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = _provider_repo.provider_row(c, provider_id, ("id",))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        # [删系统类别] 权限单一条件：凭据 owner；P1-4 经唯一解析器。
        _sb_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_sb_cred and _sb_cred_report_owner(_sb_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        _provider_repo.update_provider_config(
            c, provider_id, enabled=1 if body.get("enabled") else 0,
            updated_by=user["username"])
        db.commit()
    return {"message": "Provider 已更新"}


@router.put("/sandbox-templates/{tpl_id}/toggle", operation_id="settings_sandbox_template_toggle",
            summary="Toggle a sandbox template")
@audited
def toggle_sandbox_template(tpl_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    """启停模板。enabled=0 的模板不参与 cloud_worker 引擎展开（引擎不注册）。

    与 Provider toggle 同款权限语义（system scope 拒改 / owner 校验）。
    """
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    with db_lock:
        c = db.cursor()
        c.execute(
            # [db9d2fb7f 对账漏改修复 2026-10-30] pc.scope/pc.user_id 列已删——SELECT 只留
            # provider_id；有效凭据走 P1-4 唯一解析器。
            "SELECT t.provider_id FROM grape_t_sandbox_templates t "
            "LEFT JOIN grape_t_sandbox_provider_config pc ON pc.id = t.provider_id WHERE t.id=?",
            (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        # [删系统类别] 权限单一条件：凭据 owner；P1-4 经唯一解析器。
        _tpl_cred = _sb_provider_credential_id(row[0], cursor=c)
        if _tpl_cred and not _sb_cred_report_owner(_tpl_cred, user):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        if not _tpl_cred:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无凭据 Provider（已废弃类别）"})
        c.execute("UPDATE grape_t_sandbox_templates SET enabled=?, updated_at=?, updated_by=? WHERE id=?",
                  (1 if body.get("enabled") else 0,
                   datetime.now(timezone.utc).isoformat(), user["username"], tpl_id))
        db.commit()
    return {"message": "模板已更新"}


@router.post("/sandbox-providers/{provider_id}/health", operation_id="settings_sandbox_provider_health",
              summary="Health check a sandbox provider")
@audited
def health_sandbox_provider(provider_id: str, user: dict = Depends(require_no_session_token)):
    """v3 §3.1.6：健康检查。控制面只入队，Worker 执行并上报。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # [d1e242cba 对账漏改修复 2026-10-30] 原 SELECT 含 scope/user_id/name 列(已删/
        # 换), 访问 row[7] 越界(7 列数据) + scope 权限判断用 credential_id 值 → 500。
        # 修: 7 列明确命名, 权限改凭据 owner 判定(同 bind-engine/_sb_cred_report_owner)。
        row = _provider_repo.provider_row(
            c, provider_id,
            ("runtime_credential_id", "platform", "endpoint", "api_key_enc",
             "extra_config", "max_sandboxes"))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        # P1-4：权限/状态/凭据名都用唯一解析器（primary 映射优先，回退旧列）。
        _health_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_health_cred and _sb_cred_report_owner(_health_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
    _brief = _sb_cred_brief_map()
    _cred_name = (_brief.get(int(_health_cred), ("",))[0] if _health_cred else "")

    prov = {"runtime_credential_id": _health_cred, "name": _cred_name, "platform": row[1],
            "endpoint": row[2], "api_key_enc": row[3], "extra_config": row[4],
            "max_sandboxes": row[5] or 10}
    # Worker-only management path: no Cube API call from the control plane.
    # Queue a health job, wait for the bound Worker to report, then read the DB.
    import time
    from datetime import datetime, timezone
    from src.domains.mgmt.public import (enqueue_sandbox_worker_job,
                                         get_sandbox_worker_job)
    try:
        from src.domains.runtime.public import list_runtime_credentials
        _cred_rows = {int(x.get("id") or 0): x for x in (list_runtime_credentials() or [])}
    except Exception:
        _cred_rows = {}
    _cred = _cred_rows.get(int(_health_cred or 0)) or {}
    _seen = str(_cred.get("last_seen_at") or "")
    _online = False
    if _seen:
        try:
            _dt = datetime.fromisoformat(_seen.replace("Z", "+00:00"))
            _online = (datetime.now(timezone.utc) - _dt).total_seconds() < 90
        except Exception:
            _online = False
    if not _online:
        return {"healthy": False, "reason": "no online Worker bound to this Provider"}
    _jid = enqueue_sandbox_worker_job(provider_id, "health",
                                      created_by=(user.get("username") or "admin"))
    _deadline = time.time() + 20
    while time.time() < _deadline:
        _job = get_sandbox_worker_job(_jid) or {}
        if _job.get("status") in ("succeeded", "failed"):
            if _job.get("status") == "failed":
                return {"healthy": False, "reason": _job.get("error") or "worker health failed"}
            _res = _job.get("result") or {}
            return {"healthy": bool(_res.get("healthy")),
                    "reason": str(_res.get("reason") or "")}
        time.sleep(0.5)
    return {"healthy": False, "reason": "worker health check timed out"}


@router.post("/sandbox-templates/{tpl_id}/bind-engine", operation_id="settings_bind_engine",
             summary="Bind engine to template")
@audited
def bind_engine(tpl_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    """v3 §3.2.5：绑定引擎到模板。UNIQUE(provider_id, engine_type) DB 级保证。幂等。"""
    engine_type = (body.get("engine_type") or "").strip()
    if not engine_type:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "engine_type 不能为空"})
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        provider_id = row[0]
        # 权限校验：Provider 有效凭据（P1-4 唯一解析器）
        _bind_cred = _sb_provider_credential_id(provider_id, cursor=c)
        # [删系统类别] 权限单一条件：凭据 owner
        if not (_bind_cred and _sb_cred_report_owner(_bind_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        # [多模板共用引擎] 同 Provider 下同一引擎可绑多个模板（四段式引擎名区分）——
        # R5 一引擎一模板的 409 冲突检测废除；UNIQUE(provider_id,engine_type,template_id)
        # 保证同模板重复绑定幂等
        from src.kernel.sandbox_uid import new_row_uid as _nru_bd
        c.execute("SELECT id FROM grape_t_engine_template_binding "
                  "WHERE provider_id=? AND engine_type=? AND template_id=?",
                  (provider_id, engine_type, tpl_id))
        _bind_row = c.fetchone()
        if _bind_row:
            c.execute("UPDATE grape_t_engine_template_binding SET status='manual', "
                      "updated_at=? WHERE id=?", (_now, _bind_row[0]))
        else:
            c.execute("INSERT INTO grape_t_engine_template_binding "
                      "(id, provider_id, engine_type, template_id, status, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (_nru_bd(), provider_id, engine_type, tpl_id, "manual", _now, _now))
        c.execute("DELETE FROM grape_t_engine_template_binding_suppressions "
                  "WHERE provider_id=? AND engine_type=? AND template_id=?",
                  (provider_id, engine_type, tpl_id))
        db.commit()
    return {"message": "引擎已绑定"}


@router.delete("/sandbox-templates/{tpl_id}/bind-engine/{engine_type}", operation_id="settings_unbind_engine",
                summary="Unbind engine from template")
@audited
def unbind_engine(tpl_id: str, engine_type: str, user: dict = Depends(require_no_session_token)):
    """v3 §3.2.5：解绑引擎。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        provider_id = row[0]
        # P1-4：解绑引擎同样经唯一解析器取有效凭据。
        _unbind_cred = _sb_provider_credential_id(provider_id, cursor=c)
        # [删系统类别] 权限单一条件：凭据 owner
        if not (_unbind_cred and _sb_cred_report_owner(_unbind_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        # [多模板共用引擎] 精确解绑该 (引擎,模板)——不误删同引擎在其他模板上的绑定
        c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=? AND engine_type=? AND template_id=?", (provider_id, engine_type, tpl_id))
        from src.kernel.sandbox_uid import new_row_uid as _nru_sup
        _now_unbind = datetime.now(timezone.utc).isoformat()
        c.execute(f"{_sb_ignore_verb()} INTO grape_t_engine_template_binding_suppressions "
                  "(id, provider_id, engine_type, template_id, created_at, created_by) "
                  "VALUES (?,?,?,?,?,?)",
                  (_nru_sup(), provider_id, engine_type, tpl_id, _now_unbind,
                   str(user.get("username") or "")[:64]))
        db.commit()
    return {"message": "引擎已解绑"}

@router.post("/sandbox-templates/{tpl_id}/probe", operation_id="settings_sandbox_template_probe",
             summary="Queue an owner probe job for a sandbox template")
@audited
def probe_sandbox_template(tpl_id: str, body: dict | None = None,
                           user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    from src.kernel.sandbox_uid import new_row_uid
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates WHERE id=?",
                  (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        provider_id = str(row[0] or "")
        tpl_ref = str(row[1] or "").strip()
        _probe_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_probe_cred and _sb_cred_report_owner(_probe_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
    if not tpl_ref:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TEMPLATE_REQUIRED",
            "message": "template has no platform template_id; probe job not created"})
    from src.domains.mgmt.admin import global_workers_probe as _gp
    try:
        _gp._recover_stale_probe_jobs(provider_id)
    except Exception as _rec_e:  # noqa: BLE001 - 恢复陈旧租约失败不阻断入队
        log.debug(f"owner probe stale recovery skipped provider={provider_id}: {_rec_e}")
    _gp._probe_capacity_admission(provider_id)
    with db_lock:
        c = db.cursor()
        active = _gp._probe_active_job_id(c, provider_id, tpl_id)
        if active:
            return {"job_id": active, "provider_id": provider_id, "template_id": tpl_id,
                    "template_ref": tpl_ref, "status": "queued", "reused": True}
        _gp._probe_concurrency_guard(c, provider_id)
        job_id = new_row_uid()
        now = datetime.now(timezone.utc).isoformat()
        inserted = _gp._insert_probe_job_if_absent(
            c, job_id, provider_id, tpl_id, tpl_ref,
            str(user.get("username") or "owner")[:64], now, "worker")
        if not inserted:
            active = _gp._probe_active_job_id(c, provider_id, tpl_id)
            if active:
                return {"job_id": active, "provider_id": provider_id, "template_id": tpl_id,
                        "template_ref": tpl_ref, "status": "queued", "reused": True}
        db.commit()
    return {"job_id": job_id, "provider_id": provider_id, "template_id": tpl_id,
            "template_ref": tpl_ref, "status": "queued", "reused": False}


@router.post("/sandbox-providers/{provider_id}/scan-templates", operation_id="settings_sandbox_provider_scan_templates",
             summary="Scan platform templates and import new ones")
@audited
def scan_sandbox_templates(provider_id: str, user: dict = Depends(require_no_session_token)):
    """扫描 Provider 平台侧模板，自动导入未登记的有效模板。

    执行面（文档 §10.23）：Worker pull。控制面只入队 scan job 并有界等待回执，
    平台列表调用只发生在 Worker 侧；无在线 Worker 仍返回 HTTP 200 +
    status=queued + worker_job_id（additive，job 等 Worker 上线后 claim），
    不再用 409 改变既有调用方契约。
    Worker 回执后由 mgmt 侧 reconcile 落库（纯 DB 写，不触平台 API）。
    有效性 = status 为 ready/ok；已按 template_id 去重。
    """
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        prow = _provider_repo.provider_row(c, provider_id, ("platform",))
        # P1-4：扫描权限用唯一解析器（mapping-only Provider 旧列为 0 也放行）。
        _scan_cred = _sb_provider_credential_id(provider_id, cursor=c)
    if not prow:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
    # [删系统类别] 权限单一条件：凭据 owner（扫描导入新增行归凭据 owner）
    if not (_scan_cred and _sb_cred_report_owner(_scan_cred, user)):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})

    # Worker-pull only（文档 §10.23）：控制面只入队 + 有界等待 Worker 回执，
    # 不再 import adapter / 调 list_templates。契约保持不变：始终 HTTP 200；
    # 无在线 Worker 时返回 status=queued + worker_job_id（additive），不再 409。
    from src.domains.mgmt.job_submission import submit_worker_job_soft
    _sub = submit_worker_job_soft(provider_id, "scan",
                                  created_by=(user.get("username") or "admin"))
    _res = _sub.result
    _scan = _res.get("scan") if isinstance(_res.get("scan"), dict) else {}

    def _num(key: str) -> int:
        raw = _scan.get(key, _res.get(key))
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    _added_tpls = list((_scan.get("added_templates") or _res.get("added_templates")) or [])
    _existing_tpls = list(
        (_scan.get("existing_templates") or _res.get("existing_templates")) or [])
    _out = {"scanned": _num("scanned"),
            "valid": _num("valid"),
            "existing": len(_existing_tpls) if _existing_tpls else max(0, _num("updated")),
            "added": _num("added"),
            "disabled": _num("disabled"),
            "updated": _num("updated"),
            "added_templates": _added_tpls, "existing_templates": _existing_tpls,
            "worker_job_id": _sub.job_id, "job_id": _sub.job_id,
            "executor": _sub.executor, "status": _sub.status}
    if _sub.reason:
        _out["reason"] = _sub.reason
    return _out



@router.post("/sandbox-templates/{tpl_id}/check", operation_id="settings_sandbox_template_check", summary="Check template validity")
@audited
def check_sandbox_template(tpl_id: str, user: dict = Depends(require_no_session_token)):
    """v3：手动触发模板校验。权限按 Provider scope 校验。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # [provider 列语义修复 2026-10-30] templates.provider 列语义混用(历史存平台名,
        # d1e242cba 后写入路径存凭据名)——registry 键是 platform, 统一经 provider_id
        # JOIN spc.platform 取(唯一可靠键)。用户报告: s1 模板检查报
        # 'provider s1 not in registry' 即此混用。
        c.execute(
            "SELECT t.template_id, t.provider_id, spc.platform "
            "FROM grape_t_sandbox_templates t LEFT JOIN grape_t_sandbox_provider_config spc ON spc.id = t.provider_id "
            "WHERE t.id=?", (tpl_id,))
        row = c.fetchone()
        # P1-4：校验权限/执行器归属都用唯一解析器（primary 映射优先）。
        _check_cred = _sb_provider_credential_id(row[1], cursor=c) if row else 0
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
    if not (_check_cred and _sb_cred_report_owner(_check_cred, user)):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
    # Worker-pull only（文档 §10.23）：平台建箱/kill 只在 Worker 执行。
    # 契约不变：始终 HTTP 200；无在线 Worker 时 status=queued（job 已入队，
    # Worker 上线后 claim），不再 409 NO_TEMPLATE_CHECK_EXECUTOR。
    from src.domains.mgmt.job_submission import submit_worker_job_soft
    _sub = submit_worker_job_soft(row[1], "check_template",
                                  created_by=str(user.get("username") or ""),
                                  payload={"template_id": str(row[0] or "")})
    _wres = _sub.result
    _status = str(_wres.get("status") or ("queued" if _sub.status == "queued" else "error"))
    result = {"status": _status,
              "error": str(_wres.get("error") or ""),
              "worker_job_id": _sub.job_id,
              "job_id": _sub.job_id,
              "executor": _sub.executor,
              "reason": _sub.reason}
    # 更新校验结果
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_templates SET last_check_at=?, last_check_status=?, last_check_error=? WHERE id=?",
                  (_now, result["status"], result["error"], tpl_id))
        db.commit()
    return result


def _enqueue_template_check(tpl_id: str) -> None:
    """模板创建/更新后的异步校验：只入队 check_template job（不阻塞、不直连）。

    无在线 Worker 时静默跳过（这是后台增强，不是用户显式动作；显式
    ``POST /sandbox-templates/{id}/check`` 走 soft 入队，仍返回 200 + queued）。
    """
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates "
                      "WHERE id=?", (tpl_id,))
            _row = c.fetchone()
        if not _row or not _row[0]:
            return
        from src.domains.mgmt.admin.executor_precheck import provider_executor_snapshots
        _snap = (provider_executor_snapshots([str(_row[0])]) or {}).get(str(_row[0])) or {}
        if int(_snap.get("executor_count") or 0) <= 0:
            return
        from src.domains.mgmt.public import enqueue_sandbox_worker_job
        enqueue_sandbox_worker_job(str(_row[0]), "check_template",
                                   created_by="template-auto",
                                   payload={"template_id": str(_row[1] or "")})
    except Exception as _e:  # noqa: BLE001 - 后台校验入队失败不影响模板保存
        log.debug(f"template auto check enqueue skipped tpl={tpl_id}: {_e}")


def _provider_config_from_db(platform: str, provider_id: str | None = None) -> dict | None:
    """从 grape_t_sandbox_provider_config 取配置，经 adapter 归一化。

    health 端点同款逻辑；无记录/无 adapter 返回 None。
    优先按 provider_id 精确取（模板校验场景），无 id 时回退 system scope 行。
    """
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        _cols = ("platform", "endpoint", "api_key_enc", "runtime_credential_id",
                 "extra_config", "max_sandboxes")
        if provider_id:
            row = _provider_repo.provider_row(c, provider_id, _cols)
        else:
            row = _provider_repo.provider_row_by_platform(c, platform, _cols)
    if not row:
        return None
    # G-02：runtime_credentials 归 runtime——凭据名经 brief map 取（mgmt 不直连）
    _brief = _sb_cred_brief_map()
    _cred_name = (_brief.get(int(row[3]), ("",))[0] if row[3] else "")
    from src.kernel.crypto import decrypt
    _api_key = decrypt(row[2]) if row[2] else ""
    from src.domains.runtime.public import normalize_sandbox_provider_config
    return normalize_sandbox_provider_config(row[0], {
        "platform": row[0], "name": _cred_name, "endpoint": row[1],
        "api_key": _api_key, "extra_config": row[4],
        "max_sandboxes": row[5],
    })


# ====== Sandbox Provider 配置管理（设计文档 §1.3 + §1.5）======


def _validate_extra_config(platform: str, extra: dict) -> dict:
    """通过 adapter 校验 extra_config——必填+类型+白名单。
    不合法时 adapter 抛 ValueError，此处捕获转 HTTPException 400。"""
    from src.domains.runtime.public import validate_sandbox_provider_extra_config
    try:
        return validate_sandbox_provider_extra_config(platform, extra or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})


@router.get("/sandbox-provider-configs", operation_id="settings_provider_configs",
            summary="List sandbox provider configs",
            description="Lists all sandbox provider configs. api_key is masked (***).")
def list_provider_configs(user: dict = Depends(require_no_session_token)):
    """列出 provider 配置（P1-6）。

    - 平台管理员全量；
    - 非 admin 只返回自己 owner 的 Provider；endpoint/extra_config 不返回，
      api_key 永远掩码。
    """
    from src.kernel.bulk_read import reader
    with reader() as c:
        # [provider 列已删 2026-11-06 修复] 列表按 platform 展示 + runtime_credential_id
        # 供前端深链；[Issue #5011] provider_uid 的缺列探测与 description 映射列名都
        # 收在 provider_credential_ref.provider_config_rows 内（缺列降级 ''，补列不漂移）。
        rows = _provider_repo.provider_config_rows(c)
    _is_admin = _is_platform_admin(user)
    # P1-4：可见性/展示都用唯一解析器（primary 映射优先，回退旧列）。
    _cred_map = _sb_provider_credential_ids([str(r.get("id") or "") for r in rows])
    if not _is_admin:
        rows = [r for r in rows
                if _provider_config_owner_visible(r.get("id"), user)]
    # G-02：runtime_credentials 归 runtime——凭据名经 brief map 合并（mgmt 不直连）
    _brief = _sb_cred_brief_map()
    result = []
    for r in rows:
        extra = json.loads(r["extra_config"]) if r["extra_config"] else {}
        _cid = int(_cred_map.get(str(r.get("id") or ""), 0) or 0)
        result.append({
            "id": r["id"],
            "provider": r["platform"],
            "name": (_brief.get(int(_cid), ("",))[0] if _cid else "") or "",
            # P1-6：非 admin 不返回 endpoint/extra_config（owner 也不例外）。
            "endpoint": (r["endpoint"] if _is_admin else ""),
            "api_key": "***" if r["api_key_enc"] else "",
            "extra_config": (extra if _is_admin else {}),
            "enabled": r["enabled"],
            "updated_at": str(r["updated_at"]) if r["updated_at"] else "",
            # P2-6：数字凭据 id 是内部标识，普通用户面不返回。
            "runtime_credential_id": (_cid if _is_admin else 0),
            "credential_ref_state": ("none" if _cid <= 0
                                     else ("ok" if _cid in _brief else "missing")),
            "provider_uid": r.get("provider_uid") or "",
        })
    return {"configs": result}


@router.put("/sandbox-provider-configs/{provider}", operation_id="settings_provider_config_update",
            summary="Update sandbox provider config",
            description="Updates a sandbox provider config. api_key is sent in plaintext and encrypted server-side. Sending api_key=null preserves the existing DB value.")
@audited
def update_provider_config(provider: str, body: dict, user: dict = Depends(require_no_session_token)):
    """更新 provider 配置。api_key 明文传入，服务端加密存储。

    - api_key 传 None（未传字段）→ 保留 DB 旧值（不覆盖）
    - api_key 传非空字符串 → 加密覆盖
    - api_key 传空字符串 → 清除（置空）
    """
    _require_admin(user)
    from src.domains.runtime.public import get_cloud_platforms
    if provider not in get_cloud_platforms():
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"platform 必须为 {get_cloud_platforms()}"})

    endpoint = (body.get("endpoint") or "").strip()
    if not endpoint:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "endpoint 不能为空"})

    extra = body.get("extra_config") or {}
    extra = _validate_extra_config(provider, extra)
    extra_json = json.dumps(extra, ensure_ascii=False)

    from src.kernel.crypto import encrypt
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        # [2026-12-12 修复] provider 参数是 platform 名；该表无 provider 列（grape#6666）
        row = _provider_repo.provider_row_by_platform(c, provider, ("id", "api_key_enc"))
        # enabled 处理：传了值 → 覆盖；没传 → 保留 DB 旧值（UPDATE）/ 默认 1（INSERT）
        enabled_val = body.get("enabled")
        if row:
            # api_key 处理：传了新值 → 加密覆盖；没传（None）→ 保留 DB 旧值
            api_key_plain = body.get("api_key")
            if api_key_plain is not None:
                api_key_enc = encrypt(api_key_plain) if api_key_plain else ""
            else:
                api_key_enc = row[1]  # 保留旧值
            _upd = {"endpoint": endpoint, "api_key_enc": api_key_enc,
                    "extra_config": extra_json, "updated_by": user["username"]}
            if enabled_val is not None:
                _upd["enabled"] = 1 if enabled_val else 0
            _provider_repo.update_provider_config(c, row[0], **_upd)
        else:
            # 新增行：runtime_credential_id 为 NOT NULL 且无默认，此处 body 无凭据可写。
            # Provider 只能由平台凭据上报创建，故拒绝而不是落一行无凭据配置。
            raise HTTPException(status_code=404, detail={
                "code": 404,
                "message": f"provider 配置不存在: {provider}；请先通过平台凭据创建 Provider 后再更新",
            })
        db.commit()
    log.info(f"provider config updated: user={user['username']} provider={provider}")
    return {"provider": provider, "message": "配置已更新"}


# ===== v3：Provider 插拔设计 API（cloud-sandbox-provider-pluggable-design.md §3）=====

def _validate_platform(platform: str) -> str:
    """从 adapter registry 动态获取支持的平台列表。"""
    from src.domains.runtime.public import get_cloud_platforms
    supported = get_cloud_platforms()
    if platform not in supported:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"platform 必须为 {supported}"})
    return platform


@router.get("/sandbox-platforms", operation_id="settings_sandbox_platforms",
            summary="List supported sandbox platforms",
            description="Returns supported platform names and their extra_config fields. Driven by backend registry + Pydantic models, no hardcoding.")
def list_sandbox_platforms(user: dict = Depends(require_no_session_token)):
    """返回云沙箱平台列表 + 每个平台的 ui_schema。本地沙箱不在此列表中。
    按 adapter.priority 排序（小的优先），前端默认选第一个。"""
    from src.domains.runtime.public import get_all_adapters
    cloud_adapters = sorted(
        [a for a in get_all_adapters() if getattr(a, "is_cloud", True)],
        key=lambda a: getattr(a, "priority", 100),
    )
    platforms = []
    for adapter in cloud_adapters:
        platforms.append({
            "platform": adapter.platform,
            "display_name": getattr(adapter, "display_name", adapter.platform),
            "priority": getattr(adapter, "priority", 100),
            "ui_schema": adapter.ui_schema().to_dict(),
            # [USP] manifest 能力声明透传——前端按 capabilities 渲染按钮
            # （无 list_templates 不显示"扫描"），替代点击后 400
            "manifest": getattr(adapter, "MANIFEST", None),
        })
    return {"platforms": platforms}


@router.get("/sandbox-engines", operation_id="settings_sandbox_engines",
            summary="List supported sandbox engines",
            description="Returns engine types supported by cloud sandbox orchestration (driven by ENGINE_REGISTRY, no hardcoding).")
def list_sandbox_engines(user: dict = Depends(require_no_session_token)):
    """返回云沙箱支持的引擎列表——数据源 ENGINE_REGISTRY（engine_strategies.py）。

    与 /sandbox-platforms 对称；新增引擎只需在 ENGINE_REGISTRY 加条目，
    本端点与前端零改动。

    installable: Installer.install_cmd 非空 = 建箱时可自动安装（hermes/opencode）；
    False = 无安装脚本，只能预装进镜像（codearts 模式）。
    """
    from src.domains.runtime.public import engine_plugins_info
    return {"engines": engine_plugins_info()}


# ===== [沙箱迁移] 用户 LLM 凭据管理（feat/devbox-sandbox-integration 迁移）=====
# grape_t_user_llm_credentials 表的写入入口——沙箱 agent 引擎的模型凭据配置
class LLMCredentialBody(BaseModel):
    """用户 LLM API key（加密存储）。"""
    provider: str = "custom"
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    engine_type: str = "common"  # 'common'=通用兜底, 'hermes'/'opencode'=引擎专属


def _require_repo_llm_admin(repo_key: str, user: dict):
    """[repo-llm-credential] 仓库 LLM 凭据编辑权限——口径复用仓库 Bot Token（FR-20.5）：
    托管人(host_user_id) / user_repos.is_admin / 全局 admin。"""
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
    if user.get("role", "") == "admin":
        return
    # [U3 修复 2026-11-13] managed_repos.repo_key 带平台前缀（gitcode:owner/repo），
    # 调用方传的是 URL 形态（owner/repo）——此前直查恒 miss → 仓库托管人自己也
    # 403（E2E 实证账号是 host 仍被拒）。统一走 _resolve_repo_key 解析实际键。
    repo_key = _resolve_repo_key(repo_key)
    try:
        with _sm_dl:
            _c = _sm_db.cursor()
            _c.execute("SELECT host_user_id FROM managed_repos WHERE repo_key=? AND host_user_id=?",
                       (repo_key, user["id"]))
            if _c.fetchone():
                return
            _c.execute("SELECT is_admin FROM user_repos WHERE user_id=? AND repo_key=? AND is_admin=1",
                       (user["id"], repo_key))
            if _c.fetchone():
                return
    except Exception:
        pass
    raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限：仅仓库托管人/管理员可编辑 LLM 凭据"})


class RepoLLMCredentialBody(BaseModel):
    """[repo-llm-credential] 仓库级 LLM 凭据（仓库资产，加密存储）。api_key 留空=保留旧值。"""
    repo_key: str
    engine_type: str = "common"
    provider: str = "custom"
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    enabled: bool = True


@router.get("/llm-credentials/repo", operation_id="settings_repo_llm_credentials_list",
            summary="List repo LLM credentials")
def list_repo_llm_credentials(repo_key: str = "", user: dict = Depends(require_no_session_token)):
    """列出仓库 LLM 凭据（不回明文——api_key 只报 has_key 布尔）。读权限=仓库可见即可。"""
    from src.kernel.session_manager import db, db_lock
    if not repo_key:
        return {"credentials": []}
    from src.api.deps import guard_repo_read as _guard_repo_read
    _guard_repo_read(user, "repo.settings.read", repo_key)
    from src.kernel.bulk_read import reader
    with reader() as c:
        rows = c.execute("SELECT id, engine_type, provider, api_key_enc, base_url, model, enabled, updated_by, updated_at "
                         "FROM grape_t_repo_llm_credentials WHERE repo_key=? ORDER BY id", (repo_key,)).fetchall()
    return {"credentials": [
        {"id": r[0], "engine_type": r[1], "provider": r[2], "has_key": bool(r[3]),
         "base_url": r[4], "model": r[5], "enabled": bool(r[6]), "updated_by": r[7], "updated_at": r[8]}
        for r in rows]}


@router.post("/llm-credentials/repo", operation_id="settings_repo_llm_credential_upsert",
             summary="Create or update repo LLM credential")
@audited
def upsert_repo_llm_credential(body: RepoLLMCredentialBody, user: dict = Depends(require_no_session_token)):
    """新增/更新（repo_key+engine_type UPSERT）。api_key 留空=保留旧值。仅仓库管理员。"""
    from src.kernel.crypto import encrypt
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    repo_key = (body.repo_key or "").strip()
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "repo_key 不能为空"})
    _require_repo_llm_admin(repo_key, user)
    from src.domains.runtime.public import has_engine_type
    if body.engine_type != "common" and not has_engine_type(body.engine_type):
        raise HTTPException(400, detail={"code": 400, "message": f"invalid engine_type: {body.engine_type}"})
    VALID_PROVIDERS = {"openai", "azure", "deepseek", "zhipu", "moonshot", "qwen", "custom"}
    if body.provider not in VALID_PROVIDERS:
        raise HTTPException(400, detail={"code": 400, "message": f"unsupported provider: {body.provider}"})
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id, api_key_enc FROM grape_t_repo_llm_credentials WHERE repo_key=? AND engine_type=?",
                        (repo_key, body.engine_type)).fetchone()
        # 留空不改：api_key 非空才 encrypt 覆盖；空则沿用旧值（首建必须提供）
        if body.api_key.strip():
            _enc = encrypt(body.api_key.strip())
        elif row and row[1]:
            _enc = row[1]
        else:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "首次配置必须提供 API key"})
        if row:
            c.execute("UPDATE grape_t_repo_llm_credentials SET provider=?, api_key_enc=?, base_url=?, model=?, "
                      "enabled=?, updated_by=?, updated_at=? WHERE id=?",
                      (body.provider, _enc, body.base_url, body.model, 1 if body.enabled else 0,
                       user["username"], _now, row[0]))
            rid = row[0]
        else:
            from src.kernel.sandbox_uid import new_row_uid as _nru_rc
            rid = _nru_rc()
            c.execute("INSERT INTO grape_t_repo_llm_credentials (id, repo_key, engine_type, provider, api_key_enc, "
                      "base_url, model, enabled, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (rid, repo_key, body.engine_type, body.provider, _enc, body.base_url, body.model,
                       1 if body.enabled else 0, user["username"], _now))
        db.commit()
    return {"id": rid, "message": "仓库 LLM 凭据已保存"}


@router.put("/llm-credentials/repo/{cred_id}/toggle", operation_id="settings_repo_llm_credential_toggle")
@audited
def toggle_repo_llm_credential(cred_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    """启停。仅仓库管理员。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT repo_key FROM grape_t_repo_llm_credentials WHERE id=?", (cred_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        _require_repo_llm_admin(row[0], user)
        c.execute("UPDATE grape_t_repo_llm_credentials SET enabled=? WHERE id=?",
                  (1 if body.get("enabled") else 0, cred_id))
        db.commit()
    return {"message": "已更新"}


@router.delete("/llm-credentials/repo/{cred_id}", operation_id="settings_repo_llm_credential_delete")
@audited
def delete_repo_llm_credential(cred_id: str, user: dict = Depends(require_no_session_token)):
    """删除仓库共享 LLM 凭据。不存在即成功（删除天然幂等，不新建任何记录）。"""
    from src.kernel.session_manager import db, db_lock
    _deleted, _repo_key = False, ""
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT repo_key FROM grape_t_repo_llm_credentials WHERE id=?", (cred_id,)).fetchone()
        if not row:
            # 目标已不存在：等价于删除完成。管理员校验无从绑定仓库，且无记录可删/可写。
            _deleted = False
        else:
            _require_repo_llm_admin(row[0], user)
            _repo_key = row[0] or ""
            c.execute("DELETE FROM grape_t_repo_llm_credentials WHERE id=?", (cred_id,))
            db.commit()
            _deleted = True
    # 破坏性写操作（实删与幂等命中）都必须留审计痕——同族 llm_credential_toggle /
    # runtime_credential_revoked 口径；detail 只记 cred_id/repo_key/deleted，不落密钥。
    # 审计失败不阻断主路径；锁外调用（log_audit 自取锁）。
    try:
        from src.domains.mgmt.auth import audit as _auth_audit
        _auth_audit.log_audit(
            "repo_llm_credential_deleted", user_id=user["id"],
            detail={"cred_id": str(cred_id), "repo_key": _repo_key, "deleted": _deleted})
    except Exception as _audit_e:
        log.warning(f"repo llm credential delete audit failed: {_audit_e}")
    return {"message": "已删除", "id": cred_id, "deleted": _deleted}


@router.post("/llm-credentials", operation_id="settings_llm_credential_create", summary="Create LLM credential", description="Save LLM API key (encrypted). One credential per engine_type per user.")
@audited
def create_llm_credential(body: LLMCredentialBody, user: dict = Depends(require_no_session_token)):
    """创建/更新 LLM 凭据（加密存储到 grape_t_user_llm_credentials 表）。"""
    from src.kernel.crypto import encrypt
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone

    if not body.api_key.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API key 不能为空"})

    # 白名单校验 engine_type（惰性导入防循环依赖）
    from src.domains.runtime.public import has_engine_type
    if body.engine_type != "common" and not has_engine_type(body.engine_type):
        raise HTTPException(400, detail={"code": 400, "message": f"invalid engine_type: {body.engine_type}"})

    # provider 白名单——防止用户填不认识的 provider（如 anthropic），让错误在配置阶段暴露
    VALID_PROVIDERS = {"openai", "azure", "deepseek", "zhipu", "moonshot", "qwen", "custom"}
    if body.provider not in VALID_PROVIDERS:
        raise HTTPException(400, detail={"code": 400, "message": f"unsupported provider: {body.provider}, must be one of: {', '.join(sorted(VALID_PROVIDERS))}"})

    _now = datetime.now(timezone.utc).isoformat()
    _enc = encrypt(body.api_key.strip())

    try:
        with db_lock:
            c = db.cursor()
            # UPSERT：同 user + engine_type 覆盖
            c.execute("SELECT id FROM grape_t_user_llm_credentials WHERE user_id=? AND engine_type=?", (user["id"], body.engine_type))
            existing = c.fetchone()
            if existing:
                c.execute(
                    "UPDATE grape_t_user_llm_credentials SET provider=?, api_key_enc=?, base_url=?, model=?, updated_at=? WHERE id=?",
                    (body.provider, _enc, body.base_url, body.model, _now, existing[0])
                )
            else:
                from src.kernel.sandbox_uid import new_row_uid as _nru_uc
                c.execute(
                    "INSERT INTO grape_t_user_llm_credentials (id, user_id, provider, api_key_enc, base_url, model, enabled, engine_type, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (_nru_uc(), user["id"], body.provider, _enc, body.base_url, body.model, body.engine_type, _now, _now)
                )
            db.commit()
    except Exception as e:
        raise HTTPException(status_code=500, detail={"code": 500, "message": f"保存 LLM 凭据失败: {e}"})

    log.info(f"LLM credential saved: user={user['username']} provider={body.provider} engine_type={body.engine_type}")
    return {"status": "ok", "message": "LLM 凭据已保存（加密存储）"}


@router.get("/llm-credentials/system-status", operation_id="settings_system_llm_status",
            summary="Global system LLM readiness",
            description="Per-engine readiness. An enabled common credential is the universal fallback.")
def system_llm_status(engine_types: str = "", user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.public import list_system_llm_credentials
    rows = list_system_llm_credentials() or []
    enabled = {str(r.get("engine_type") or "") for r in rows if r.get("enabled")}
    common = "common" in enabled
    requested = sorted({e.strip() for e in (engine_types or "").split(",") if e.strip()})
    configured = common or (all(e in enabled for e in requested) if requested else bool(enabled))
    return {"configured": configured, "common": common, "engines": sorted(enabled)}

@router.get("/llm-credentials", operation_id="settings_llm_credentials", summary="List LLM credentials", description="List user's LLM credentials without plaintext keys.")
def list_llm_credentials(user: dict = Depends(require_no_session_token)):
    """列出用户的 LLM 凭据（不含明文 key）。"""
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute(
            "SELECT id, provider, base_url, model, enabled, engine_type, created_at, updated_at "
            "FROM grape_t_user_llm_credentials WHERE user_id=? ORDER BY id",
            (user["id"],)
        )
        rows = c.fetchall()
    return {
        "credentials": [
            {
                "id": r[0], "provider": r[1], "base_url": r[2] or "",
                "model": r[3] or "", "enabled": r[4], "engine_type": r[5] or "common",
                "created_at": r[6] or "", "updated_at": r[7] or "",
            }
            for r in rows
        ]
    }


@router.get("/llm-engine-types", operation_id="settings_llm_engine_types", summary="List available engine types for LLM credentials")
def list_llm_engine_types(user: dict = Depends(require_no_session_token)):
    """返回引擎类型列表（common + ENGINE_REGISTRY keys）。"""
    from src.domains.runtime.public import engine_types
    types = [{"value": "common", "label": "通用（兜底）"}]
    for engine in engine_types():
        types.append({"value": engine, "label": engine})
    return {"engine_types": types}


@router.put("/llm-credentials/{cred_id}/toggle", operation_id="settings_llm_credential_toggle", summary="Toggle LLM credential", description="Enable/disable a user-owned LLM credential (owner only).")
@audited
def toggle_llm_credential(cred_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    """启停用户级 LLM 凭据（仅限本人凭据）。

    前端 LlmCredManager.vue（user 模式）的「禁用/启用」按钮调用本接口；
    仓库级凭据走 /llm-credentials/repo/{cred_id}/toggle，勿混用。
    """
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id FROM grape_t_user_llm_credentials WHERE id=? AND user_id=?",
            (cred_id, user["id"])
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "LLM 凭据不存在"})
        c.execute(
            "UPDATE grape_t_user_llm_credentials SET enabled=?, updated_at=? WHERE id=? AND user_id=?",
            (1 if body.get("enabled") else 0, datetime.now(timezone.utc).isoformat(), cred_id, user["id"])
        )
        db.commit()
    log.info(f"LLM credential toggled: user={user['username']} cred_id={cred_id} enabled={1 if body.get('enabled') else 0}")
    # QA M2 整改（2026-12-05）：新增写操作补审计留痕（同族 credential_reveal /
    # runtime_credential_issued 口径；detail 不落密钥）。审计失败不阻断主路径。
    try:
        from src.domains.mgmt.auth import audit as _auth_audit
        _auth_audit.log_audit(
            "llm_credential_toggle", user_id=user["id"],
            detail={"cred_id": str(cred_id), "enabled": bool(body.get("enabled"))})
    except Exception as _audit_e:
        log.warning(f"LLM credential toggle audit failed: {_audit_e}")
    return {"status": "ok", "message": "已更新"}


@router.delete("/llm-credentials/{cred_id}", operation_id="settings_llm_credential_delete", summary="Delete LLM credential")
@audited
def delete_llm_credential(cred_id: str, user: dict = Depends(require_no_session_token)):
    """删除 LLM 凭据。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_llm_credentials WHERE id=? AND user_id=?", (cred_id, user["id"]))
        db.commit()
        if c.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "LLM 凭据不存在"})
    return {"status": "deleted"}
