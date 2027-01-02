from src.kernel.audit.decorators import audited

import copy
import json
import os as _os_module

# 纯 env：未设=None（禁用上限，不限 max_sandboxes）；五源注释：1.来源=沙箱池容量安全帽
# 2.约束=单 Provider 最大沙箱数 3.影响=Provider 可配 max_sandboxes 上限 4.回退=None 不限制 5.定案=20 为经验值
_sb_cap_raw = _os_module.environ.get("GRAPE_MAX_SANDBOXES_CAP")
_MAX_SANDBOXES_CAP = int(_sb_cap_raw) if _sb_cap_raw else None  # None=禁用上限

import re

import threading

import time

from datetime import datetime, timedelta, timezone

from typing import Literal

from fastapi import APIRouter, HTTPException, Depends, Header, Request, Response, Query

from pydantic import BaseModel

from src.kernel.host_identity import engine_host
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.ownership import user_owns_identity

from src.api.deps import (get_user_or_none, require_admin as _deps_require_admin,
                          require_no_session_token, require_no_session_token_or_admin,
                          require_org_member,
                          require_org_member_or_admin,
                          require_org_member_or_platform_admin,
                          require_settings_runtime_owner_or_admin,
                          resolve_user_org_role, user_can_edit_runtime_tags)

from src.kernel.config import env_int, log

_GLOBAL_CRED_DENIED = None
_GLOBAL_CRED_LOCK = __import__("threading").Lock()

from src.kernel.time_utils import normalize_event_time

from src.kernel.repo_key import from_repo_key
from src.domains.mgmt import provider_credential_ref as _provider_repo
from src.domains.runtime import public as _rt

from src.domains.mgmt.runtime_dedupe import (
    archive_policy as _archive_policy,
    dedupe_runtime_rows as _dedupe_runtime_rows,
    engine_dedupe_key as _engine_dedupe_key,
    merge_device_rows as _merge_device_rows,
    runtime_device_key as _runtime_device_key,
    runtime_effective_online as _runtime_effective_online,
    runtime_source_view as _runtime_source_view,
)


def require_admin(
    request: Request = None,
    authorization: str = Header(None),
    _contract_visibility: dict | None = Depends(get_user_or_none),
) -> dict:
    return _deps_require_admin(request=request, authorization=authorization)

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _hide_local_engine_runtimes(runtimes):
    from src.domains.runtime.engine.engine_select import (
        disable_recognize_local_engine, is_local_direct_member)
    if not disable_recognize_local_engine():
        return runtimes
    return [rt for rt in (runtimes or []) if not is_local_direct_member(rt)]

SANDBOX_PROVIDER_REGISTRATION_FAILED = "sandbox_provider_registration_failed"

def _resolve_repo_key(owner_repo: str, provider: str = "") -> str:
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


def _order_repo_keys_by_primary(repo_keys, primary_repo_key: str = "",
                                old_primary_repo_key: str = "") -> list[str]:
    """把显式 ``primary_repo_key`` 排到集合首位（主仓语义显式化，Issue #6713）。

    归一优先序：显式值 → 原主仓（仍在集合时保留，不静默换主仓）→ 按 repo_key
    排序的首个。不依赖输入集合顺序——调用方集合来自多选，顺序无业务含义。
    """
    keys = list(repo_keys or [])
    if not keys:
        return []
    from src.kernel.repo_key import bare_matches

    def _match(target: str) -> str:
        _t = (target or "").strip()
        if not _t:
            return ""
        # 显式值带平台前缀 → 精确命中同平台仓；未命中即返回空（交给原主仓/
        # 排序兜底），不再退到裸名比较——否则同名仓在另一平台时会挂错主仓。
        if ":" in _t:
            for k in keys:
                if k == _t:
                    return k
            return ""
        for k in keys:
            if bare_matches(k, from_repo_key(_t)) or from_repo_key(k) == from_repo_key(_t):
                return k
        return ""

    _primary = _match(primary_repo_key) or _match(old_primary_repo_key)
    if not _primary:
        _primary = sorted(keys, key=lambda k: from_repo_key(k))[0]
    return [_primary, *[k for k in keys if k != _primary]]


def _repo_credential_snapshot(repo_key: str) -> "tuple[str, bool]":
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
    except Exception as e:
        log.warning(f"settings: repo credential snapshot failed ({repo_key}): "
                    f"{type(e).__name__}")
    return _status, _has


def _repo_credential_health(repo_key: str, bot_token_status: "str | None" = None,
                            has_credential: "bool | None" = None) -> dict:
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
        except Exception:
            _exp = ""
    return repo_credential_health(
        _exp, marked_expired=((_status or "") == "expired"),
        marked_denied=((_status or "") == "denied"), has_credential=_has)


def _resolve_cred_org_id(scope: str, repo_keys, current_org_id="") -> str:
    """凭据归属组织 resolver：创建 / 切 scope / 改绑定共用，杜绝入口间 org 口径漂移。

    - repo scope：取绑定主仓所属组织（``get_org_id_by_repo_key`` 权威单一来源）；
      个人空间与未归属仓库同为 ``''`` 哨兵——即使当前视图是个人组织，也以仓库
      实际归属为准，不再一律写 ``''``。
    - user/global：保留当前组织语义——个人组织归 ``''``，团队组织直存 org_id。

    该值只作兼容/展示（默认仓所属组织），不参与授权——绑定集合可跨项目/跨组织，
    授权只看 `_assert_caller_owns_repos` 的可见与托管校验（Spec v3）。
    """
    if scope == "repo":
        _keys = list(repo_keys or ())
        if not _keys:
            return ""
        from src.domains.mgmt.user.org_db import get_org_id_by_repo_key
        return _org_key(get_org_id_by_repo_key(_keys[0]))
    _cur = str(current_org_id or "").strip()
    if not _cur:
        return ""
    from src.domains.mgmt.user.org_db import is_org_personal
    return "" if is_org_personal(_cur) else _cur


def _assert_caller_owns_repos(user: dict, repo_keys) -> None:
    """授权边界：绑定仓库必须都在调用方可见仓库集合内，且已托管（managed_repos）。

    可见集合与「用户能否打开该仓库」同口径：user_repos 有行即可（get_managed_repos
    的 LEFT JOIN 只要求行存在，is_join 与否不影响侧边栏可见性）；仓库可跨项目/
    跨组织，校验只看可见与托管（Spec v3：org_id 不是授权来源）。403 只保留
    「调用方对该仓无权限」与「仓库不在 managed_repos」两条。三入口（创建/切换
    scope/全量替换）共用本函数；托管判定一次批量查询，不按仓逐个往返。
    """
    from src.kernel.repo_key import bare_matches
    from src.domains.mgmt.public import managed_repo_keys_lookup

    username = (user.get("username") or "").strip()
    visible_bare: list[str] = []
    if str(user.get("id") or "").strip():
        try:
            from src.domains.mgmt.user import db as user_db
            visible_bare = [from_repo_key(r["repo_key"]) for r in (user_db.get_user_repos(user["id"]) or [])]
        except Exception as _e_vis:
            log.warning(f"_assert_caller_owns_repos: resolve visible repos failed user={username or user.get('id')}: {_e_vis}")
            visible_bare = []
    _keys = list(repo_keys or ())
    for rk in _keys:
        if not any(bare_matches(rk, vb) for vb in visible_bare):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": f"无权绑定仓库: {from_repo_key(rk)}"})
    if not _keys:
        return
    _managed = managed_repo_keys_lookup(_keys)
    if _managed is None:
        log.warning("_assert_caller_owns_repos: managed repo batch lookup failed; deny bindings")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "managed_repo_lookup_failed",
            "message": "仓库托管状态查询失败，请稍后重试。"})
    _managed_lower = {str(k or "").strip().lower() for k in _managed}
    for rk in _keys:
        if str(rk or "").strip().lower() not in _managed_lower:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": f"仓库不在托管范围: {from_repo_key(rk)}"})

def _get_credential_read(*args, **kwargs):
    fn = user_db.get_credential
    try:
        return fn(*args, read_only=True, **kwargs)
    except TypeError:
        return fn(*args, **kwargs)


@router.get("/credentials", operation_id="settings_credentials_get", summary="Get third-party credential status", description="Returns the status of third-party credentials (VCS platform PATs from the platform-card catalog, plus huawei-cloud/codearts) for the current user. Credential secrets (AK/SK/tokens) are never returned in plaintext; only existence flags are exposed.")
def get_credentials(user: dict = Depends(require_no_session_token), repo_key: str = ""):
    from src.api.authz_pep_guard import guard_scope
    guard_scope(user, "self.credential.read", "self")

    from src.api.deps import get_user_token_for
    from src.domains.runtime.public import list_vcs_platforms as _lvcs
    _vcs_platform_list = list(_lvcs())
    from src.domains.runtime.public import module_for as _vcs_module_for

    def _legacy_dedicated_pat(p: str) -> str:
        try:
            if getattr(_vcs_module_for(p), "SETTINGS_TOKEN_FIELD_SUFFIX", "") == "token":
                _cfg = _get_credential_read(user["id"], p, kind="pat") or {}
                return str(_cfg.get("token") or "")
        except Exception:
            pass
        return ""

    def _pat_state(p: str) -> dict:
        _diag: dict = {}
        _cfg = {}
        try:
            _cfg = _get_credential_read(user["id"], p, kind="pat", diagnostics=_diag) or {}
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
            from src.domains.mgmt.user.credential_expiry import CredentialExpiry
            _exp = str(_cfg.get("expires_at") or "")
            if _exp:
                out.update(CredentialExpiry.parse(_exp).as_payload())
        if _diag.get("credential_error"):
            out["exists"] = False
            out["broken"] = _diag["credential_error"]
        return out

    hw_cred = _get_credential_read(user["id"], "huawei_cloud") or {}
    codearts_cred = _get_credential_read(user["id"], "codearts") or {}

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
        **{
            f"{_p}_pat": _pat_public_payload(st)
            for _p, st in _pat_states.items()
        },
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

def _pat_public_payload(st: dict) -> dict:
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


_REVEAL_WINDOW_SECONDS = 600

_REVEAL_MAX_PER_WINDOW = 10

def _count_reveals_in_window(user_id: str) -> int:
    try:
        from src.kernel.session_manager import db as _sdb, db_lock as _sdl
        since = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=_REVEAL_WINDOW_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
        with _sdl:
            c = _sdb.cursor()
            c.execute(
                "SELECT COUNT(*) FROM grape_t_credential_reveal_log WHERE user_id=? AND created_at>=?",
                (user_id, since))
            return c.fetchone()[0] or 0
    except Exception:
        return 0

def _record_reveal(user_id: str, provider: str, field: str, ip: str):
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
    provider: str = "huawei_cloud"
    field: str = "ak"
    password: str = ""

@router.post("/credentials/reveal", operation_id="settings_credentials_reveal", summary="Reveal a third-party credential plaintext once", description="Returns the plaintext value of one credential field once, after the user re-enters their Grape password. The response carries Cache-Control: no-store and a successful reveal is written to the audit log (provider/field only, never the secret). Repeated reveals within a short window are rate-limited (429).")
@audited
def reveal_credential(body: CredentialRevealBody, user: dict = Depends(require_no_session_token),
                      request: Request = None, response: Response = None):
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

    if _count_reveals_in_window(user["id"]) >= _REVEAL_MAX_PER_WINDOW:
        log.warning(f"credential reveal high-frequency: user={user['id']} provider={provider} field={field} "
                    f"ip={request.client.host if request and request.client else ''}")
        raise HTTPException(status_code=429, detail={
            "code": 429,
            "message": "明文取回过于频繁，请稍后再试",
        })

    cred = user_db.get_credential(user["id"], provider) or {}
    value = cred.get(field) or ""
    if not value:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "该凭据未配置"})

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
    platform_tokens: dict = {}
    repo_key: str = ""

_PLACEHOLDER_VALUES = {
    "AK-demo-access-key-xxxx", "SK-demo-secret-key-xxxx", "ghp_devopsbot_xxxxxxxxxxxxxxxxxxxx",
}

def _is_placeholder(value: str) -> bool:
    v = (value or "").strip()
    if not v:
        return False
    if v in _PLACEHOLDER_VALUES:
        return True
    if v.startswith(("AK-demo-", "SK-demo-", "ghp_devopsbot_")):
        return True
    return "xxxx" in v.lower()


_GITHUB_WORKFLOW_SCOPE = "workflow"

_SCOPES_UNPROBED = object()


def _github_scopes_from_headers(headers) -> "set[str] | None":
    try:
        from src.domains.mgmt.user.repo_manager import parse_x_oauth_scopes
        return parse_x_oauth_scopes(headers)
    except Exception:
        return None


def _apply_github_scope_probe(token: str, pat_cfg: dict,
                              scopes=_SCOPES_UNPROBED) -> tuple[list[str] | None, str | None]:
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
    explicit = body.model_dump(exclude_unset=True)
    _scope_warnings: list[str] = []
    _missing_scopes: dict[str, list[str]] = {}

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

    from src.api.authz_pep_guard import guard_scope
    guard_scope(user, "self.credential.write", "self")

    def _apply_ak_sk(provider: str, ak_field: str, sk_field: str):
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

    if "github_token" in explicit:
        _gh_tok = (explicit["github_token"] or "").strip()
        if _gh_tok and not _is_placeholder(_gh_tok):
            try:
                import requests as _req
                _resp = _req.get("https://api.github.com/user",
                                 headers={"Authorization": f"Bearer {_gh_tok}", "Accept": "application/vnd.github+json"},
                                 timeout=10)
                if _resp.status_code == 200:
                    _gh_user = _resp.json()
                    gh_id = str(_gh_user.get("id", ""))
                    gh_login = _gh_user.get("login", "")
                    from src.domains.mgmt.user.db import set_credential as _sc
                    _gh_cfg = {"token": _gh_tok, "login": gh_login}
                    _miss, _warn = _apply_github_scope_probe(
                        _gh_tok, _gh_cfg,
                        scopes=_github_scopes_from_headers(_resp.headers))
                    if _miss:
                        _missing_scopes["github"] = _miss
                    if _warn:
                        _scope_warnings.append(_warn)
                    if not _sc(user["id"], "github", _gh_cfg, kind="pat"):
                        raise HTTPException(status_code=500, detail={"code": 500, "message": "凭据保存失败"})
                    log.info(f"GitHub token saved for user={user['username']}, github_login={gh_login}")
                    try:
                        from src.kernel.session_manager import db as _um_db, db_lock as _um_dl
                        with _um_dl:
                            _um_c = _um_db.cursor()
                            _um_c.execute(
                                "INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (?)",
                                (user["id"],)
                            )
                            _um_c.execute(
                                "UPDATE unified_user_mapping SET updated_at=datetime('now') WHERE user_id=?",
                                (user["id"],)
                            )
                            _um_db.commit()
                        log.info(f"unified_user_mapping synced: user_id={user['id']}, github_login={gh_login}")
                    except Exception as _um_e:
                        log.warning(f"update_credentials: sync unified_user_mapping (github) failed: {_um_e}")
                elif _resp.status_code == 401:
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
            _cascade_pat_clear(user, "github")

    if "gitcode_token" in explicit:
        _gc_tok = (explicit["gitcode_token"] or "").strip()
        if _gc_tok and not _is_placeholder(_gc_tok):
            try:
                import requests as _req
                _resp = _req.get("https://gitcode.com/api/v5/user",
                                 params={"access_token": _gc_tok},
                                 timeout=10)
                if _resp.status_code == 200:
                    _gc_user = _resp.json()
                    gc_id = str(_gc_user.get("id", ""))
                    gc_login = _gc_user.get("login", "")
                    from src.domains.mgmt.user.db import set_credential as _sc
                    if not _sc(user["id"], "gitcode", {"token": _gc_tok, "login": gc_login}, kind="pat"):
                        raise HTTPException(status_code=500, detail={"code": 500, "message": "凭据保存失败"})
                    log.info(f"GitCode token saved for user={user['username']}, gitcode_login={gc_login}")
                    try:
                        from src.domains.runtime.public import set_gitcode_nickname
                        set_gitcode_nickname(user["id"], _gc_user.get("name", ""))
                        log.info(f"unified_user_mapping synced: user_id={user['id']}, gitcode_user={gc_login}")
                    except Exception as _um_e:
                        log.warning(f"update_credentials: sync unified_user_mapping failed: {_um_e}")
                elif _resp.status_code == 401:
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
            _cascade_pat_clear(user, "gitcode")

    _platform_tokens = explicit.get("platform_tokens") or {}
    if _platform_tokens:
        from src.domains.runtime.public import list_vcs_platforms
        _known_platforms = set(list_vcs_platforms())
        from src.domains.mgmt.user.db import set_credential
        for _p, _raw_tok in (_platform_tokens.items() if isinstance(_platform_tokens, dict) else []):
            _p = str(_p or "").strip()
            _wf_declared = False
            _wf_write = False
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
                _pat_cfg = {"token": _tok, "login": _ext_login}
                if _user_expires_at:
                    _pat_cfg["expires_at"] = _user_expires_at
                    _pat_cfg["expires_source"] = _user_expires_source or "manual"
                try:
                    _exp_meta = _provider.token_expiry(_tok) or {}
                except Exception:
                    _exp_meta = {}
                if _exp_meta.get("expires_at") and not _user_expires_at:
                    _pat_cfg["expires_at"] = str(_exp_meta["expires_at"])
                    _pat_cfg["expires_source"] = "oauth"
                if _wf_declared:
                    _pat_cfg["workflows_write"] = _wf_write
                if _p == "github":
                    _miss, _warn = _apply_github_scope_probe(
                        _tok, _pat_cfg, scopes=_github_scopes_from_headers(_verify_headers))
                    if _miss:
                        _missing_scopes["github"] = _miss
                    if _warn:
                        _scope_warnings.append(_warn)
                if not set_credential(user["id"], _p, _pat_cfg, kind="pat"):
                    raise HTTPException(status_code=500, detail={
                        "code": 500, "message": "凭据保存失败"})
                log.info(f"platform_tokens: {_p} PAT bound for user={user['id']} login={_ext_login}")
            elif not _tok:
                set_credential(user["id"], _p, {}, kind="pat")
                _cascade_pat_clear(user, _p)

    if any(k.endswith(("_token", "_pat")) for k in explicit) or explicit.get("platform_tokens"):

        try:
            from src.domains.mgmt.user import db as _user_db
            _user_db.invalidate_user_repos(user["id"])
        except Exception as e:
            log.warning(f"update_credentials: clear user_repos failed: {e}")

    try:
        from src.domains.runtime.public import list_vcs_platforms as _lvp
        _probe_platforms = _lvp()
    except Exception:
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
                    pass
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

    from src.domains.mgmt.auth.grape_account_db import get_user_identities
    remaining = [i["provider"] for i in get_user_identities(user["id"])]
    _resp_body = {"message": "凭据已更新", "bindings": remaining}
    if _scope_warnings:
        _resp_body["scope_warnings"] = _scope_warnings
    if _missing_scopes:
        _resp_body["missing_scopes"] = _missing_scopes
    return _resp_body

DEFAULT_API_KEY_TTL_DAYS = 90


class CreateApiKeyGrant(BaseModel):
    org_id: str
    scope: str
    capabilities: list[str] = []


class CreateApiKeyBody(BaseModel):
    name: str = ""
    valid_until: str = ""
    grants: list[CreateApiKeyGrant] = []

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


def _normalize_create_grants(user: dict, grants: list[CreateApiKeyGrant]) -> list[dict]:
    from src.api import authz_local

    uid = str(user.get("id") or "")
    requested: dict[tuple[str, str], list[str]] = {}
    for grant in grants or []:
        org_id = str(grant.org_id or "").strip()
        scope = str(grant.scope or "").strip()
        if not org_id or not scope.startswith(f"org:{org_id}"):
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "API_KEY_GRANT_SCOPE_INVALID",
                "message": "scope 与 org_id 不匹配",
            })
        bucket = requested.setdefault((org_id, scope), [])
        for raw in grant.capabilities or []:
            cap = str(raw or "").strip()
            if cap and cap not in bucket:
                bucket.append(cap)
    result: list[dict] = []
    subject = f"grape:{uid}"
    for (org_id, scope), caps in requested.items():
        allowed = authz_local.effective_capabilities(subject=subject, scope=scope)
        permitted = [cap for cap in caps if cap in allowed]
        if permitted:
            result.append({"org_id": org_id, "scope": scope, "capabilities": permitted})
    return result


def _apply_create_grants(token_id: str, uid: str, grants: list[dict]) -> None:
    import hashlib
    from src.api import authz_local

    ref = f"key:{token_id}"
    for grant in grants:
        suffix = hashlib.sha1(grant["scope"].encode("utf-8")).hexdigest()[:10]
        code = f"key-{token_id}-{suffix}"
        authz_local.upsert_role(code, grant["org_id"], {"capabilities": grant["capabilities"]})
        authz_local.grant(subject=ref, bundle=code, scope=grant["scope"],
                          org_id=grant["org_id"], granted_by=uid)


@router.post("/api-keys", operation_id="settings_key_create", summary="Create API key", description="Generates a grape_-prefixed API key. Plaintext is returned exactly once; the DB stores the SHA-256 hash.")
@audited
def create_api_key(body: CreateApiKeyBody, user: dict = Depends(require_no_session_token)):
    from src.kernel.auth_sdk.auth_token import generate_api_token

    if body.grants and str(user.get("auth_type") or "") != "jwt":
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "API_KEY_MANAGEMENT_REQUIRES_JWT",
            "message": "API Key 权限只能由已登录用户本人配置",
        })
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
    normalized_grants = _normalize_create_grants(user, body.grants)
    result = generate_api_token(user["id"], name, valid_until=valid_until)
    if not result:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "生成 API Key 失败（同名 key 可能已存在）"})

    try:
        from src.domains.authz.service import upsert_subject
        upsert_subject(f"key:{result['id']}", kind="service",
                       accountable=str(user.get("id") or ""), origin="user")
        _apply_create_grants(result["id"], str(user.get("id") or ""), normalized_grants)
    except Exception as exc:
        log.exception(f"API key initial grants failed: id={result.get('id')} err={exc}")
        try:
            from src.kernel.auth_sdk.auth_token import revoke_api_token
            revoke_api_token(user["id"], result["id"])
        except Exception:
            log.warning(f"API key rollback revoke failed: id={result.get('id')}")
        raise HTTPException(status_code=500, detail={
            "code": 500, "error_code": "API_KEY_CREATE_GRANTS_FAILED",
            "message": "API Key 初始化授权失败，请重试",
        }) from exc

    log.info(f"API key created: user={user['username']} id={result['id']} name={name}")
    granted_scopes = [g["scope"] for g in normalized_grants]
    return {
        "id": result["id"],
        "key": result["token"],
        "name": name,
        "valid_until": valid_until,
        "subject_ref": f"key:{result['id']}",
        "permission_status": "granted" if normalized_grants else "ungranted",
        "grant_count": len(normalized_grants),
        "granted_scopes": granted_scopes,
        "message": "API Key 已生成，明文仅展示此次，请立即保存",
    }

@router.get("/api-keys", operation_id="settings_keys", summary="List API keys", description="Lists the current user's API keys without plaintext (name + status + timestamps only).")
def list_api_keys(user: dict = Depends(require_no_session_token)):
    from src.kernel.auth_sdk.auth_token import list_api_tokens, API_KEY_PREFIX, api_key_expired

    tokens = list_api_tokens(user["id"])
    by_ref: dict[str, list[dict]] = {}
    refs = [f"key:{t['id']}" for t in tokens]
    if refs:
        try:
            from src.api import authz_local
            for b in authz_local.list_bindings_for_subjects(refs):
                if (b.get("status") or "") == "active":
                    by_ref.setdefault(str(b.get("subject_ref") or ""), []).append(b)
        except Exception as exc:
            log.warning(f"api key grant status lookup failed: err={exc}")
    items = []
    for t in tokens:
        valid_until = t.get("valid_until") or None
        status = "permanent" if not valid_until else ("expired" if api_key_expired(valid_until) else "active")
        active = by_ref.get(f"key:{t['id']}", [])
        grant_count = len(active)
        granted_scopes = sorted({str(b.get("scope_ref") or "") for b in active if b.get("scope_ref")})
        raw_last_used = t.get("last_used_at")
        if raw_last_used is not None:
            raw_last_used_str = str(raw_last_used).strip()
            if re.fullmatch(r"-?[0-9]+", raw_last_used_str) and int(raw_last_used_str) <= 0:
                raw_last_used = None
        items.append({
            "id": t["id"],
            "name": t["name"],
            "prefix": API_KEY_PREFIX + "••••",
            "created_at": normalize_event_time(t.get("created_at")),
            "last_used_at": normalize_event_time(raw_last_used) if raw_last_used else None,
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
            from src.kernel.domain_read import runtime_lib as _rt_lib_imf
            _imf = _rt_lib_imf(foreign_only=True)
            if _imf is not None:
                row = _imf.read_one("repo_im_flags_latest", ())
            else:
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
            _rt.exec_any("repo_im_set_notifications", (_ai, _nt))
        except Exception as _e_np:
            log.warning(f"update_notifications: repo_im flags write failed: {_e_np}")
    return {"message": "通知偏好已更新", "prefs": body.model_dump()}

def _credential_state_fields(repo_key: str) -> dict:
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
    from src.domains.mgmt.user.host_status import (
        apply_credential_health as _apply_host_health,
        compose as _compose_host_status,
    )
    _health_val = ""
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_bulk
        _health_val = (push_credential_health_bulk([repo_key]).get(repo_key) or {}
                       ).get("push_credential_health") or ""
    except Exception as _he:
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
    from src.domains.mgmt.repo_hosting import ensure_repo_hosted
    ensure_repo_hosted(owner, repo)
    from src.kernel.token_resolver import TokenResolver
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    from src.kernel.repo_key import to_repo_key
    _rk = _resolve_repo_key(f"{owner}/{repo}", provider=provider)
    _provider = create_provider_from_repo_key(_rk)
    _resolve_result = TokenResolver(_provider).resolve(_rk)
    bot_token = _resolve_result.token
    _resolved_level = _resolve_result.level
    from src.domains.mgmt.user.repo_manager import resolve_bot_username as _rbu_settings
    bot_username = _rbu_settings(_provider.provider_name) or ""
    target_key = _resolve_repo_key(f"{owner}/{repo}")
    repos = user_db.get_managed_repos(user["id"])
    for r in repos:
        if _resolve_repo_key(f'{r.get("repo_owner", "")}/{r.get("repo_name", "")}') == target_key:
            bot_username = r.get("bot_username", "") or bot_username
            break

    _bot_token_status, _has_repo_bot_token = _repo_credential_snapshot(_rk)
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
        _push_health = push_credential_health_for_repo(_rk)
    except Exception as _phe:
        log.warning(f"settings: push credential health failed ({_rk}): {_phe}")
        _push_health = {}

    return {
        "devops_bot_token_exists": bool(bot_token),
        "has_repo_bot_token": _has_repo_bot_token,
        "resolved_token_level": _resolved_level,
        "bot_token_status": _bot_token_status,
        "credential_health": _repo_credential_health(
            _rk, bot_token_status=_bot_token_status,
            has_credential=_has_repo_bot_token),
        "webhook_url": user_db.get_webhook_url() or "",
        "bot_username": bot_username,
        **_credential_state_fields(_rk),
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
    from src.domains.mgmt.user.db import update_managed_repo_bot_token, update_managed_repo_bot_username
    from src.kernel.config import log as _log
    repo_key = _resolve_repo_key(f"{owner}/{repo}", provider=provider)
    from src.api.deps import check_repo_write_access as _check_repo_write
    _check_repo_write(user, repo_key, "repo.settings.write")
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
    _is_authorized = False
    if user.get("role", "") == "admin":
        _is_authorized = True
    else:
        try:
            with _sm_dl:
                _c = _sm_db.cursor()
                _c.execute("SELECT host_user_id FROM managed_repos WHERE repo_key=? AND host_user_id=?",
                           (repo_key, user["id"]))
                if _c.fetchone():
                    _is_authorized = True
                else:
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
            pass

    _wf_warnings: list[str] = []
    _verified_login = ""
    _verified = False
    if body.bot_token and not _is_placeholder(body.bot_token):
        token = body.bot_token.strip()
        from src.domains.mgmt.vcs import create_provider_from_repo_key
        _vcs_provider = create_provider_from_repo_key(repo_key)
        _bot_headers: dict = {}
        try:
            _verify = getattr(_vcs_provider, "verify_token_with_headers", None)
            if callable(_verify):
                _info, _bot_headers = _verify(token)
            else:
                _info = _vcs_provider.verify_token(token)
            _verified_login = str((_info or {}).get("login") or "").strip()
            _verified = True
        except Exception as _ve:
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
        _assert_bot_username_free((body.bot_username or _verified_login or "").strip())
        _result = update_managed_repo_bot_token(repo_key, token)
        if not _result.get("ok"):
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "REPO_NOT_FOUND",
                "message": "仓库不存在或写入失败"
            })
        if _verified_login and not body.bot_username:
            body.bot_username = _verified_login
            _log.info(f"settings: bot username auto-filled from token owner: {_verified_login}")
        _log.info(f"settings: bot token updated for {repo_key} by user {user.get('id')}")
        if _wf_cap is not None:
            try:
                from datetime import datetime, timezone
                from src.domains.insight.public import upsert_repo_credential_value as _rc_upsert
                _rc_upsert(repo_key, "workflows_write", "true" if _wf_cap else "false",
                           datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
                from src.domains.mgmt.auth.audit import log_audit as _log_audit
                _log_audit("repo_workflows_capability_set",
                           user_id=str((user or {}).get("id") or ""),
                           operator_id=str((user or {}).get("id") or ""),
                           detail={"repo_key": repo_key, "cred_type": "workflows_write",
                                   "capability": bool(_wf_cap), "source": "settings_gitcode_repo"})
            except Exception as _wfe:
                _log.warning(f"settings: persist workflows_write failed: {_wfe}")
        try:
            _exp_meta = _vcs_provider.token_expiry(token) or {}
        except Exception:
            _exp_meta = {}
        _exp_at = str(_exp_meta.get("expires_at") or "")
        if _exp_at:
            try:
                from datetime import datetime, timezone
                from src.domains.insight.public import upsert_repo_credential_value as _rc_upsert
                _rc_upsert(repo_key, "expires_at", _exp_at,
                           datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
            except Exception as _exp_e:
                _log.warning(f"settings: persist expires_at failed: {_exp_e}")
    else:
        _result = {"ok": True, "warning": "", "related_repos": []}
    if body.bot_username:
        if not (body.bot_token and not _is_placeholder(body.bot_token)):
            _assert_bot_username_free(body.bot_username.strip())
        update_managed_repo_bot_username(repo_key, body.bot_username)
    _response: dict = {"message": "GitCode Repo 配置已更新"}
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

RTRange = Literal["", "all", "repo", "user"]

@router.get("/agent-runtimes", operation_id="settings_agent_runtimes", summary="List agent runtimes", description="Lists agent executors from DB with derived health and unique instance_name. Visibility: global + personal (owner=current user) + repo-level of repos the user belongs to. Supports pagination via page/page_size query params. Issue #277: repo param filters repo-scoped engines to only the current repo. Issue #472: q/type/scene/tag params apply search/filters server-side over the full visible set (not just the current page) and the response carries health_stats (total + health distribution over the whole filtered result) so the stats bar reflects the overall search result, decoupled from pagination. Issue #473: range param narrows the viewing scope - empty/all (default, full visibility), repo (repo scope only), user (current user's user-scope + own local engines); invalid range values are rejected with 422. Issue #8165: scope param accepts empty/all (all visible rows), local, global, repo, user; unknown scope values are rejected with 422; the response carries coverage stats (visible_total, matched_total, filtered_out and per-scope hit counts) so callers can verify no rows were silently dropped.")
def get_agent_runtimes(user: dict = Depends(require_org_member_or_platform_admin), page: int = 1, page_size: int = 0,
                       scope: str = "", repo: str = "", range: RTRange = "",
                       q: str = "", type: str = "", scene: str = "", tag: str = "",
                       include_archived: int = 0):
    return _get_agent_runtimes_impl(
        user, page=page, page_size=page_size, scope=scope, repo=repo, range=range,
        q=q, type=type, scene=scene, tag=tag, include_archived=include_archived)


def _get_agent_runtimes_impl(user: dict, page: int = 1, page_size: int = 0,
                             scope: str = "", repo: str = "", range: RTRange = "",
                             q: str = "", type: str = "", scene: str = "", tag: str = "",
                             include_archived: int = 0,
                             include_devices: bool = True, only_id: int | None = None):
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
    from src.domains.runtime import public as _rt_pub
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine import stale_uid as _stale_uid
    _stale_reps_cache: dict = {}

    def _stale_reps_for(cid: int) -> list:
        if cid not in _stale_reps_cache:
            try:
                _stale_reps_cache[cid] = _stale_uid.reports_for_credential(cid)
            except Exception:
                _stale_reps_cache[cid] = []
        return _stale_reps_cache[cid]

    uid = str(user.get("id") or "")
    uname = user.get("username") or ""
    _range_filter = _normalize_rt_range(range)
    _scope_filter = _normalize_rt_scope(scope)
    user_repos = {r["full_name"] for r in (user_db.get_user_repos(uid) if uid else []) if r.get("is_join")}

    _tag_perm_org_role: dict = {}

    def _cred_org_role(org_id: str) -> str:
        return resolve_user_org_role(user, org_id, _tag_perm_org_role)

    _org_personal_cache: dict = {}

    def _org_is_personal(org_id: str) -> bool:
        if org_id not in _org_personal_cache:
            from src.domains.mgmt.user.org_db import is_org_personal
            try:
                _org_personal_cache[org_id] = bool(is_org_personal(org_id))
            except Exception as _e_org:
                log.warning(f"settings: is_org_personal({org_id}) failed: {_e_org}")
                _org_personal_cache[org_id] = False
        return _org_personal_cache[org_id]

    # 获取全部有效用户名，用于判断已删除用户的本地引擎
    valid_users = set()
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT username FROM grape_accounts")
            valid_users = {r[0] for r in c.fetchall()}
        except Exception:
            pass

    cred_map = _build_cred_map(db, db_lock, include_owner=uname)
    _visible_credential = _make_visible_credential_fn(uname, user_repos, repo_filter=repo)

    cached = _hide_local_engine_runtimes(user_db.get_agent_runtimes(scope=None))
    for _rt in cached:
        _rt_last = _rt.get("last_seen_at")
        _rt["last_seen_at"] = normalize_event_time(_rt_last) if _rt_last else _rt_last
        _rt_upd = _rt.get("updated_at")
        _rt["updated_at"] = normalize_event_time(_rt_upd) if _rt_upd else _rt_upd
    _org_id = user.get("org_id", "")
    _is_personal_org = False
    if _org_id:
        _is_personal_org = _org_is_personal(_org_id)
    _filter_org_id = "" if _is_personal_org else _org_id
    _org_self_key = _org_key(_org_id)
    _org_filter_key = _org_key(_filter_org_id)

    def _org_visible(org_id, cscope: str, cowner_name: str) -> bool:
        """组织隔离判定：引擎列表与吊销墓碑待办共用同一口径。

        非个人组织严格 org 隔离（repo scope 例外，由仓库成员判定收敛）；个人组织下
        自己名下的 user scope 不受凭据 org 绑定约束，其它个人组织的行仍可见，其它
        非个人组织的行不可见。
        """
        _k = _org_key(org_id)
        if _filter_org_id:
            return not _k or _k == _org_filter_key or cscope == "repo"
        if _is_personal_org and _k and _k != _org_self_key:
            if cscope == "user" and cowner_name == uname:
                return True
            return _org_is_personal(_k)
        return True
    now = __import__("time").time()
    from src.domains.runtime.public import to_display as _to_display
    from src.domains.runtime.engine.instances import (
        canonical_engine_exact as _canon_seg,
        canonical_engine_of_runtime as _canon_of_runtime,
    )
    from src.domains.runtime.engine.descriptor import get_registry as _engine_reg
    _sb_engine_names = _engine_reg().sandbox_engine_names()
    try:
        from src.kernel.worker_package import (
            published_worker_version as _published_worker_version,
            normalize_worker_version as _norm_worker_version,
        )
        _latest_wv = _published_worker_version()
    except Exception:
        _norm_worker_version = None
        _latest_wv = ""
    from src.domains.runtime.engine.broadcast_policy import (
        broadcast_enabled_value, broadcast_member_admissible,
    )
    visible_runtimes = []
    archived_total = 0
    for rt in cached:
        if only_id is not None and rt.get("id") != only_id:
            continue
        _cred_early = cred_map.get(rt.get("credential_id") or 0) or {}
        if not _org_visible(rt.get("org_id"), _cred_early.get("scope") or "",
                            _cred_early.get("owner_name") or ""):
            continue
        rt["health"] = _runtime_health(rt, now)
        _raw_broadcast = rt.get("broadcast_enabled", 1)
        _b_ok, _b_reason = broadcast_member_admissible(
            runtime_id=rt.get("id"), name=rt.get("name") or "",
            broadcast_enabled=_raw_broadcast)
        rt["broadcast_enabled"] = 1 if broadcast_enabled_value(_raw_broadcast) else 0
        rt["broadcast_admissible"] = _b_ok
        rt["broadcast_disabled"] = not _b_ok
        rt["broadcast_disabled_reason"] = _b_reason
        cid = rt.get("credential_id") or 0
        cred = cred_map.get(cid) or {"name": "", "device_name": "", "scope": "global",
                                     "owner_name": "", "owner_id": "", "last_ip": ""}
        if not _visible_credential(cid, cred["scope"], cred["owner_name"], cred["owner_id"], from_repo_key(cred.get("repo_key", "")), cred.get("repo_keys") or ()):
            continue
        _cred_org = str(cred.get("org_id") or "")
        rt["can_edit_tags"] = user_can_edit_runtime_tags(
            user, cid, owner_name=str(cred.get("owner_name") or ""),
            org_id=_cred_org, org_role=_cred_org_role(_cred_org))
        if cid == 0:
            if not rt.get("installed"):
                continue
            rt_owner = (rt.get("owner_id") or "").strip()
            if rt_owner and rt_owner not in valid_users:
                log.info(f"agent-runtimes: skipping local engine '{rt['name']}' owned by deleted user '{rt_owner}'")
                continue
        if cred.get("status") == "revoked" and not (cred.get("credential_rejected_at") or "").strip():
            continue
        if cid > 0 and (not cred_map.get(cid)
                        or cred.get("status") not in ("active", "revoked")):
            continue
        if not include_archived and rt.get("detached_from_scenes_at"):
            archived_total += 1
            continue
        rt["credential_name"] = cred.get("name") or ""
        rt["device_name"] = cred.get("device_name") or (
            (rt.get("host_name") or "") if cid == 0 else "")
        if cid == 0 and not rt["credential_name"]:
            rt["credential_name"] = rt.get("host_name") or ""
        rt["instance_name"] = instance_name(rt["name"], cred["device_name"], cid)
        rt["worker_name"] = cred["name"]
        # AIShell 显示名（2026-10-13）：display_name 在此经 to_display 生效；name 只在本段
        # 暂存展示形，供下方沙箱平台段读取复合名 platform（那里仍按原始冒号分段），最终
        # name 由 canonical 归一覆盖——前端读 rt.name 得到的是 canonical 引擎键。
        _rt_name_raw = rt.get("name") or ""
        rt["display_name"] = _to_display(rt.get("display_name") or _rt_name_raw)
        rt["name"] = _to_display(_rt_name_raw)
        rt["worker_ip"] = cred["last_ip"]
        if cid == 0:
            rt["owner"] = cred["owner_name"]
            rt["scope"] = rt.get("scope", cred["scope"]) or "global"
            _hn = rt.get("host_name") or ""
            if _hn:
                rt["worker_name"] = _hn
                rt["worker_ip"] = "127.0.0.1"
        else:
            rt["owner"] = cred["owner_name"]
            rt["scope"] = cred["scope"]          # 引擎 scope 随 worker（凭据）一致
            rt["repo_key"] = cred.get("repo_key", "")
        rt["is_local"] = (cid == 0)          # 本机直连（credential_id=0，恒 direct），前端分组/标签用
        rt["spec"] = cred.get("spec") or ""
        rt["credential_rejected_at"] = cred.get("credential_rejected_at") or ""
        rt["credential_reject_reason"] = cred.get("credential_reject_reason") or ""
        rt["credential_state_reset_at"] = cred.get("credential_state_reset_at") or ""
        rt["engine_uid_stale_reports"] = _stale_reps_for(cid)
        rt["engine_uid_status"] = ("stale" if any(
            rt.get("id") in (rep.get("runtime_ids") or [])
            for rep in rt["engine_uid_stale_reports"]) else "matched")
        rt["spawn_fail_degraded"] = bool(rt.get("spawn_fail_degraded_at"))
        rt["detached_from_scenes"] = bool(rt.get("detached_from_scenes_at"))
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
        _name_engine = _canon_seg(_name_parts[0]) or _name_parts[0].strip().lower()
        if _name_parts and _name_engine in _sb_engine_names:
            if len(_name_parts) >= 4:
                _name_platform = _name_parts[2]
            elif len(_name_parts) == 3:
                _name_platform = _name_parts[1]
        if (_sb_cred.get("cred_type") or "worker") == "sandbox" or _ri_platform or _name_platform:
            rt["is_sandbox"] = True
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
        try:
            _worker_wv = rt.get("worker_version", "")
            if _norm_worker_version is not None and _latest_wv and _worker_wv:
                rt["worker_version_stale"] = (
                    _norm_worker_version(_latest_wv) != _norm_worker_version(_worker_wv))
            else:
                rt["worker_version_stale"] = False
        except Exception:
            rt["worker_version_stale"] = False
        # Issue #7041：出口归一（读时兜底，不回写库）——以 engines meta 的
        # canonical/aliases 为唯一真值源，不用前缀推断、不看 page_type。
        # 未命中时 engine 置空、name 保留原值（fail-closed）；复合名的 uid/身份段
        # 只留在 instance_name/engine_uid，name 收敛为 canonical 引擎键。
        _rt_engine = _canon_of_runtime(_rt_name_raw, rt.get("runtime_info"))
        rt["engine"] = _rt_engine
        rt["name"] = _rt_engine or _rt_name_raw
        visible_runtimes.append(rt)

    # 健康分与标签批量附加：各一次 IN 查询，避免逐引擎进入全局锁
    _vis_ids = [int(rt.get("id") or 0) for rt in visible_runtimes if rt.get("id")]
    _health_map: dict = {}
    if _vis_ids:
        try:
            _health_map = _rt_pub.get_health_scores(_vis_ids) or {}
        except Exception as _e_hs:  # noqa: BLE001
            log.warning(f"settings: bulk health scores failed: {_e_hs}")
            _health_map = {}
    _cap_map: dict = {}
    if _vis_ids:
        try:
            _cap_map = _rt_pub.engine_cap_flags_batch(_vis_ids) or {}
        except Exception as _e_cf:  # noqa: BLE001
            log.warning(f"settings: bulk engine cap flags failed: {_e_cf}")
            _cap_map = {}
    for rt in visible_runtimes:
        _rid = int(rt.get("id") or 0)
        # Issue #498: 透出统一异常口径（health_abnormal/health_reason）与自愈留痕
        _hd = _health_map.get(_rid) if isinstance(_health_map, dict) else None
        if not isinstance(_hd, dict):
            try:
                from src.domains.runtime.public import get_health_score as _get_hs
                _hd = _get_hs(rt["id"])
            except Exception:
                _hd = None
        if isinstance(_hd, dict):
            rt["health_score"] = _hd.get("health_score")
            rt["health_total_tasks"] = _hd.get("total_tasks", 0)
            rt["health_failed_tasks"] = _hd.get("failed_tasks", 0)
            rt["health_failed_tasks_effective"] = _hd.get("failed_tasks_effective", 0)
            rt["health_consecutive_failures"] = _hd.get("consecutive_failures", 0)
            rt["health_heartbeat_alive"] = _hd.get("heartbeat_alive")
            rt["health_last_failure_at"] = _hd.get("last_failure_at", "")
            rt["health_abnormal"] = _hd.get("health_abnormal", False)
            rt["health_reason"] = _hd.get("health_reason", "")
        else:
            rt["health_score"] = None
        _rt_tags = _cap_map.get(_rid) if isinstance(_cap_map, dict) else None
        if isinstance(_rt_tags, list):
            rt["tags"] = [{"tag": t[0], "priority": t[1], "enabled": bool(t[2])}
                          for t in _rt_tags]
        else:
            rt["tags"] = []

    # 设备级视图（共享 helper，Issue #185 审查修复：消除重复代码）
    # org_id 过滤 cred_map 和 cached（与 runtime-devices 端点一致，防止闪现其他组织设备）
    # Issue #371：非个人组织严格隔离分支为 repo scope 增加豁免（与 #338 个人组织分支同口径），
    # repo scope 设备对仓库成员可见，可见性由 _visible_credential 的 repo_key in user_repos 收敛。
    devices = []
    if include_devices:
        _devices_cred_map = cred_map
        _devices_cached = cached
        if _filter_org_id:
            _devices_cred_map = {k: v for k, v in cred_map.items()
                                 if not _org_unassigned(v) and _org_key(v) == _org_filter_key
                                 or v.get("scope") == "repo"}
            _devices_cached = [rt for rt in cached if not _org_key(rt) or _org_key(rt) == _org_filter_key
                               or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
        elif _is_personal_org:
            _devices_cred_map = {k: v for k, v in cred_map.items()
                                 if _org_unassigned(v) or _org_key(v) == _org_self_key
                                 or v.get("scope") == "repo"
                                 or (v.get("scope") == "user" and (v.get("owner_name") or "") == uname)}
            _devices_cached = [rt for rt in cached if _org_key(rt) in ("", _org_self_key)
                               or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
        devices = _build_runtime_devices(db, db_lock, _devices_cred_map, _visible_credential,
                                         valid_users, _devices_cached, now,
                                         include_archived=bool(include_archived))

    _pre_scope_counts = _rt_scope_counts(
        _dedupe_runtime_rows(visible_runtimes, now), _rt_row_scope_key)

    if _range_filter:
        visible_runtimes = [rt for rt in visible_runtimes
                            if _rt_in_range(rt.get("scope") or "global", rt.get("owner") or "",
                                            bool(rt.get("is_local")), _range_filter, uname,
                                            local_owner=rt.get("owner_id") or "")]
        devices = [d for d in devices
                   if _rt_in_range(d.get("scope") or "global", d.get("owner") or "",
                                   (d.get("credential_id") or 0) == 0, _range_filter, uname,
                                   local_owner=d.get("local_owner_id") or "")]

    if _scope_filter:
        visible_runtimes = [rt for rt in visible_runtimes
                            if _rt_in_scope(rt.get("scope") or "global",
                                            bool(rt.get("is_local")), _scope_filter)]
        devices = [d for d in devices
                   if _rt_in_scope(d.get("scope") or "global",
                                   (d.get("credential_id") or 0) == 0, _scope_filter)]

    _avail_scopes = list(set(_rt_row_scope_key(rt) for rt in visible_runtimes))

    _avail_types = list(set(_engine_type_of(rt) for rt in visible_runtimes if _engine_type_of(rt)))
    _avail_scenes = sorted({s for rt in visible_runtimes for s in (rt.get("scene_tags") or []) if s})
    _rc_inv: dict = {}
    try:
        from src.domains.runtime import public as _rt_role_counts
        _rc_inv = _rt_role_counts.role_caps_inventory(
            [int(rt.get("id") or 0) for rt in visible_runtimes]) or {}
    except Exception as _rc_e:
        log.warning(f"settings: role_caps_inventory failed: {_rc_e.__class__.__name__}: {_rc_e}")
    for rt in visible_runtimes:
        _st = _rc_inv.get(int(rt.get("id") or 0)) or {}
        rt["roles_disabled"] = bool(_st.get("total")) and not bool(_st.get("enabled"))

    _avail_tags = sorted({t for rt in visible_runtimes for t in (rt.get("agent_tags") or []) if t})

    _q = (q or "").strip().lower()
    if _q:
        visible_runtimes = [rt for rt in visible_runtimes if _q in " ".join([
            str(rt.get("alias") or ""), str(rt.get("instance_name") or ""),
            str(rt.get("name") or ""), str(rt.get("worker_name") or ""),
            str(rt.get("owner") or ""), str(rt.get("host_name") or ""),
            " ".join(rt.get("agent_tags") or []),
            " ".join(rt.get("local_skills") or []),
        ]).lower()]

    facets = {
        "types": sorted({_engine_type_of(rt) for rt in visible_runtimes if _engine_type_of(rt)}),
        "scenes": sorted({s for rt in visible_runtimes for s in (rt.get("scene_tags") or []) if s}),
        "tags": sorted({t for rt in visible_runtimes for t in (rt.get("agent_tags") or []) if t}),
    }
    if type:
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

    visible_runtimes = _dedupe_runtime_rows(visible_runtimes, now)
    health_stats = _health_stats(visible_runtimes)
    coverage = _rt_coverage(_pre_scope_counts, visible_runtimes, _rt_row_scope_key,
                            _range_filter, _scope_filter)

    for rt in visible_runtimes:
        rt["page_type"] = _engine_type_of(rt)
    archive_policy = _archive_policy()
    total_runtimes = len(visible_runtimes)
    needs_reissue: list = []
    try:
        from src.domains.insight.public import runtime_credential_reissue_todos as _reissue
        for _td in _reissue():
            _td_cid = int(_td.get("credential_id") or 0)
            _td_scope = str(_td.get("scope") or "")
            if _td_cid <= 0:
                continue
            if not _org_visible(_td.get("org_id"), _td_scope, str(_td.get("owner_name") or "")):
                continue
            if not _visible_credential(_td_cid, _td_scope, str(_td.get("owner_name") or ""),
                                       str(_td.get("owner_id") or ""),
                                       from_repo_key(str(_td.get("repo_key") or ""))):
                continue
            needs_reissue.append(_td)
    except Exception as _re_e:
        log.debug(f"agent-runtimes reissue todos skipped: {_re_e}")
    if page_size and page_size > 0:
        _page = max(page, 1)
        _offset = (_page - 1) * page_size
        paged_runtimes = visible_runtimes[_offset:_offset + page_size]
        _attach_engine_models(paged_runtimes)
        return {"runtimes": paged_runtimes, "devices": devices,
                "total": total_runtimes, "page": _page, "page_size": page_size,
                "avail_scopes": _avail_scopes, "avail_types": _avail_types,
                "avail_scenes": _avail_scenes, "avail_tags": _avail_tags,
                "facets": facets, "health_stats": health_stats,
                "coverage": coverage,
                "dedupe_scope": "display_only", "display_only": True,
                "archive_policy": archive_policy, "archived_total": archived_total,
                "needs_reissue": needs_reissue}
    _attach_engine_models(visible_runtimes)
    return {"runtimes": visible_runtimes, "devices": devices, "total": total_runtimes,
            "avail_scopes": _avail_scopes, "avail_types": _avail_types,
            "avail_scenes": _avail_scenes, "avail_tags": _avail_tags,
            "facets": facets, "health_stats": health_stats,
            "coverage": coverage,
            "dedupe_scope": "display_only", "display_only": True,
            "archive_policy": archive_policy, "archived_total": archived_total,
            "needs_reissue": needs_reissue}

def _engine_type_of(rt: dict) -> str:
    from src.domains.runtime.engine.instances import page_type_of_instance
    return page_type_of_instance(
        (rt.get("instance_name") or rt.get("name") or ""))

_HEALTH_STAT_KEYS = ("online", "recently_lost", "offline", "about_to_gc")

def _health_stats(items: list) -> dict:
    counts = {k: 0 for k in _HEALTH_STAT_KEYS}
    for it in items:
        h = it.get("health") or it.get("status") or "offline"
        if h in counts:
            counts[h] += 1
    counts["total"] = len(items)
    return counts

def _runtime_health(rt: dict, now: float) -> str:
    from src.domains.runtime.public import derive_runtime_health, derive_local_runtime_health
    if rt.get("credential_id"):
        return derive_runtime_health(rt.get("status") or "offline", rt.get("last_seen_at"), now)
    if rt.get("installed") and rt.get("healthy"):
        return "online"
    return "offline"

_DEVICE_ONLINE_WINDOW = 60

def _device_health(cstatus: str, last_seen_at: str | None, now: float) -> str:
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
    import os as _os

    from src.kernel import domain_read as _dr
    if not _dr.switch_on("GRAPE_CREDENTIALS_VIA_LIB", "runtime"):
        return None
    try:
        from src.domains.runtime import public as _rt
        if not _rt.available():
            return None
        return _rt
    except Exception as _exc:
        log.warning(f"credentials via lib unavailable: {_exc}")
        return None


def _bare_repo_keys(keys) -> list:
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
    _rt_lib = _creds_via_lib()
    if _rt_lib is not None:
        try:
            from src.kernel.gsb.provider import get_service as _gs_cr
            rows = _gs_cr("runtime").list_credential_rows()
        except Exception as _ge_cr:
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
                rows = _rt.read_all_any("runtime_credentials_all")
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
        except Exception as _e_own:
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
    try:
        _reject_states = _rt.list_credential_reject_states()
    except Exception as _e_rej:
        log.warning(f"settings: list_credential_reject_states failed: "
                    f"{type(_e_rej).__name__}: {_e_rej}")
        _reject_states = {}
    for _cid_rej, _rec in cred_map.items():
        _rst = _reject_states.get(int(_cid_rej)) or {}
        _rec["credential_rejected_at"] = _rst.get("credential_rejected_at") or ""
        _rec["credential_reject_reason"] = _rst.get("credential_reject_reason") or ""
        _rec["credential_state_reset_at"] = _rst.get("credential_state_reset_at") or ""
    try:
        _bound_map = _rt.credential_repo_map(list(cred_map.keys()))
    except Exception as _e_bound:
        log.debug(f"settings: credential_repo_map failed, fallback to primary only: {_e_bound}")
        _bound_map = {}
    from src.kernel.repo_key import to_repo_key as _to_repo_key
    for _cid_k, _rec in cred_map.items():
        _keys = [_to_repo_key(str(k or "").strip()) for k in (_bound_map.get(int(_cid_k), []) or []) if str(k or "").strip()]
        if (_rec.get("scope") or "") == "repo":
            for _raw_k in (_rec.get("repo_key"), _rec.get("owner_id")):
                _k = _to_repo_key(str(_raw_k or "").strip())
                if _k and _k not in _keys:
                    _keys.append(_k)
        _rec["repo_keys"] = [k for i, k in enumerate(_keys) if k and k not in _keys[:i]]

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
    def _visible_credential(cid: int, cscope: str, cowner_name: str, cowner_id: str,
                            crepo_key: str = "", crepo_keys=()) -> bool:
        if not cid:
            return True
        if cscope == "global":
            return True
        if cscope == "user":
            return cowner_name == uname
        if cscope == "repo":
            _rk = from_repo_key(cowner_id) or from_repo_key(crepo_key)
            _crepo_set = {from_repo_key(k) for k in (crepo_keys or ()) if k}
            if _rk:
                _crepo_set.add(_rk)
            # repo_filter 非空（Issue #277 数据隔离）：仅允许当前仓库的设备/引擎。
            # 先要求调用方属于该仓库——只判断「仓库在绑定集合内」会让非成员凭一个
            # repo 参数看到绑定到该仓的凭据/引擎（越权，Issue #6713 P0-3）。
            if repo_filter:
                if repo_filter not in _crepo_set:
                    return False
                return cowner_name == uname or repo_filter in (user_repos or set())
            if cowner_name == uname:
                return True
            return bool(_crepo_set & set(user_repos or ()))
        return False
    return _visible_credential

def _rt_in_range(scope: str, owner: str, is_local: bool, rt_range: str, uname: str,
                 local_owner: str = "") -> bool:
    _r = (rt_range or "").strip().lower()
    if not _r or _r == "all":
        return True
    if _r == "repo":
        return (scope or "global") == "repo"
    if _r == "user":
        if is_local:
            return (local_owner or "").strip() == uname
        return (owner or "") == uname and (scope or "global") == "user"
    return False


_RT_RANGES = ("", "all", "repo", "user")
_RT_SCOPES = ("local", "global", "repo", "user")


def _normalize_rt_range(rt_range: str) -> str:
    value = (rt_range or "").strip().lower()
    if value not in _RT_RANGES:
        raise HTTPException(status_code=422, detail=f"invalid range value: {rt_range}")
    return value


def _normalize_rt_scope(scope: str) -> str:
    value = (scope or "").strip().lower()
    if not value or value == "all":
        return ""
    if value not in _RT_SCOPES:
        raise HTTPException(status_code=422, detail=f"invalid scope value: {scope}")
    return value


def _rt_scope_key(scope: str, is_local: bool) -> str:
    if is_local:
        return "local"
    return (scope or "global") or "global"


def _rt_row_scope_key(rt: dict) -> str:
    return _rt_scope_key(rt.get("scope") or "global", bool(rt.get("is_local")))


def _rt_device_scope_key(device: dict) -> str:
    return _rt_scope_key(device.get("scope") or "global",
                         (device.get("credential_id") or 0) == 0)


def _rt_in_scope(scope: str, is_local: bool, requested: str) -> bool:
    req = (requested or "").strip().lower()
    if not req or req == "all":
        return True
    return _rt_scope_key(scope, is_local) == req


def _rt_scope_counts(rows: list, key_fn) -> dict:
    counts = {key: 0 for key in _RT_SCOPES}
    for row in rows:
        key = key_fn(row)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _rt_coverage(pre_counts: dict, post_rows: list, key_fn, range_value: str,
                 scope_value: str) -> dict:
    post_counts = _rt_scope_counts(post_rows, key_fn)
    visible_total = sum(pre_counts.values())
    matched_total = sum(post_counts.values())
    return {
        "range": range_value or "all",
        "scope": scope_value or "all",
        "visible_total": visible_total,
        "matched_total": matched_total,
        "filtered_out": visible_total - matched_total,
        "by_scope": pre_counts,
        "matched_by_scope": post_counts,
    }

def _build_runtime_devices(db, db_lock, cred_map, visible_credential, valid_users: set,
                           local_runtimes: list, now: float,
                           include_archived: bool = False) -> list:
    from src.domains.runtime.public import derive_runtime_health
    from src.domains.runtime.public import instance_name
    import json as _json

    devices = []
    _ids_lib = _creds_via_lib()
    if _ids_lib is not None:
        _cred_ids = [(cid,) for cid in _ids_lib.list_active_credential_ids()]
        with db_lock:
            c = db.cursor()
    else:
        _cred_ids = _rt.read_all_any("runtime_credentials_active_ids")
    _seen_cids = set()
    _merged_cred_ids = []
    for _item in _cred_ids:
        try:
            _raw_cid = _item[0]
        except (TypeError, IndexError, KeyError):
            _raw_cid = _item
        try:
            _cid_item = int(_raw_cid)
        except (TypeError, ValueError):
            continue
        if _cid_item not in _seen_cids:
            _seen_cids.add(_cid_item)
            _merged_cred_ids.append((_cid_item,))
    for _cid_extra, _rec_extra in cred_map.items():
        if (_cid_extra not in _seen_cids
                and str(_rec_extra.get("credential_rejected_at") or "").strip()):
            _seen_cids.add(_cid_extra)
            _merged_cred_ids.append((_cid_extra,))
    _cred_ids = _merged_cred_ids
    _visible_creds = []
    for (cid,) in _cred_ids:
        cred = cred_map.get(cid)
        if not cred:
            continue
        if not visible_credential(cid, cred.get("scope", "global"), cred.get("owner_name", ""), cred.get("owner_id", ""), from_repo_key(cred.get("repo_key", "")), cred.get("repo_keys") or ()):
            continue
        _visible_creds.append((cid, cred))
    from src.kernel.domain_read import runtime_lib as _rt_lib_lr
    _lr_lib = _rt_lib_lr(foreign_only=True)
    _rows_by_cid: dict = {}
    for cid, _cred in _visible_creds:
        if _lr_lib is not None:
            _rows_by_cid[int(cid)] = _lr_lib.read_all("runtimes_by_credential", (cid,))
        else:
            _rows_by_cid[int(cid)] = _rt.read_all_any("runtimes_by_credential_full", (cid,))
    _tags_by_rid = _rt.engine_cap_tags_sorted_batch(
        [int(x[0]) for rows in _rows_by_cid.values() for x in rows if x])
    _dev_latest_wv = ""
    _dev_norm_wv = None
    try:
        from src.kernel.worker_package import (
            published_worker_version as _published_wv, normalize_worker_version as _nwv)
        _dev_latest_wv = _published_wv()
        _dev_norm_wv = _nwv
    except Exception as _e_wv:
        log.debug(f"settings: worker version import failed: {_e_wv}")
    from src.domains.runtime.public import to_display as _td2
    for cid, cred in _visible_creds:
        _lr_rows = _rows_by_cid.get(int(cid), [])
        # AIShell 显示名（2026-10-13 收口补漏）：worker 设备视图的承载引擎列表
        runtimes = [
            {"id": x[0], "name": _td2(x[1]), "version": x[2], "healthy": bool(x[3]),
             "installed": bool(x[4]),
             "status": x[5] or "offline",
             "last_seen_at": x[6] or "",
             "instance_name": instance_name(x[1], cred.get("device_name", ""), cid),
             "health": derive_runtime_health(x[5], x[6], now),
             "local_skills": _json.loads(x[7] or "[]") if x[7] else [],
             "skill_scan_result": _json.loads(x[8] or "[]") if x[8] else [],
             "worker_version": x[9] or "" if len(x) > 9 else "",
             "scene_tags": _json.loads(x[10]) if len(x) > 10 and x[10] else ["default"],
             "alias": x[11] or "" if len(x) > 11 else "",
             "detached_from_scenes_at": (x[12] or "") if len(x) > 12 else "",
             "runtime_info": (x[13] or "") if len(x) > 13 else "",
             "credential_id": int(cid),
             "credential_name": cred.get("name", ""),
             "device_name": cred.get("device_name", "")}
            for x in _lr_rows
        ]
        if not include_archived:
            runtimes = [rt for rt in runtimes if not rt.get("detached_from_scenes_at")]
        for rt in runtimes:
            rt["effective"] = _runtime_effective_online(rt, now)
            rt["agent_tags"] = list(_tags_by_rid.get(int(rt["id"]), []))
        # B5: worker 版本落后标记（设备级，取首个引擎的 worker_version）
        _dev_wv = runtimes[0].get("worker_version", "") if runtimes else ""
        _dev_wv_stale = False
        if _dev_wv and _dev_latest_wv and _dev_norm_wv is not None:
            try:
                _dev_wv_stale = _dev_norm_wv(_dev_latest_wv) != _dev_norm_wv(_dev_wv)
            except Exception as _e_wv2:
                log.debug(f"settings: worker version compare failed: {_e_wv2}")
        devices.append({"credential_id": cid, "name": cred.get("name", ""), "device_name": cred.get("device_name", ""),
                        "credential_status": cred.get("status", "active"), "last_seen_at": cred.get("last_seen_at"),
                        "worker_ip": cred.get("last_ip", ""), "scope": cred.get("scope", "global"),
                        "owner": cred.get("owner_name", ""),
                        "cred_type": cred.get("cred_type", "worker"), "platform": cred.get("platform", ""),
                        "provider_id": cred.get("provider_id", "") or "",
                        "platform_enabled": cred.get("platform_enabled", None),
                        "repo_key": cred.get("repo_key", ""),
                        # Issue #6713：卡片上的绑定集合（带平台前缀）——只下发主仓时
                        # 多仓凭据在卡片上只显示一个 chip，增删仓库入口永远不出现。
                        "repo_keys": list(cred.get("repo_keys") or ()),
                        "health": _device_health(cred.get("status", "active"), cred.get("last_seen_at"), now),
                        "worker_version": _dev_wv,
                        "worker_version_stale": _dev_wv_stale,
                        "max_concurrent": cred.get("max_concurrent", 0) or 0,
                        "credential_rejected_at": cred.get("credential_rejected_at") or "",
                        "credential_reject_reason": cred.get("credential_reject_reason") or "",
                        "credential_state_reset_at": cred.get("credential_state_reset_at") or "",
                        "runtimes": runtimes})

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
        if not rt.get("installed"):
            continue
        if not include_archived and rt.get("detached_from_scenes_at"):
            continue
        rt_owner = (rt.get("owner_id") or "").strip()
        if rt_owner and rt_owner not in valid_users:
            continue
        _dev_rt = dict(rt)
        _dev_rt["health"] = _runtime_health(_dev_rt, now)
        _dev_rt["effective"] = _runtime_effective_online(_dev_rt, now)
        _hn = _dev_rt.get("host_name") or _local_hostname or ""
        _dev_rt["instance_name"] = instance_name(_dev_rt["name"], _hn, 0)
        from src.domains.runtime.public import to_display as _td
        _dev_rt["name"] = _td(_dev_rt["name"])
        target_device = next((d for d in devices
                              if _mounts_to(0, _dev_rt.get("host_name"), d.get("device_name", ""))), None)
        if target_device:
            if not target_device.get("local_owner_id"):
                target_device["local_owner_id"] = rt_owner
            target_device["runtimes"].append({
                "id": _dev_rt["id"], "name": _dev_rt["name"], "version": _dev_rt.get("version", ""),
                "healthy": _dev_rt.get("healthy", False), "installed": _dev_rt.get("installed", False),
                "status": _dev_rt.get("status") or "offline",
                "last_seen_at": _dev_rt.get("last_seen_at") or "",
                "effective": bool(_dev_rt.get("effective")),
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
                    "credential_rejected_at": "", "credential_reject_reason": "",
                    "credential_state_reset_at": "",
                    "local_owner_id": rt_owner}
                devices.append(_local_dev)
                _device_by_name[_local_dev_key] = _local_dev
            elif not _device_by_name[_local_dev_key].get("local_owner_id"):
                _device_by_name[_local_dev_key]["local_owner_id"] = rt_owner
            _device_by_name[_local_dev_key]["runtimes"].append({
                "id": _dev_rt["id"], "name": _dev_rt["name"], "version": _dev_rt.get("version", ""),
                "healthy": _dev_rt.get("healthy", False), "installed": _dev_rt.get("installed", False),
                "status": _dev_rt.get("status") or "offline",
                "last_seen_at": _dev_rt.get("last_seen_at") or "",
                "effective": bool(_dev_rt.get("effective")),
                "instance_name": _dev_rt.get("instance_name", _dev_rt.get("name", "")),
                "health": _dev_rt.get("health", "offline"),
                "local_skills": _dev_rt.get("local_skills", []),
                "skill_scan_result": _dev_rt.get("skill_scan_result", []),
                "agent_tags": _dev_rt.get("agent_tags", []),
                "scene_tags": _dev_rt.get("scene_tags", ["default"]),
                "alias": _dev_rt.get("alias", "")})

    devices = [d for d in devices if d.get("runtimes") or (d.get("credential_id", 0) > 0 and (
        d.get("credential_status") == "active" or bool(d.get("credential_rejected_at"))))]

    for d in devices:
        if _mounts_to(0, None, d.get("device_name", "")):
            d["health"] = "online" if any(rt.get("health") == "online" for rt in d.get("runtimes", [])) else "offline"

    devices = [d for d in devices
               if not (_mounts_to(0, None, d.get("device_name", ""))
                       and not any(bool(rt.get("installed")) for rt in d.get("runtimes", [])))]

    return _merge_device_rows(devices, now)

@router.get("/runtime-devices", operation_id="settings_runtime_devices", summary="List runtime devices (paginated)", description="Lists devices grouped by credential_id with hosted engines. Supports pagination via page/page_size and filtering via scope/type/q. total reflects the filtered count so the footer pager stays consistent with the displayed list (Issue #245). Issue #277: repo param filters repo-scoped devices to only the current repo. Issue #473: range param narrows the viewing scope - empty/all (default), repo (repo scope only), user (current user's user-scope + own local engines); invalid range values are rejected with 422. Issue #8165: scope param accepts empty/all (all visible rows), local, global, repo, user; unknown scope values are rejected with 422; the response carries coverage stats (visible_total, matched_total, filtered_out and per-scope hit counts).")
def get_runtime_devices(user: dict = Depends(require_org_member), page: int = 1, page_size: int = 20,
                        scope: str = "", type: str = "", q: str = "", repo: str = "",
                        range: RTRange = "", sandbox_type: str = "", include_archived: int = 0):
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db as _db, db_lock as _dl
    import time as _time

    uid = str(user.get("id") or "")
    uname = user.get("username") or ""
    _range_filter = _normalize_rt_range(range)
    _scope_filter = _normalize_rt_scope(scope)
    user_repos = {r["full_name"] for r in (user_db.get_user_repos(uid) if uid else []) if r.get("is_join")}
    now = _time.time()

    cred_map = _build_cred_map(_db, _dl, include_owner=uname)
    _visible_credential = _make_visible_credential_fn(uname, user_repos, repo_filter=repo)

    valid_users = set()
    with _dl:
        c = _db.cursor()
        try:
            c.execute("SELECT username FROM grape_accounts")
            valid_users = {r[0] for r in c.fetchall()}
        except Exception:
            pass

    _local_runtimes = _hide_local_engine_runtimes(user_db.get_agent_runtimes(scope=None))

    from src.domains.mgmt.user.org_db import is_org_personal
    _org_id = user.get("org_id", "")
    _is_personal_org = is_org_personal(_org_id) if _org_id else True
    _filter_org_id = "" if _is_personal_org else _org_id
    _org_self_key = _org_key(_org_id)
    _org_filter_key = _org_key(_filter_org_id)
    if _filter_org_id:
        _local_runtimes = [rt for rt in _local_runtimes if not _org_key(rt) or _org_key(rt) == _org_filter_key
                           or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
        cred_map = {k: v for k, v in cred_map.items()
                    if (not _org_unassigned(v) and _org_key(v) == _org_filter_key)
                    or v.get("scope") == "repo"
                    or (v.get("scope") == "user" and (v.get("owner_name") or "") == uname)}
    elif _is_personal_org:
        _local_runtimes = [rt for rt in _local_runtimes if _org_unassigned(rt)
                           or _org_key(rt) == _org_self_key
                           or (rt.get("credential_id") and (cred_map.get(rt.get("credential_id")) or {}).get("scope") == "repo")]
        cred_map = {k: v for k, v in cred_map.items()
                    if _org_unassigned(v) or _org_key(v) == _org_self_key
                    or v.get("scope") == "repo"
                    or (v.get("scope") == "user" and (v.get("owner_name") or "") == uname)}

    devices = _build_runtime_devices(_db, _dl, cred_map, _visible_credential,
                                     valid_users, _local_runtimes, now,
                                     include_archived=bool(include_archived))

    _pre_scope_counts = _rt_scope_counts(devices, _rt_device_scope_key)

    _avail_scopes = list(set(_rt_device_scope_key(d) for d in devices))
    _dev_type_engines = None
    from src.domains.runtime.engine.descriptor import get_registry as _get_engine_registry
    _dev_type_engines = _get_engine_registry().device_type_engines()
    _avail_types = list(set(
        _t for d in devices for _t in _device_engine_types(d, _dev_type_engines)
    ))

    if _range_filter:
        devices = [d for d in devices
                   if _rt_in_range(d.get("scope") or "global", d.get("owner") or "",
                                   (d.get("credential_id") or 0) == 0, _range_filter, uname,
                                   local_owner=d.get("local_owner_id") or "")]

    if q:
        _qlow = q.lower()
        devices = [d for d in devices if _qlow in " ".join([
            d.get("name") or "", d.get("device_name") or "", d.get("owner") or "",
            d.get("worker_ip") or "",
            " ".join((r.get("name") or "") for r in d.get("runtimes", []))
        ]).lower()]

    if _scope_filter:
        devices = [d for d in devices
                   if _rt_in_scope(d.get("scope") or "global",
                                   (d.get("credential_id") or 0) == 0, _scope_filter)]

    facets = {
        "types": sorted({t for d in devices for t in _device_engine_types(d, _dev_type_engines) if t}),
        "scenes": sorted({s for d in devices for r in d.get("runtimes", [])
                          for s in (r.get("scene_tags") or []) if s}),
        "tags": sorted({t for d in devices for r in d.get("runtimes", [])
                        for t in (r.get("agent_tags") or []) if t}),
    }

    if type:
        _tlow = type.lower()
        devices = [d for d in devices if any(
            _tlow in (r.get("name") or "").lower() for r in d.get("runtimes", [])
        )]

    _avail_sandbox_types = list(set(
        (d.get("platform") or "") for d in devices if (d.get("cred_type") or "worker") == "sandbox" and d.get("platform")
    ))
    _has_non_sandbox = any((d.get("cred_type") or "worker") != "sandbox" for d in devices)
    if sandbox_type:
        if sandbox_type == "non_sandbox":
            devices = [d for d in devices if (d.get("cred_type") or "worker") != "sandbox"]
        else:
            devices = [d for d in devices if (d.get("cred_type") or "worker") == "sandbox" and d.get("platform") == sandbox_type]

    total = len(devices)
    health_stats = _health_stats(devices)
    coverage = _rt_coverage(_pre_scope_counts, devices, _rt_device_scope_key,
                            _range_filter, _scope_filter)
    archive_policy = _archive_policy()
    if page_size and page_size > 0:
        _page = max(page, 1)
        _offset = (_page - 1) * page_size
        paged_devices = devices[_offset:_offset + page_size]
        return {"devices": paged_devices, "total": total, "page": _page, "page_size": page_size,
                "avail_scopes": _avail_scopes, "avail_types": _avail_types,
                "facets": facets, "health_stats": health_stats, "coverage": coverage,
                "dedupe_scope": "display_only", "display_only": True,
                "archive_policy": archive_policy,
                "avail_sandbox_types": _avail_sandbox_types, "has_non_sandbox": _has_non_sandbox}
    return {"devices": devices, "total": total,
            "avail_scopes": _avail_scopes, "avail_types": _avail_types,
            "facets": facets, "health_stats": health_stats, "coverage": coverage,
            "dedupe_scope": "display_only", "display_only": True,
            "archive_policy": archive_policy,
            "avail_sandbox_types": _avail_sandbox_types, "has_non_sandbox": _has_non_sandbox}

def _device_engine_types(d: dict, engines: list | None = None) -> list:
    """从设备的引擎列表派生引擎类型标签（与前端 _availTypes 的 includes 判定一致）。
    [B3 点 7] 清单经 registry.device_type_engines() descriptor 派生（原手抄
    _KNOWN 5 家元组）；includes 历史名扫描留代码。"""
    if engines is None:
        from src.domains.runtime.engine.descriptor import get_registry
        engines = get_registry().device_type_engines()
    _engines = engines
    found = []
    for rt in d.get("runtimes", []):
        n = (rt.get("name") or "").lower()
        for _eng in _engines:
            if _eng in n and _eng not in found:
                found.append(_eng)
    return found

@router.get("/backend-agents", operation_id="settings_backend_agents", summary="List backend agents (legacy alias)", description="Legacy alias for listing agent runtimes.")
def get_backend_agents(user: dict = Depends(require_org_member_or_platform_admin)):
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", include_archived=0)
    return {"backends": result.get("runtimes", [])}

def _runtime_seed_desired_plugins(rt: dict) -> list[str]:
    from src.domains.mgmt.plugins.resolver import desired_plugins_for_tags
    try:
        return desired_plugins_for_tags(rt.get("agent_tags") or [])
    except Exception:
        return []


def _runtime_console_desired_plugins(rt: dict) -> list[str]:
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
    out = set(_runtime_seed_desired_plugins(rt))
    out.update(_runtime_console_desired_plugins(rt))
    return sorted(out)


def _visible_runtime(rid: int, user: dict, repo: str = ""):
    result = _get_agent_runtimes_impl(user=user, page=1, page_size=0, scope="", repo=repo,
                                      include_archived=1, include_devices=False, only_id=rid)
    return next((rt for rt in result.get("runtimes", []) if rt.get("id") == rid), None)


@router.get("/agent-runtimes/{rid}", operation_id="settings_agent_runtime_detail", summary="Get agent runtime detail", description="Returns a single agent runtime by id with full engine-modal fields (health/health_score/tags/local_skills/alias/worker_name/worker_ip/scope/owner/desired_plugins). Visibility check reuses the agent-runtimes list logic (credential scope + org isolation + repo filter); invisible or missing ids return 404. Issue #364: frontend fallback for engines visible in the Workers device view but not in the Engines list page.")
def get_agent_runtime_detail(rid: int, user: dict = Depends(require_org_member_or_platform_admin), repo: str = ""):
    rt = _visible_runtime(rid, user, repo=repo)
    if rt is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})
    rt["desired_plugins_seed"] = _runtime_seed_desired_plugins(rt)
    rt["desired_plugins_console"] = _runtime_console_desired_plugins(rt)
    rt["desired_plugins"] = _runtime_desired_plugins(rt)
    return rt


_DESIRED_PLUGIN_NAME_RE = re.compile(
    r"^(@[a-z0-9][a-z0-9-]*/)?[a-z0-9][a-z0-9-]*$")
_DESIRED_PLUGIN_MAX = env_int(
    "DESIRED_PLUGIN_MAX", 100,
    why="每引擎期望插件清单长度上限（B2 待定值：临时工程上限，见 PR #2871 待决策清单）")


class AgentRuntimeDesiredPluginsBody(BaseModel):
    plugins: list[str] = []


def _normalize_desired_plugin_names(names) -> list[str]:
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


def _caller_owns_runtime(user: dict, rt: dict) -> bool:
    uname = str(user.get("username") or "").strip()
    uid = str(user.get("id") or "").strip()
    owner = str(rt.get("owner") or "").strip()
    if owner:
        return user_owns_identity(uname, "", owner_name=owner)
    local_owner = str(rt.get("owner_id") or "").strip()
    if not local_owner:
        return False
    return user_owns_identity(uname, uid, owner_name=local_owner, owner_id=local_owner)


def _runtime_repo_key_for_authz(rt: dict) -> str:
    bare = str(rt.get("repo_key") or "").strip()
    try:
        cid = int(rt.get("credential_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    keys = []
    if cid > 0:
        try:
            keys = _rt.credential_repo_keys(cid) or []
        except Exception as _e:
            log.warning(f"desired-plugins repo key lookup failed runtime={rt.get('id')}: {_e}")
    for key in keys:
        if bare and from_repo_key(key).strip().lower() == bare.lower():
            return key
    if keys and not bare:
        return keys[0]
    return bare


def _check_runtime_desired_plugins_write(user: dict, rt: dict) -> None:
    scope = str(rt.get("scope") or "global").strip().lower() or "global"
    if scope == "global":
        if _is_platform_admin(user):
            return
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "仅平台管理员可修改全局引擎的期望插件"})
    if scope == "user":
        if _caller_owns_runtime(user, rt):
            return
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "仅引擎所有者本人可修改期望插件"})
    if scope == "repo":
        from src.api.deps import check_repo_write_access as _check_repo_write
        _check_repo_write(user, _runtime_repo_key_for_authz(rt), "repo.settings.write")
        return
    raise HTTPException(status_code=403, detail={
        "code": 403, "message": "该引擎不支持修改期望插件"})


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
    names = _normalize_desired_plugin_names(body.plugins)
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo,
                                include_archived=1)
    rt = None
    for item in result.get("runtimes", []):
        if item.get("id") == rid:
            rt = item
            break
    if rt is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})
    _check_runtime_desired_plugins_write(user, rt)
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
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo,
                                include_archived=1)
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
    result = get_agent_runtimes(user=user, page=1, page_size=0, scope="", repo=repo,
                                include_archived=1)
    rt = None
    for item in result.get("runtimes", []):
        if item.get("id") == rid:
            rt = item
            break
    if rt is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "引擎不存在或不可见"})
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
def refresh_agent_runtimes(user: dict = Depends(require_admin)):
    from src.domains.mgmt.user.local_runtimes import probe_and_persist_local_runtimes
    from src.kernel.config import log
    try:
        from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
        if disable_recognize_local_engine():
            return {"runtimes": [], "disabled": True}
        return {"runtimes": probe_and_persist_local_runtimes()["installed"]}
    except Exception as e:
        log.warning(f"refresh_agent_runtimes failed: {e}")
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=f"刷新引擎状态失败: {e}")

@router.post("/backend-agents/refresh", operation_id="settings_backend_agents_refresh", summary="Refresh backend agents (legacy alias)", description="Legacy alias for refreshing agent runtimes.")
@audited
async def refresh_backend_agents(user: dict = Depends(require_admin)):
    return refresh_agent_runtimes(user)

_SCOPE_ALIAS = {"user": "user", "personal": "user", "个人": "user", "repo": "repo", "仓库": "repo", "global": "global", "全局": "global"}

class RuntimeCredBody(BaseModel):
    name: str
    scope: str = "user"       # user(个人)/repo(仓库)/global(全局)，默认个人
    repo_key: str = ""        # scope=repo 时必填（目标仓库全名，如 owner/repo）
    # Issue #5237：scope=repo 时可一次绑定多个仓库（与 repo_key 并存，取并集）；
    # Issue #6713：主仓库改为显式 primary_repo_key（未传时保留原主仓，否则排序首个）。
    repo_keys: list[str] = []
    primary_repo_key: str = ""
    cred_type: str = "worker" # worker(普通设备)/sandbox(沙箱 worker)——[沙箱迁移] i7 移植
    platform: str = ""        # cred_type=sandbox 时必填（沙箱平台，如 cubesandbox/devbox）
    # [endpoint 直接入库] 平台连接信息——生成时直接写入 Provider（endpoint/api_key 加密），
    # 一键命令不再携带 --platform-* 参数；worker 上报降级为模板补报，不覆盖这些字段
    platform_endpoint: str = ""
    platform_api_key: str = ""
    platform_extra_config: dict = {}
    max_sandboxes: int = 10
    provider_id: str = ""
    # Issue #6734：worker（凭据）维度总并发上限。0=不限额；>=1=同凭据下全部引擎
    # active 合计上限。创建时生效；-1=未提供（创建按 0 不限额，改名时不修改）。
    max_concurrent: int = -1

def _apply_credential_repo_keys(cid, repo_keys, scope: str = "") -> list[str]:
    """把绑定集合落到 runtime 域（Issue #5237），返回生效后的集合（带平台前缀）。

    绑定集合是授权与派发判定的事实源，写失败必须上抛（不静默丢集合）。
    返回带前缀 key：写响应与列表读口同格式，调用方回填不用再猜平台。
    """
    return _rt.set_credential_repos(int(cid), list(repo_keys or []), scope=scope or "")


def _normalize_scope(scope: str) -> str:
    s = _SCOPE_ALIAS.get((scope or "").strip().lower())
    if not s:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 user/repo/global（个人/仓库/全局）"})
    return s

def _is_platform_admin(user: dict) -> bool:
    from src.domains.mgmt.auth.platform_admin import is_platform_admin_user
    return is_platform_admin_user(user)


def _sb_cred_id_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _sb_provider_credential_ids(provider_ids, cursor=None) -> dict:
    from src.domains.mgmt.provider_credential_ref import (
        resolve_provider_credential_ids as _resolve,
    )
    return _resolve(list(provider_ids or []), cursor=cursor)


def _sb_provider_credential_id(provider_id, cursor=None):
    _pid = str(provider_id or "").strip()
    if not _pid:
        return 0
    from src.domains.mgmt.provider_credential_ref import (
        resolve_provider_credential_id as _resolve_one,
    )
    return _resolve_one(_pid, cursor=cursor)


def _sandbox_provider_owner_context(runtime_credential_id) -> dict:
    try:
        _rid = int(runtime_credential_id or 0)
    except (TypeError, ValueError):
        return {}
    if _rid <= 0:
        return {}
    try:
        return dict(_rt.runtime_credential_owner_context(_rid) or {})
    except Exception as _e:
        log.warning(f"sandbox provider owner lookup failed cred={_rid}: {_e}")
        return {}


def _provider_visible_to_user(provider_id: str, user: dict) -> bool:
    try:
        from src.kernel.bulk_read import reader
        with reader() as _c:
            _row = _provider_repo.provider_row(_c, provider_id, ("id",))
    except Exception as _e:
        log.warning(f"provider visibility lookup failed provider={provider_id}: {_e}")
        return False
    if not _row:
        return False
    _rid = _sb_provider_credential_id(provider_id)
    if not _rid:
        return True
    _owner = _sandbox_provider_owner_context(_sb_cred_id_int(_rid))
    if str(_owner.get("scope") or "") == "global":
        return True
    return bool(_owner) and _caller_owns_sandbox_provider(user, _owner)


def _visible_provider_ids_for_user(user: dict) -> list[str]:
    from src.kernel.bulk_read import reader
    with reader() as c:
        _ids = _provider_repo.provider_ids(c)
    return [pid for pid in _ids if _provider_visible_to_user(pid, user)]


def _provider_config_owner_visible(provider_id, user: dict) -> bool:
    _rid = _sb_provider_credential_id(provider_id)
    if not _rid:
        return False
    _owner = _sandbox_provider_owner_context(_sb_cred_id_int(_rid))
    return bool(_owner) and _caller_owns_sandbox_provider(user, _owner)


def _caller_owns_sandbox_provider(user: dict, owner: dict) -> bool:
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
    except Exception as _e:
        log.warning(f"sandbox provider attach: org resolve failed org={_caller_org}: {_e}")
        return False


@router.post("/runtime-credentials", operation_id="settings_runtime_credential_create", summary="Create runtime credential", description="Creates an rta_ credential; plaintext shown once, DB stores sha256. owner = current user (not selectable); scope defaults to personal.")
@audited
def create_runtime_credential(body: RuntimeCredBody,
                               user: dict = Depends(require_org_member_or_admin)):
    import hashlib, secrets
    from src.kernel.session_manager import db, db_lock
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "凭据名称不能为空"})
    scope = _normalize_scope(body.scope)
    _is_admin_ctx = str(user.get("token_type") or "") == "admin"
    if scope == "global" and not _is_admin_ctx:
        try:
            from src.domains.insight.observability import registry as _obs_reg
            from prometheus_client import Counter as _PCounter
            global _GLOBAL_CRED_DENIED
            import threading as _thr
            with _GLOBAL_CRED_LOCK:
                if _GLOBAL_CRED_DENIED is None:
                    _GLOBAL_CRED_DENIED = _PCounter(
                        "grape_settings_global_cred_denied_total",
                        "Settings runtime-credential creations rejected because scope=global "
                        "was requested by a non-admin caller (global issuance is admin-console only).",
                        registry=_obs_reg)
                _GLOBAL_CRED_DENIED.inc()
        except Exception:
            pass
        log.warning("global credential issuance denied (non-admin caller): name=%s owner=%s",
                    name, user.get("username") or "")
        raise HTTPException(status_code=403, detail={"code": 403,
                          "message": "global scope credentials can only be issued from the admin console"})
    if _is_admin_ctx and scope != "global":
        raise HTTPException(status_code=403, detail={"code": 403,
                          "message": "admin console can only issue global scope credentials; user/repo credentials belong to logged-in users"})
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
        if not int(_prow[1] or 0) and not _is_platform_admin(user):
            raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PROVIDER_DISABLED",
                              "message": "Provider 已禁用"})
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
    if _is_admin_ctx:
        owner = f"admin:{owner}" if owner else "admin:console"
    repo_key = ""
    # 解析当前组织 org_id（repo 凭据只把默认仓组织写进 org_id 作兼容展示，
    # 不限制绑定仓库的项目/组织——Spec v3）
    _org_id = user.get("org_id", "")
    # Issue #5237：scope=repo 的多仓绑定集合（归一/去空/去重）。
    # repo_keys 与 repo_key 并存时取并集，兼容旧客户端只传单值。
    _repo_keys: list[str] = []
    if scope in ("repo", "user"):
        _repo_keys = _norm_repo_key_list(
            [*(getattr(body, "repo_keys", []) or []), (body.repo_key or "")])
        if scope == "repo" and not _repo_keys:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库范围凭据必须指定 repo_key"})
        if scope == "repo":
            # Issue #6713：显式主仓库（未传则排序首个），主仓落到绑定集合首位。
            _repo_keys = _order_repo_keys_by_primary(
                _repo_keys, body.primary_repo_key)
        repo_key = _repo_keys[0] if _repo_keys else ""
    # [架构守护 3.0 · N1 整改] org_id 列实为 varchar(36)（D105 后新建 uuid7 组织
    # 可直存）。创建与「切 scope」共用 `_resolve_cred_org_id`：repo scope 取绑定
    # 主仓所属组织（个人空间/未归属为 ``''``），user/global 保留当前组织语义
    # （个人组织归 ``''``）。旧实现 repo scope 在个人视图一律写 ``''``，与
    # change_credential_scope 的「取仓库组织」分叉——同一凭据因入口不同归属漂移。
    _cred_org_id = _resolve_cred_org_id(scope, _repo_keys, _org_id)
    if scope == "repo":
        # Issue #5237/6713 授权边界：可见仓库 + 已托管；仓库可跨项目/跨组织
        # （Spec v3），org_id 只作兼容展示。
        _assert_caller_owns_repos(user, _repo_keys)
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
    if scope == "repo" and cred_id > 0 and len(_repo_keys) > 0:
        try:
            _rt.set_credential_repos(cred_id, _repo_keys, scope="repo")
        except Exception as _e_rk:
            log.error(f"create_runtime_credential: 写入多仓绑定失败 cid={cred_id} "
                      f"repo_keys={_repo_keys}: {_e_rk}")
            try:
                _rt.delete_runtime_credential(str(cred_id))
            except Exception as _e_rb:
                log.error(f"create_runtime_credential: 补偿删除失败 cid={cred_id}: {_e_rb}")
                raise HTTPException(status_code=500, detail={
                    "code": 500,
                    "message": f"凭据已创建但仓库绑定写入失败，且补偿删除失败，"
                               f"请手动删除后重试: {_e_rk}"})
            raise HTTPException(status_code=500, detail={
                "code": 500, "message": f"仓库绑定写入失败，已回滚新建凭据，请重试: {_e_rk}"})
    _sb_warnings: list[str] = []
    _sb_pid = ""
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
                _role = "primary" if not _attach_pid else "member"
                if _attach_pid:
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
            log.error(f"sandbox credential provider registration failed: {_sb_e}")
            _sb_warnings.append(SANDBOX_PROVIDER_REGISTRATION_FAILED)

    try:
        from src.kernel.worker_package import ensure_package_ready
        ensure_package_ready()
    except Exception as _e:
        log.warning(f"预构建 worker 安装包失败: {_e}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_issued",
                  user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  ip=str(user.get("ip") or user.get("client_ip") or ""),
                  detail={"cred_id": str(cred_id), "name": name, "scope": scope,
                          "owner": owner,
                          "admin_issued": _is_admin_ctx})
    except Exception as _ae:
        log.warning("runtime credential audit log failed: %s", _ae)
    resp = {"token": token, "id": cred_id, "name": name, "scope": scope, "owner": owner,
            "cred_type": cred_type, "platform": platform, "provider_id": _sb_pid,
            "message": "token 仅展示一次，请立即保存"}
    if _sb_warnings:
        resp["warnings"] = _sb_warnings
    return resp

def _require_credential_owner_or_admin(
        cid: str, user: dict = Depends(require_no_session_token)) -> dict:
    st = _rt.read_one_any("runtime_credential_owner_status", (cid,))
    if not st:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
    owner = str(st[0] or "").strip()
    uname = str(user.get("username") or "").strip()
    if _is_platform_admin(user):
        return user
    if owner and uname and owner.lower() == uname.lower():
        return user
    raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 或平台管理员可修改凭据"})


@router.put("/runtime-credentials/{cid}", operation_id="settings_runtime_credential_rename", summary="Rename runtime credential", description="Renames a credential (worker name); globally unique, duplicates rejected. owner/scope unchanged.")
@audited
def rename_runtime_credential(cid: str, body: RuntimeCredBody, user: dict = Depends(_require_credential_owner_or_admin)):
    from src.kernel.session_manager import db, db_lock
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "凭据名称不能为空"})
    with db_lock:
        c = db.cursor()
        try:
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
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"改名失败: {e}"})
    return {"message": f"凭据已改名为 {name}"}

class RuntimeCredMaxConcurrentBody(BaseModel):
    max_concurrent: int = 0

@router.put("/runtime-credentials/{cid}/max-concurrent", operation_id="settings_runtime_credential_max_concurrent", summary="Set worker max concurrency", description="Sets the worker-level total concurrency cap for a credential (0 = unlimited). Independent of rename; owner/scope unchanged.")
@audited
def set_runtime_credential_max_concurrent(cid: str, body: RuntimeCredMaxConcurrentBody, user: dict = Depends(require_no_session_token)):
    """设置凭据的 worker 维度总并发上限（0=不限额）。仅 active 凭据可改。

    独立于改名通道：走 ``_any_cursor(write=True)``（单库/三库同一路由），不再复用改名
    结果做影响行判定。
    """
    from src.kernel.session_manager import db, db_lock
    val = int(body.max_concurrent or 0)
    if val < 0:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "max_concurrent 不能为负数"})
    with db_lock:
        st = _rt.read_one_any("runtime_credential_owner_status", (cid,))
        if not st:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        if (st[0] or "") != (user.get("username") or ""):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可修改并发上限"})
        if (st[1] or "") != "active":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可改并发上限"})
        _mc_old = 0
        try:
            _r_old = _rt.read_one_any("runtime_credential_max_concurrent", (cid,))
            if _r_old:
                _mc_old = int(_r_old[0] or 0)
        except Exception as _e_old:
            log.warning(f"set_runtime_credential_max_concurrent: old value read failed "
                        f"cid={cid}: {_e_old}")
        st = _rt.read_one_any("runtime_credential_name_status", (cid,))
        if not st:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        if (st[1] or "") != "active":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可改并发上限"})
        try:
            _rt.set_runtime_credential_max_concurrent(str(cid), val)
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"保存并发上限失败: {e}"})
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_max_concurrent_set",
                  user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  ip=str(user.get("ip") or user.get("client_ip") or ""),
                  detail={"cid": str(cid), "old": _mc_old, "new": val})
    except Exception as _ae:
        log.warning("runtime credential max-concurrent audit log failed: %s", _ae)
    return {"message": f"并发上限已设为 {val}", "max_concurrent": val}

class CredScopeBody(BaseModel):
    scope: str = "user"
    repo_key: str = ""
    # Issue #5237：切换为 repo 时可一次给出完整绑定集合（全量替换）
    repo_keys: list[str] = []
    # Issue #6713：显式主仓库（未传时保留原主仓，否则按排序首个）
    primary_repo_key: str = ""

@router.put("/runtime-credentials/{cid}/scope", operation_id="settings_runtime_credential_scope", summary="Change credential scope", description="Switches a credential scope (repo/personal). Owner-only, active-only; global is not allowed.")
@audited
def change_credential_scope(cid: str, body: CredScopeBody, user: dict = Depends(require_org_member)):
    from src.kernel.session_manager import db, db_lock
    scope = _normalize_scope(body.scope)
    if scope == "global":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "不允许设为全局，仅可切换仓库/个人"})
    raw_key = (body.repo_key or "").strip()
    if scope != "repo" and (raw_key or any(
            str(_item or "").strip() for _item in (body.repo_keys or []))):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "repo_key_not_allowed",
            "message": "非仓库作用域不允许指定 repo_key/repo_keys"})
    # Issue #5237：全量替换绑定集合（repo_keys 与 repo_key 并存时取并集）。
    _scope_keys: list[str] = _norm_repo_key_list(
        [*(body.repo_keys or []), raw_key])
    if scope == "repo" and not _scope_keys:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库 scope 需填写 repo_key"})
    try:
        _cur_scope_keys = list(_rt.credential_repo_keys(int(cid)) or [])
    except Exception:
        _cur_scope_keys = []
    if scope == "repo":
        _old_primary = _cur_scope_keys[0] if _cur_scope_keys else ""
        _scope_keys = _order_repo_keys_by_primary(
            _scope_keys, body.primary_repo_key, _old_primary)
    repo_key = _scope_keys[0] if _scope_keys else ""
    _new_org_id = _resolve_cred_org_id(scope, _scope_keys, user.get("org_id"))
    if scope == "repo":
        _same_scope_keys = (
            {str(k).lower() for k in _cur_scope_keys}
            == {str(k).lower() for k in _scope_keys}
        )
        if not _same_scope_keys:
            _assert_caller_owns_repos(user, _scope_keys)
    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_ff9c0b_f
        _ru_lib_ff9c0b = _ru_lib_ff9c0b_f(foreign_only=True)
        if _ru_lib_ff9c0b is not None:
            row = _ru_lib_ff9c0b.read_one("runtime_credentials_ff9c0b", (cid,))
        else:
            row = _rt.read_one_any("runtime_credential_owner_status", (cid,))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        _owner, _status = row[0] or "", row[1] or ""
        if _status != "active":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可改 scope"})
        _uname = user.get("username") or ""
        if _owner != _uname:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可修改 scope"})
        _new_owner_id = repo_key if (scope == "repo" and repo_key) else ""
        _old_scope_keys = list(_cur_scope_keys)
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
            _csc = _rt.change_credential_scope(str(cid), scope, repo_key or "",
                                               _new_owner_id, _new_org_id)
            log.info(f"Credential scope changed: cid={cid} scope={scope} repo_key={repo_key} "
                     f"engines={_csc.get('engines')} merged={_csc.get('merged')}")
            _applied = _apply_credential_repo_keys(cid, _scope_keys, scope)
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
    except Exception as _ae:
        log.warning("runtime credential scope audit log failed: %s", _ae)
    log.info(f"Credential scope changed: cid={cid} scope={scope} repo_key={repo_key} org_id={_new_org_id} "
             f"repo_keys={_applied}")
    return {"scope": scope, "repo_key": repo_key, "repo_keys": _applied}

class CredReposBody(BaseModel):
    # Issue #5237：全量替换绑定集合；空列表拒绝——repo 凭据至少绑一仓。
    # Issue #6713：显式主仓库（未传时保留原主仓，否则按排序首个）。
    repo_keys: list[str] = []
    primary_repo_key: str = ""

@router.put("/runtime-credentials/{cid}/repos",
            operation_id="settings_runtime_credential_repo_bindings",
            summary="Update credential repo bindings",
            description="Replaces the bound repository set of a repo-scoped credential. Owner-only, active-only, repo scope only.")
@audited
def update_credential_repos(cid: str, body: CredReposBody, user: dict = Depends(require_org_member)):
    _cid = int(cid or 0)
    if _cid <= 0:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "凭据 id 无效"})
    _keys: list[str] = _norm_repo_key_list(body.repo_keys or [])
    if not _keys:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "至少需要绑定一个仓库"})
    row = _rt.read_one_any("runtime_credential_scope_owner_status", (_cid,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
    _cscope, _cowner, _cstatus = (row[0] or ""), (row[1] or ""), (row[2] or "")
    _corg = _org_key(row[3] if len(row) > 3 else "")
    if _cstatus != "active":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅 active 凭据可修改绑定仓库"})
    if _cscope != "repo":
        raise HTTPException(status_code=400, detail={"code": 400,
                          "message": "仅仓库作用域凭据支持绑定仓库（个人/全局作用域不适用）"})
    if _cowner != (user.get("username") or ""):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可修改绑定仓库"})
    # Issue #5237 授权边界：全量替换后的绑定集合必须都在调用方可见仓库内。
    # 同集合重写是幂等全量替换（授权集合未变化），跳过可见性缓存门禁，避免缓存
    # 缺行把无变更的重写打成 403；新增/替换仓库仍必须过归属校验。
    _cur_keys = _rt.credential_repo_keys(_cid) or []
    _cur_norm = {str(k).lower() for k in _cur_keys}
    try:
        _old_primary = (_cur_keys or [""])[0]
    except Exception:
        _old_primary = ""
    _keys = _order_repo_keys_by_primary(
        _keys, body.primary_repo_key, _old_primary)
    _anchor_org = _resolve_cred_org_id("repo", _keys, "")
    if {str(k).lower() for k in _keys} != _cur_norm:
        _assert_caller_owns_repos(user, _keys)
    _old_keys = list(_cur_keys)
    if _anchor_org != _corg:
        _rt.set_credential_org_id(_cid, _anchor_org)
    _applied = _apply_credential_repo_keys(_cid, _keys, "repo")
    log.info(f"Credential repo bindings updated: cid={_cid} repo_keys={_applied} "
             f"by={user.get('username') or ''}")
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
    except Exception as _ae:
        log.warning("runtime credential repos audit log failed: %s", _ae)
    return {"id": _cid, "repo_key": _applied[0] if _applied else "",
            "repo_keys": _applied}

@router.get("/runtime-credentials/repo-options",
            operation_id="settings_runtime_credential_repo_options",
            summary="List selectable repos for credential binding",
            description="Returns the current user's visible managed repos grouped by project/org, optionally filtered to one project and annotated with the bound state of a credential.")
def runtime_credential_repo_options(org_id: str = "", project_id: str = "",
                                    cid: str = "",
                                    user: dict = Depends(require_org_member)):
    """凭据绑定仓库选择器的数据源（Issue #6713）。

    返回当前用户已加入（user_repos.is_join=1）的全部托管仓库，按各仓所属组织
    跨项目分组——个人空间按 ``org_id=''`` 归组。`org_id`/`project_id` 只作视图
    过滤，不影响授权：写入口只校验可见与托管，不要求同项目/同组织（Spec v3）。
    `cid` 非空时标注该凭据已绑定的仓库，供编辑态回显。
    """
    from src.domains.mgmt.user.org_db import is_org_personal
    from src.domains.mgmt.public import get_managed_repos

    _view_org = _org_key(org_id)
    if _view_org:
        try:
            # 个人组织只是一个选择入口，其仓库归 ``''`` 组；个人视图不按 org 收窄。
            if is_org_personal(_view_org):
                _view_org = ""
        except Exception as _e_personal:  # noqa: BLE001 - 组织判定失败按非个人处理
            log.warning(f"repo-options: personal org check failed org={_view_org}: {_e_personal}")
    _project = _org_key(project_id)
    _bound: set[str] = set()
    if cid:
        # 只对本人凭据标注已绑定，避免借 cid 探测他人绑定集合。
        try:
            _owner_row = _rt.read_one_any("runtime_credential_owner_status", (cid,))
            if _owner_row and (_owner_row[0] or "") == (user.get("username") or ""):
                _bound = set(_rt.credential_repo_keys(int(cid)))
        except Exception as _e_bound:  # noqa: BLE001 - 绑定集合读失败按未绑定展示
            log.warning(f"repo-options: credential bindings failed cid={cid}: {_e_bound}")
    # personal_org=True 返回该用户全部托管仓库（含已关联团队组织），跨项目候选同列。
    _repos = get_managed_repos(user.get("id") or 0, "", True) or []
    _groups: dict[str, dict] = {}
    for _r in _repos:
        _r_org = _org_key(_r.get("org_id"))
        # 与写入口的成员判据（user_repos.is_join=1）对齐：只列用户已加入的仓库，
        # 避免选择器给出一个提交时才 403 的候选。
        if not _r.get("is_join"):
            continue
        if _view_org and _r_org != _view_org:
            continue
        if _project and _r_org != _project:
            continue
        _g = _groups.setdefault(_r_org, {
            "project_id": _r_org,
            "project_name": (_r.get("org_name") or "").strip(),
            # 个人空间分组 project_id 为空，与「全部项目」选项撞 value——
            # 显式标注 is_personal，前端据此映射独立哨兵做筛选。
            "is_personal": not _r_org,
            "repos": [],
        })
        _key = str(_r.get("repo_key") or "")
        _g["repos"].append({
            "repo_key": _key,
            "full_name": _r.get("full_name") or from_repo_key(_key),
            "bound": _key in _bound,
        })
    for _g in _groups.values():
        _g["repos"].sort(key=lambda x: x["full_name"])
    return {"projects": sorted(_groups.values(), key=lambda x: x["project_name"])}


@router.get("/runtime-credentials", operation_id="settings_runtime_credentials", summary="List runtime credentials", description="Lists runtime credentials without token_hash/plaintext.")
def list_runtime_credentials(user: dict = Depends(require_org_member)):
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
        except Exception as _e_own:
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
             "repo_key": row["repo_key"] or "",
             # Issue #5237/#6713：完整绑定集合，repo_key 带平台前缀——同名仓跨平台
             # 并存时裸名不可区分，调用方（仓库选择器/解绑）需要前缀才能精确定位。
             "repo_keys": list(row.get("repo_keys") or [])}
            for row in _rc_lib.list_runtime_credentials(org_id or "", _is_personal)
        ]}
    with db_lock:
        c = db.cursor()
        if org_id and not _is_personal:
            _rc_rows = list(_rt.read_all_any("runtime_credentials_by_org", (org_id,)))
            _seen_ids = {r[0] for r in _rc_rows}
            _rc_rows.extend(r for r in _own_rows if r[0] not in _seen_ids)
        else:
            _rc_rows = [
                r for r in (_rt.read_all_any("runtime_credentials_list") or [])
                if str(r[3] or "").strip().lower() in ("global", "repo")
                or (str(r[3] or "").strip().lower() == "user"
                    and str(r[5] or "").strip() == _uname)]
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
                 "repo_key": r[9] or "",
                 "repo_keys": _keys})
        return {"credentials": _rc_out}

def _cleanup_scene_engine_runtime_ids(rid_list: list):
    from src.domains.runtime.public import cleanup_scene_engine_bindings
    cleanup_scene_engine_bindings(rid_list)


def _sb_revoke_cleanup(cid: int, owner_name: str = "") -> dict:
    result = {"deleted_templates": 0, "provider_deleted": False, "orphan_providers": 0}
    from src.kernel.session_manager import db, db_lock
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
            result["cred_type"] = "sandbox" if prov else "worker"
            if prov:
                provider_id = prov
                c.execute("SELECT COUNT(*) FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
                result["deleted_templates"] = c.fetchone()[0] or 0
                c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (provider_id,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
                _provider_repo.delete_provider_config(c, provider_id)
                try:
                    _rt.mark_cloud_sandboxes_orphaned_by_provider(provider_id)
                except Exception as _se:
                    log.warning(f"revoke-cleanup mark sandboxes orphaned failed: {_se}")
                result["provider_deleted"] = True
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
    return _revoke_runtime_credential_impl(cid, confirm=confirm, user=user, request=request)


def _revoke_runtime_credential_impl(cid: int, *, confirm: bool = False, user: dict = None, request: Request = None,
                                    admin_override: bool = False, operator: "int | str" = ""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_3cd287_f
        _ru_lib_3cd287 = _ru_lib_3cd287_f(foreign_only=True)
        if _ru_lib_3cd287 is not None:
            _row = _ru_lib_3cd287.read_one("runtime_credentials_3cd287", (cid,))
        else:
            _row = _rt.read_one_any("runtime_credential_owner_name", (cid,))
        if not _row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "凭据不存在"})
        _row_owner_name = (_row[0] or "") if _row else ""
        _revoke_tb_snap = None
        try:
            _revoke_tb_snap = _rt.runtime_credential_revoke_snapshot(cid)
        except Exception as _tbf_e:
            log.warning(f"revoke {cid}: tombstone snapshot fields unreadable: {_tbf_e}")
        _cred_type = "worker"
        try:
            _ct_row = _rt.read_one_any("runtime_credential_type_by_id", (cid,))
            _cred_type = ((_ct_row[0] if _ct_row else "") or "worker").lower()
        except Exception:
            _cred_type = "worker"
        _owner = _row[0] or ""
        if not admin_override and _owner != (user.get("username") or ""):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅凭据 owner 可吊销"})
        if _cred_type == "sandbox":
            try:
                from src.domains.mgmt import public as _mg_pids
                from src.domains.runtime import public as _rt_cnt
                _pids = _mg_pids.sandbox_provider_ids_by_credential(cid)
                try:
                    _rt_cnt.reconcile_stale_cloud_sandboxes(_pids)
                except Exception as _rc_e:
                    log.warning(f"revoke {cid}: stale reconcile failed (non-blocking): {_rc_e}")
                _active = _rt_cnt.cloud_sandboxes_active_count(_pids)
                if _active > 0 and not confirm:
                    raise HTTPException(status_code=409, detail={
                        "code": 409, "active_sandboxes": _active,
                        "message": f"当前有 {_active} 个活跃沙箱（任务未结束）"})
                if _active > 0 and confirm:
                    log.warning(f"revoke {cid}: FORCED with {_active} active sandbox(es) — "
                                f"platform sandboxes stay alive (orphaned) per v3 policy")
                    try:
                        from src.domains.mgmt.auth import audit as _c7_audit
                        _c7_audit.log_audit(
                            "runtime_credential_force_revoke",
                            operator_id=((user.get("id") if isinstance(user, dict) else 0) or 0)
                                        if not admin_override else operator,
                            ip=(request.client.host if request is not None and request.client else ""),
                            detail={"credential_id": cid, "active_sandboxes": _active,
                                    **({"admin_override": True} if admin_override else {})})
                    except Exception as _c7e:
                        log.warning(f"forced revoke audit failed for cred {cid}: {_c7e}")
            except HTTPException:
                raise
            except Exception as _gate_e:
                _msg = str(_gate_e)
                if "1146" in _msg or "doesn't exist" in _msg or "table" in _msg.lower():
                    log.warning(f"revoke gate: sandbox ledger unreadable for cred {cid} "
                                f"(fail-open): {_gate_e}")
                else:
                    log.info(f"revoke gate: active-count check failed for cred {cid} "
                             f"(zombie-row/judgement path, fail-open): {_gate_e}")
        from src.kernel.domain_read import runtime_lib as _rt_lib_purge
        _rt_purge = _rt_lib_purge(foreign_only=True)
        if _rt_purge is not None:
            _purged = _rt_purge.purge_runtime_credential(str(cid))
            _purged_rids = [int(x) for x in (_purged.get("rids") or [])]
            if _purged_rids:
                from src.domains.runtime.public import cleanup_scene_engine_bindings as _csb_purge
                _csb_purge(_purged_rids, commit=False)
            db.commit()
            log.info(f"revoke {cid} via lib: engines={_purged.get('engines')} "
                     f"sessions={_purged.get('sessions')} chat_sessions={_purged.get('chat_sessions')} "
                     f"caps={_purged.get('caps')}")
        else:
            _purged = _rt.purge_runtime_credential(str(cid))
            _purged_rids = [int(x) for x in (_purged.get("rids") or [])]
            if _purged_rids:
                _cleanup_scene_engine_runtime_ids(_purged_rids)
            log.info(f"revoke {cid}: engines={_purged.get('engines')} "
                     f"sessions={_purged.get('sessions')} chat_sessions={_purged.get('chat_sessions')} "
                     f"caps={_purged.get('caps')}")
    if _revoke_tb_snap and _revoke_tb_snap.get("token_hash"):
        try:
            from src.domains.insight.public import write_tombstone as _write_tb
            if _write_tb(cid, _revoke_tb_snap["token_hash"],
                         name=_revoke_tb_snap["name"],
                         device_name=_revoke_tb_snap["device_name"],
                         owner_name=_revoke_tb_snap["owner_name"],
                         org_id=_revoke_tb_snap["org_id"],
                         scope=_revoke_tb_snap["scope"],
                         owner_id=_revoke_tb_snap["owner_id"],
                         repo_key=_revoke_tb_snap["repo_key"]):
                log.info(f"revoke {cid}: credential tombstone recorded")
        except Exception as _tb_e:
            log.warning(f"revoke {cid}: tombstone write failed (non-blocking): {_tb_e}")
    _sb_cleanup = _sb_revoke_cleanup(cid, _row_owner_name)
    log.info(f"revoke {cid} sandbox cleanup: {_sb_cleanup}")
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
    from src.kernel.domain_read import runtime_lib as _runtime_lib_sync
    _rtl_sync = _runtime_lib_sync()
    if _rtl_sync is not None:
        tags = _rtl_sync.list_engine_tags(rid, enabled_only=True)
    else:
        tags = [r[0] for r in _rt.read_all_any("engine_cap_tags_sorted", (rid,))]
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
    from src.api.deps import assert_runtime_visible
    assert_runtime_visible(rid, user)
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
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    tag = (body.tag or "").strip().lower()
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
    try:
        from src.domains.runtime.public import role_tag_domain as _role_domain
        if tag not in _role_domain():
            return
        from src.domains.runtime.public import engine_cap_tag_exists as _tag_exists
        if not _tag_exists(rid, tag):
            return
    except Exception as _de:
        log.warning(f"engine tag guard pre-check failed (rid={rid} tag={tag}): {_de}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "ROLE_GUARD_UNAVAILABLE",
            "message": "暂时无法校验标签状态，已拒绝本次修改，请稍后重试",
        })
    try:
        from src.domains.runtime.public import removing_leaves_no_role as _no_role
        _empty = _no_role(rid, tag)
    except Exception as _ge:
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
    from src.kernel.session_manager import db, db_lock
    tag = tag.strip().lower()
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
    allow: int = 0
    actor: str = "any"
    require_changes: str = ""
    block_changes: str = ""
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
def list_event_action_filters(user: dict = Depends(require_admin)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(event_action_filter)").fetchall()]
            if "block_changes" in cols:
                c.execute("SELECT id, event_type, action, allow, actor, require_changes, block_changes, handle_side_effect, "
                          "priority, enabled FROM event_action_filter ORDER BY event_type, action")
                rows = c.fetchall()
            else:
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
def add_event_action_rule(body: EventActionFilterBody, user: dict = Depends(require_admin)):
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT 1 FROM event_action_filter WHERE event_type=? AND action=?", (body.event_type, body.action))
            if c.fetchone():
                raise HTTPException(status_code=409, detail={"code": 409, "message": "该事件/动作规则已存在"})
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
                             user: dict = Depends(require_admin)):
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
def delete_event_action_rule(rule_id: int, user: dict = Depends(require_admin)):
    from src.kernel.session_manager import db, db_lock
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
    code: str = ""
    verifyToken: str = ""


_RATE_LIMIT_ERROR_CODES = frozenset({"RATE_LIMITED", "IP_LIMITED"})
_SERVER_FAULT_ERROR_CODES = {
    "CODE_SEND_FAILED": 502,
    "CODE_STORE_FAILED": 503,
}


def _verification_failure(verdict: dict) -> HTTPException:
    """验证码发码失败 → HTTPException（限流 429 / 服务端故障 503）。

    状态码、detail 与响应头一律取自 ``auth.verification.send_failure_response``：
    同一 error_code 在内测申请与 auth 各发码入口必须同状态码。502 属网关语义的
    「上游无效响应」，浏览器与客户端都按不可重试处理，不能用来表达发信失败。
    """
    from src.domains.mgmt.auth import verification as auth_verification

    status, detail, headers = auth_verification.send_failure_response(verdict)
    return HTTPException(status_code=status, detail=detail, headers=headers or None)



_SUBMIT_WINDOW_SECONDS = 600
_SUBMIT_MAX_PER_IP = 20
_SUBMIT_MAX_PER_ACCOUNT = 5
_SUBMIT_HITS_MAX_KEYS = 4096
_submit_hits: "dict[str, list[float]]" = {}
_submit_hits_lock = threading.Lock()


def _submit_now() -> float:
    return time.time()


def _submit_guard(ip: str, account_key: str, ip_prefix: str = "ip") -> "dict | None":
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
    """内测申请邮箱验证码（Issue #4481）。"""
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
        return {"success": True, "email_configured": False}

    from src.domains.mgmt.auth.beta_apply_email import email_crypto_ready
    if not email_crypto_ready():
        ba_metrics.record_send_code("crypto_unavailable")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "CRYPTO_UNAVAILABLE",
            "message": "申请服务暂不可用（服务端未配置加密密钥），请联系管理员"})

    verdict = auth_verification.send_code(email, "beta_apply", get_client_ip(request))
    ba_metrics.record_send_code(ba_metrics.send_code_result_from_verdict(verdict))
    if not verdict.get("ok"):
        ba_metrics.record_send_code_failure(auth_verification.send_failure_reason(verdict))
        raise _verification_failure(verdict)
    return {"success": True, "email_configured": True}


@router.post("/beta-apply/check-account")
@audited
def beta_apply_check_account(body: BetaApplyCheckAccountBody, request: Request = None):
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
    ba_metrics.record_check(status if status in ba_metrics.CHECK_RESULTS else "unknown")
    return {"status": status, "provider": account_type}

@router.post("/beta-apply/submit")
@audited
def beta_apply_submit(body: BetaApplyBody, request: Request = None):
    import httpx
    from src.domains.mgmt.auth.client_ip import get_client_ip
    from src.kernel.config import ADMIN_CONSOLE_URL, ADMIN_BETA_APPLY_API_KEY
    from src.domains.mgmt.auth.email_service import is_email_configured
    from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy
    from src.domains.mgmt.auth import verification as auth_verification
    from src.kernel import beta_apply_metrics as ba_metrics

    if not ADMIN_CONSOLE_URL:
        ba_metrics.record_submit("not_configured")
        raise HTTPException(status_code=503, detail={"code": 503, "error_code": "BETA_APPLY_DISABLED",
                                                     "message": "内测申请服务未配置"})
    if not ADMIN_BETA_APPLY_API_KEY:
        ba_metrics.record_submit("not_configured")
        raise HTTPException(status_code=503, detail={"code": 503, "error_code": "BETA_APPLY_DISABLED",
                                                     "message": "内测申请服务未配置"})

    reason = (body.reason or "").strip()
    if not reason:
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
            try:
                from src.domains.mgmt.auth import audit as auth_audit
                auth_audit.log_audit(
                    "beta_apply_verify_accepted", user_id=0,
                    detail={"result": "accepted", "provider": account_type,
                            "login": auth_audit.mask_identifier(
                                (body.accountName or "").strip())})
            except Exception:
                pass
        else:
            if v_reason == "crypto_unavailable":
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
            except Exception:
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
                "verified": verified,
                "verifiedProvider": account_type if verified else "",
            },
            timeout=10.0
        )
    except httpx.TimeoutException:
        ba_metrics.record_submit("forward_failed")
        raise HTTPException(status_code=504, detail={"code": 504, "message": "内测申请服务超时"})
    except Exception as e:
        ba_metrics.record_submit("forward_failed")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"内测申请服务不可达: {e}"})

    try:
        data = resp.json()
    except Exception:
        data = {}
    payload = data if isinstance(data, dict) else {"raw": data}
    forwarded_ok = 200 <= int(getattr(resp, "status_code", 200) or 200) < 300 \
        and payload.get("success", True) is not False \
        and not payload.get("error")

    email_verified = False
    if forwarded_ok and email_configured:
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
    if forwarded_ok and verified:
        from src.domains.mgmt.auth.beta_apply_verify import consume_credential
        consume_credential((body.verifyToken or "").strip())

    payload.setdefault("success", forwarded_ok)
    payload["email_configured"] = bool(email_configured)
    payload["email_verified"] = email_verified
    payload["verified"] = bool(verified)
    ba_metrics.record_submit("ok" if forwarded_ok else "forward_failed")
    if not email_configured:
        payload.setdefault("email_verify_message", "当前未开启邮箱验证")
    return payload

def _cascade_pat_clear(user: dict, provider: str) -> dict:
    from src.domains.mgmt.auth.grape_account_db import (
        get_user_identities, delete_external_identity)
    from src.domains.platform.public import on_pat_deleted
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
    from src.domains.mgmt.user.db import delete_credential as _delete_credential
    _delete_credential(user["id"], provider, kind="pat")
    if ident is not None and not has_oauth:
        delete_external_identity(user["id"], provider, require_keep_one=False)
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
    try:
        on_pat_deleted(str(user["id"]), str(provider))
    except Exception as _e:
        log.warning(f"_cascade_pat_clear: platform-link hook skipped: {_e}")
    return {"oauth_kept": has_oauth}

def _pr_web_path_of(provider: str) -> str:
    from src.domains.mgmt.repo_web_urls import pr_path_segment
    return pr_path_segment(provider)


@router.get("/vcs/platforms", operation_id="settings_vcs_platforms",
            summary="List visible vcs platforms (builtin + configured)")
def list_vcs_platforms_public():
    from src.domains.platform.public import platform_descriptors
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
            "brand_color": row.get("brand_color") or "",
            "pr_web_path": _pr_web_path_of(provider),
        })
    return {"platforms": out}

_RECENT_MODELS_TTL = 300.0
_RECENT_MODELS_CACHE_MAX = 512
_recent_models_cache: dict[int, tuple[float, list[dict]]] = {}
_recent_models_cache_lock = threading.Lock()


def _recent_models_by_runtime(runtime_ids: list[int | None]) -> dict[int, list[dict]]:
    ids = sorted({int(rid) for rid in (runtime_ids or []) if rid})
    if not ids:
        return {}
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
        from src.domains.insight import public as _insight_public
        try:
            from src.kernel.gsb.provider import get_service as _gs
            _rows = _gs("insight").aggregate_llm_usage(_missing)
        except Exception as _ge:
            from src.kernel.config import log as _lg
            _lg.debug(f"settings: provider aggregate_llm_usage failed, fallback: {_ge}")
            _rows = _insight_public.aggregate_llm_usage(_missing)
        for eng_id, m_key, m_raw, cnt, last_used in _rows:
                model = _insight_public.effective_model(m_key, m_raw)[:120]
                if model == _insight_public.model_unknown():
                    continue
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

_LEGACY_PAT_FIELD_PROVIDERS = {"gitcode", "github"}

_RECENT_MODELS_TOP_N = 3



class SandboxTemplateBody(BaseModel):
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
    from src.domains.mgmt.routes.sandbox_admin import _require_admin as _sa_admin
    _sa_admin(user)



def _org_key(v) -> str:
    from src.kernel.org_scope import normalize_org_id

    return normalize_org_id(v)


def _org_unassigned(v) -> bool:
    return _org_key(v) == ""


def _sb_cred_brief_map() -> dict:
    try:
        rows = _rt.read_all_any("sandbox_provider_cred_brief_map", ())
        return {int(r[0]): ((r[1] or ""), (r[2] or ""), (r[3] or ""), (r[4] or ""), (r[5] or "")) for r in rows}
    except Exception as e:
        log.warning(f"sandbox cred brief map unavailable: {e}")
        return {}


def _sb_cred_report_owner(cred_id: int, user) -> bool:
    if (user.get("is_admin") or 0):
        return True
    try:
        row = _rt.read_one_any("runtime_credential_owner_name_by_id", (cred_id,))
        return bool(row and (row[0] or "") == (user.get("username") or ""))
    except Exception:
        return False


def _tpl_binding_rows_sql(n: int) -> str:
    return ("SELECT provider_id, engine_type, template_id, status "
            "FROM grape_t_engine_template_binding WHERE template_id IN ("
            + ",".join("?" * max(0, int(n))) + ")")


def _tpl_provider_creds_sql(n: int) -> str:
    return ("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
            "WHERE credential_id>0 AND provider_id IN ("
            + ",".join("?" * max(0, int(n))) + ")")


def _tpl_provider_cfg_creds_sql(n: int) -> str:
    return ("SELECT id, COALESCE(runtime_credential_id,0) "
            "FROM grape_t_sandbox_provider_config WHERE id IN ("
            + ",".join("?" * max(0, int(n))) + ")")


def _template_engine_visibility(user: dict, is_admin: bool, is_cloud_worker: bool):
    if is_admin or is_cloud_worker:
        return lambda _cid: True
    uname = str((user or {}).get("username") or "")
    uid = (user or {}).get("id")
    user_repos = set()
    try:
        from src.domains.mgmt.user import db as _user_db
        if uid:
            user_repos = {r["full_name"] for r in (_user_db.get_user_repos(uid) or [])}
    except Exception as exc:
        log.warning(f"template binding visibility repo lookup failed: {exc}")
    visible = _make_visible_credential_fn(uname, user_repos)
    return lambda cid, cinfo: bool(visible(
        cid, cinfo.get("scope", ""), cinfo.get("owner_name", ""),
        cinfo.get("owner_id", ""), cinfo.get("repo_key", ""), ()))


def _load_template_binding_rows(rows: list):
    from src.kernel.bulk_read import reader
    _tpl_provider_pids = sorted({
        str(r.get("provider_id")) for r in rows if r.get("provider_id")
    })
    if not _tpl_provider_pids:
        return None
    _tpl_prov_cred = _sb_provider_credential_ids(_tpl_provider_pids)
    _tpl_pid_cred = {
        str(pid): _sb_cred_id_int(_tpl_prov_cred.get(str(pid), 0))
        for pid in _tpl_provider_pids
    }
    _tpl_pid_creds: dict = {}
    for pid, cid in _tpl_pid_cred.items():
        if cid:
            _tpl_pid_creds.setdefault(pid, set()).add(cid)
    _tpl_ids = sorted({r.get("id") for r in rows if r.get("id") is not None})
    _bind_rows = []
    with reader() as c:
        c.execute(_tpl_provider_creds_sql(len(_tpl_provider_pids)),
                  tuple(_tpl_provider_pids))
        for _pid0, _cid0 in (c.fetchall() or []):
            _cid_i = _sb_cred_id_int(_cid0)
            if _cid_i:
                _tpl_pid_creds.setdefault(str(_pid0), set()).add(_cid_i)
        c.execute(_tpl_provider_cfg_creds_sql(len(_tpl_provider_pids)),
                  tuple(_tpl_provider_pids))
        for _pid0, _cid0 in (c.fetchall() or []):
            _cid_i = _sb_cred_id_int(_cid0)
            if _cid_i:
                _tpl_pid_creds.setdefault(str(_pid0), set()).add(_cid_i)
        if _tpl_ids:
            c.execute(_tpl_binding_rows_sql(len(_tpl_ids)), tuple(_tpl_ids))
            _bind_rows = c.fetchall() or []
    return {
        "provider_ids": _tpl_provider_pids,
        "pid_cred": _tpl_pid_cred,
        "pid_creds": _tpl_pid_creds,
        "template_ids": _tpl_ids,
        "binding_rows": _bind_rows,
    }


def _aggregate_template_runtime_candidates(allowed_cred_ids: list,
                                            binding_engine_names: list) -> dict:
    from src.domains.runtime.engine.instances import canonical_engine_of_runtime
    from src.domains.runtime.public import derive_runtime_health, parse_dt
    _cred_rows = _rt.template_engine_credentials_by_ids(allowed_cred_ids)
    _rt_rows = (_rt.template_engine_runtimes_by_credentials(
        allowed_cred_ids, binding_engine_names)
        if binding_engine_names else [])
    _cred_info = {}
    for r in _cred_rows:
        _cred_info[int(r[0])] = {
            "name": r[1] or "", "device_name": r[2] or "",
            "status": r[3] or "", "cred_type": r[4] or "worker",
            "scope": (r[5] if len(r) > 5 else "") or "",
            "owner_name": (r[6] if len(r) > 6 else "") or "",
            "owner_id": (r[7] if len(r) > 7 else "") or "",
            "repo_key": (r[8] if len(r) > 8 else "") or "",
        }
    _engine_rts: dict = {}
    for _rid, _rname, _rcid, _rstatus, _rhealthy, _rinst, _rlast, _rdet in _rt_rows:
        if _rdet:
            continue
        _rkey = (canonical_engine_of_runtime(_rname, None) or str(_rname or "")).lower()
        _rhealth = derive_runtime_health(_rstatus, _rlast, None)
        _eff = (_rhealth == "online" and bool(_rhealthy) and bool(_rinst)
                and (_cred_info.get(int(_rcid or 0), {}).get("status") == "active"))
        _engine_rts.setdefault(_rkey, []).append({
            "id": _rid, "credential_id": int(_rcid or 0),
            "effective": bool(_eff),
            "last_seen_at": _rlast or "",
            "_ts": parse_dt(_rlast) or 0.0,
        })
    return {"cred_info": _cred_info, "engine_rts": _engine_rts}


def _collect_template_binding_context(rows: list, user: dict, is_admin: bool,
                                      is_cloud_worker: bool):
    _bind_data = _load_template_binding_rows(rows)
    if _bind_data is None:
        return None
    _tpl_pid_cred = _bind_data["pid_cred"]
    _tpl_pid_creds = _bind_data["pid_creds"]
    _bind_rows = _bind_data["binding_rows"]
    _allowed_cred_ids = sorted({
        int(cid) for creds in _tpl_pid_creds.values() for cid in creds
    })
    _binding_engine_names = sorted({
        str(_et).strip() for _pid, _et, _tid, _bst in _bind_rows
        if str(_et or "").strip()
    })
    _runtime_data = _aggregate_template_runtime_candidates(
        _allowed_cred_ids, _binding_engine_names)
    _tpl_cred_info = _runtime_data["cred_info"]
    _tpl_engine_rts = _runtime_data["engine_rts"]
    _visible_cred = _template_engine_visibility(user, is_admin, is_cloud_worker)

    def _cred_visible(cid) -> bool:
        cinfo = _tpl_cred_info.get(int(cid or 0))
        if not cinfo:
            return False
        if is_admin or is_cloud_worker:
            return True
        return _visible_cred(int(cid or 0), cinfo)

    _tpl_id_set = set(_bind_data["template_ids"])
    _bind_map = {}
    for _pid, _et, _tid, _bst in _bind_rows:
        if _tid in _tpl_id_set:
            _bind_map.setdefault(_tid, []).append(
                {"provider_id": str(_pid or ""), "engine_type": _et or "",
                 "status": _bst or ""})
    return {
        "pid_cred": _tpl_pid_cred,
        "pid_creds": _tpl_pid_creds,
        "cred_info": _tpl_cred_info,
        "engine_rts": _tpl_engine_rts,
        "bind_map": _bind_map,
        "cred_visible": _cred_visible,
    }


def _build_bound_engine_summaries(rows: list, ctx: dict) -> None:
    from src.domains.runtime.engine.instances import (
        canonical_engine_of_runtime, engine_display_name)
    _tpl_pid_cred = ctx["pid_cred"]
    _tpl_pid_creds = ctx["pid_creds"]
    _tpl_cred_info = ctx["cred_info"]
    _tpl_engine_rts = ctx["engine_rts"]
    _bind_map = ctx["bind_map"]
    _cred_visible = ctx["cred_visible"]
    for r in rows:
        _tpl_pid = str(r.get("provider_id") or "")
        _allowed_creds = _tpl_pid_creds.get(_tpl_pid, set())
        _bindings = _bind_map.get(r.get("id", 0), [])
        _engines = [b["engine_type"] for b in _bindings]
        r["engines"] = json.dumps(_engines) if _engines else "[]"
        _summaries = []
        for b in _bindings:
            _et = b["engine_type"]
            _key = (canonical_engine_of_runtime(_et, None) or _et).lower()
            _candidates = [
                x for x in _tpl_engine_rts.get(_key, [])
                if x["credential_id"] in _allowed_creds and _cred_visible(x["credential_id"])
            ]
            _rts = sorted(_candidates,
                          key=lambda x: (1 if x["effective"] else 0,
                                         x["_ts"], x["id"]), reverse=True)
            _pick = _rts[0] if _rts else None
            _cid_fallback = _tpl_pid_cred.get(_tpl_pid, 0)
            _cid_source = int((_pick or {}).get("credential_id") or 0)
            if not _cid_source and _cid_fallback and _cid_fallback in _allowed_creds \
                    and _cred_visible(_cid_fallback):
                _cid_source = _cid_fallback
            _cinfo = _tpl_cred_info.get(_cid_source, {})
            _eff = bool((_pick or {}).get("effective"))
            _summaries.append({
                "engine": _et,
                "engine_name": engine_display_name(_et),
                "source_device": _cinfo.get("device_name", ""),
                "source_credential": _cinfo.get("name", ""),
                "effective": _eff,
                "template_probe_status": str(r.get("probe_status") or ""),
                "binding_status": b["status"],
                "state": ("effective" if _eff else
                          ("offline" if _pick else "unbound")),
            })
        r["bound_engines"] = _summaries


def _build_template_bound_engines(rows: list, user: dict, is_admin: bool,
                                  is_cloud_worker: bool) -> None:
    if not rows:
        return
    _ctx = _collect_template_binding_context(rows, user, is_admin, is_cloud_worker)
    if _ctx is None:
        for r in rows:
            r["bound_engines"] = []
        return
    _build_bound_engine_summaries(rows, _ctx)


@router.get("/sandbox-templates", operation_id="settings_sandbox_templates_list", summary="List sandbox templates")
def list_sandbox_templates(request: Request, provider: str = "", provider_id: str = "",
                           q: str = "", page: int = 1, page_size: int = 20,
                           runtime: int = 0, published_only: int = 0):
    from src.api.deps import get_current_user_or_api_key_or_admin, _extract_api_token
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_PREFIX, API_KEY_PREFIX
    from src.kernel.session_manager import db, db_lock
    import hashlib
    
    token = _extract_api_token(request) if request else ""
    if not token:
        raise HTTPException(status_code=401, detail={"code": 401, "message": "Not logged in"})
    _user: dict = {}
    _is_admin = False
    
    _is_cloud_worker = False
    if token.startswith("rta_"):
        _sha = hashlib.sha256(token.encode()).hexdigest()
        row = _rt.read_one_any("runtime_credential_scope_by_token", (_sha,))
        if not row:
            raise HTTPException(status_code=401, detail={"code": 401, "message": "Invalid runtime credential"})
        _is_cloud_worker = True
        _rt_cred_id = row[0]
    else:
        _user = get_current_user_or_api_key_or_admin(request) or {}
        _is_admin = _is_platform_admin(_user)
        _rt_cred_id = 0
    q = (q or "").strip()
    search_conditions = []
    search_params = []
    if q:
        search_conditions.append("(name LIKE ? OR description LIKE ?)")
        search_kw = f"%{q}%"
        search_params.extend([search_kw, search_kw])
    if provider_id:
        search_conditions.append("provider_id=?")
        search_params.append(provider_id)
    if provider_id and not _is_cloud_worker and not _is_admin:
        from src.kernel.bulk_read import reader as _reader
        with _reader() as _c:
            _provider_exists = bool(_provider_repo.provider_row(_c, provider_id, ("id",)))
        if not _provider_exists:
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "PROVIDER_NOT_FOUND",
                "message": "provider not found"})
        if not _provider_visible_to_user(provider_id, _user):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "PROVIDER_NOT_VISIBLE",
                "message": "provider is not visible to this user"})
    if not _is_cloud_worker and not _is_admin:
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
    _USER_TPL_COLS = ("id, template_id, provider_id, name, description, review_status, "
                      "source_status, probe_status, probe_error, enabled, created_at, updated_at")
    _WORKER_TPL_COLS = ("t.id, t.template_id, t.provider_id, t.name, t.description, "
                        "t.engines, t.preinstalled, t.disk_size_mb, t.enabled, "
                        "t.review_status, t.source_status, t.probe_status, t.probe_error, "
                        "t.template_uid, t.created_at, t.updated_at")
    
    from src.kernel.bulk_read import reader
    with reader() as c:
        if _is_cloud_worker:
            _owned_pids: set = set()
            if _rt_cred_id:
                _owned_pids = {str(_p) for _p in
                               _provider_repo.provider_ids_by_credential(c, _rt_cred_id)}
                _owned_pids |= {str(_p) for _p in
                                _provider_repo.provider_ids_by_runtime_credential(
                                    c, _rt_cred_id)}
            if provider_id:
                if str(provider_id) not in _owned_pids:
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
                _owned_list = sorted(_owned_pids)
                _mapped_where = ("pc.id IN (" + ",".join("?" * len(_owned_list)) + ")"
                                 if _owned_list else "1=0")
                base_where = ("WHERE (pc.enabled IS NULL OR pc.enabled=1) AND t.enabled=1 "
                              f"AND (pc.runtime_credential_id=? OR {_mapped_where})")
                base_params = [_rt_cred_id, *_owned_list]
            else:
                base_where = "WHERE (pc.enabled IS NULL OR pc.enabled=1) AND t.enabled=1"
                base_params = []
            # Worker 只展开仍存在于平台、且当前可用的模板；扫描标记 missing/failed
            # 的模板不再注册引擎，避免建箱必然失败。
            base_where += " AND COALESCE(t.source_status,'') NOT IN ('missing','failed')"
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
            full_where = search_where.replace(" AND ", "WHERE ", 1) if search_where else ""
            full_params = list(search_params)
            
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
    if rows:
        _provider_ids = set(r.get("provider_id", 0) for r in rows if r.get("provider_id"))
        if _provider_ids:
            with reader() as c:
                _spc_rows = _provider_repo.provider_rows_by_ids(c, _provider_ids)
            _brief = _sb_cred_brief_map()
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
        _build_template_bound_engines(rows, _user, _is_admin, _is_cloud_worker)
    from src.domains.mgmt.sandbox_template_model import apply_template_model as _apply_tpl_model
    rows = [_apply_tpl_model(r) for r in rows]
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
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        prow = _provider_repo.provider_row(c, body.provider_id, ("platform",))
        if not prow:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        _provider_cred = _sb_provider_credential_id(body.provider_id, cursor=c)
        if not (_provider_cred and _sb_cred_report_owner(_provider_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        _brief = _sb_cred_brief_map()
        _provider_name = (_brief.get(int(_provider_cred), ("",))[0] if _provider_cred else "") or body.provider or ""
        from src.domains.mgmt.sandbox_templates import (
            sandbox_provider_scope as _sb_provider_scope,
            sandbox_template_visibility_for_scope as _sb_visibility_for_scope,
        )
        _visibility = _sb_visibility_for_scope(_sb_provider_scope(body.provider_id, cursor=c))
        from src.kernel.sandbox_uid import new_row_uid as _nru_tpl
        tpl_id = _nru_tpl()
        from src.domains.mgmt import public as _mg_pub_del
        from src.kernel.db_errors import DB_ERRORS
        try:
            _mg_pub_del.clear_sandbox_template_tombstone(body.provider_id, body.template_id, cursor=c)
        except DB_ERRORS as _cte:  # 旧库无墓碑表时保持可建
            log.warning(f"create template tombstone clear skipped: {_cte}")
        c.execute(
            "INSERT INTO grape_t_sandbox_templates (id, name, provider_id, template_id, alias, description, "
            "engines, preinstalled, disk_size_mb, enabled, template_uid, source, review_status, "
            "visibility, created_at, updated_at, created_by, updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tpl_id, body.name, body.provider_id, body.template_id, body.alias, body.description,
             "[]", body.preinstalled, body.disk_size_mb, 1, _nru_tpl(),
             "manual", "published", _visibility,
             _now, _now, user.get("username", ""), user.get("username", "")))
        db.commit()
    _enqueue_template_check(tpl_id)
    return {"status": "created", "id": tpl_id}


@router.put("/sandbox-templates/{tpl_id}", operation_id="settings_sandbox_template_update", summary="Update sandbox template")
@audited
def update_sandbox_template(tpl_id: str, body: SandboxTemplateBody, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        tpl_row = c.fetchone()
        if not tpl_row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        _cur_tid = tpl_row[1] or ""
        if (body.template_id or "") != _cur_tid:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"template_id 不可修改（库内: {_cur_tid}，请求: {body.template_id}）。"
                           f"如需更换请删除后重新登记"})
        prow = _provider_repo.provider_row(
            c, tpl_row[0] or body.provider_id, ("platform",))
        _provider_cred = _sb_provider_credential_id(
            tpl_row[0] or body.provider_id, cursor=c)
        if not (_provider_cred and _sb_cred_report_owner(_provider_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        _brief = _sb_cred_brief_map()
        _provider_name = (_brief.get(int(_provider_cred), ("",))[0] if _provider_cred else "") or body.provider or ""
        c.execute(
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
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        tpl_row = c.fetchone()
        if not tpl_row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        _provider_cred = _sb_provider_credential_id(tpl_row[0], cursor=c)
        if not (_provider_cred and _sb_cred_report_owner(_provider_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        from src.domains.mgmt import public as _mg_pub_del
        from datetime import datetime as _dt, timezone as _tz
        _now_del = _dt.now(_tz.utc).isoformat()
        from src.kernel.db_errors import DB_ERRORS
        try:
            _mg_pub_del.record_sandbox_template_tombstone(
                str(tpl_row[0] or ""), str(tpl_row[1] or ""),
                created_by=str(user.get("username") or ""), now=_now_del, cursor=c)
        except DB_ERRORS as _tomb_e:  # 墓碑写失败不阻断删除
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
    from src.kernel.session_manager import db, db_lock
    q = (q or "").strip()
    search_where = ""
    use_paging = page_size and page_size > 0
    from src.kernel.bulk_read import reader
    _brief = _sb_cred_brief_map()
    _me = (user.get("username") or "")
    with reader() as c:
        _all_rows = _provider_repo.provider_list_rows(c)
    _cred_id_map = _sb_provider_credential_ids([str(r[0]) for r in _all_rows])
    def _vis(r):
        cid = _sb_cred_id_int(_cred_id_map.get(str(r[0]), 0))
        if not cid:
            return True
        b = _brief.get(int(cid))
        if b is None:
            return True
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
    _is_admin = _is_platform_admin(user)
    result = []
    for r in rows:
        extra = json.loads(r[4]) if r[4] else {}
        cid = _sb_cred_id_int(_cred_id_map.get(str(r[0]), 0))
        b = _brief.get(int(cid)) if cid else None
        _is_system = (cid == 0)
        _cred_missing = bool(cid and b is None)
        _scope = ((b[1] if b else "") or ("global" if (_is_system or _cred_missing) else ""))
        _mask_global = ((_scope == "global" or _cred_missing)
                        and not _is_admin)
        result.append({
            "id": r[0], "name": ((r[9] or "") or (b[0] if b else "")),
            "platform": r[1], "endpoint": ("" if _mask_global else r[2]),
            "api_key": "***" if r[3] else "",
            "extra_config": ({} if _mask_global else extra),
            "enabled": r[5], "scope": _scope,
            "user_id": (b[3] if b else ""),
            "repo_key": (b[4] if b else ""), "max_sandboxes": r[6] or 10,
            "updated_at": str(r[7]) if r[7] else "",
            "runtime_credential_id": (0 if (_cred_missing or not _is_admin)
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
    if max_sandboxes < 1 or (_MAX_SANDBOXES_CAP and max_sandboxes > _MAX_SANDBOXES_CAP):
        max_sandboxes = 10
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
        raise HTTPException(status_code=410, detail={"code": 410, "message": "Provider 只能通过生成沙箱凭据创建（手工创建已废弃）"})


@router.put("/sandbox-providers/{provider_id}", operation_id="settings_sandbox_provider_update",
             summary="Update a sandbox provider")
@audited
def update_sandbox_provider(provider_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = _provider_repo.provider_row(c, provider_id, ("api_key_enc", "endpoint"))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        _old_key = row[0]
        _old_endpoint = row[1]
        _sb_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_sb_cred and _sb_cred_report_owner(_sb_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})

        endpoint = (body.get("endpoint") or "").strip()
        if not endpoint:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "endpoint 不能为空"})

        _prow = _provider_repo.provider_row(c, provider_id, ("platform", "extra_config"))
        platform = _prow[0]
        try:
            _p1_stored_extra = json.loads(_prow[1] or "{}")
        except Exception:
            _p1_stored_extra = {}
        if not isinstance(_p1_stored_extra, dict):
            _p1_stored_extra = {}
        _p1_relay_key_id = str(_p1_stored_extra.get("relay_key_id") or "").strip()
        _p1_api_key_input = body.get("api_key")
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


        enabled_val = body.get("enabled")
        max_sandboxes = int(body.get("max_sandboxes", 10))
        if max_sandboxes < 1 or (_MAX_SANDBOXES_CAP and max_sandboxes > _MAX_SANDBOXES_CAP):
            max_sandboxes = 10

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
        from src.domains.mgmt.public import requeue_provider_validation
        requeue_provider_validation(provider_id, int(_sb_cred or 0),
                                    created_by=str(user.get("username") or ""))
    return {"message": "Provider 已更新"}


@router.put("/sandbox-providers/{provider_id}/toggle", operation_id="settings_sandbox_provider_toggle",
             summary="Toggle a sandbox provider")
@audited
def toggle_sandbox_provider(provider_id: str, body: dict, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = _provider_repo.provider_row(c, provider_id, ("id",))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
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
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT t.provider_id FROM grape_t_sandbox_templates t "
            "LEFT JOIN grape_t_sandbox_provider_config pc ON pc.id = t.provider_id WHERE t.id=?",
            (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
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
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = _provider_repo.provider_row(
            c, provider_id,
            ("runtime_credential_id", "platform", "endpoint", "api_key_enc",
             "extra_config", "max_sandboxes"))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
        _health_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_health_cred and _sb_cred_report_owner(_health_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
    _brief = _sb_cred_brief_map()
    _cred_name = (_brief.get(int(_health_cred), ("",))[0] if _health_cred else "")

    prov = {"runtime_credential_id": _health_cred, "name": _cred_name, "platform": row[1],
            "endpoint": row[2], "api_key_enc": row[3], "extra_config": row[4],
            "max_sandboxes": row[5] or 10}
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
        _bind_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_bind_cred and _sb_cred_report_owner(_bind_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        from src.domains.mgmt import public as _mg_pub_bind
        _mg_pub_bind.bind_manual_sandbox_template_binding(
            provider_id, engine_type, tpl_id, _now,
            clear_suppression=True, cursor=c)
        db.commit()
    return {"message": "引擎已绑定"}


@router.delete("/sandbox-templates/{tpl_id}/bind-engine/{engine_type}", operation_id="settings_unbind_engine",
                summary="Unbind engine from template")
@audited
def unbind_engine(tpl_id: str, engine_type: str, user: dict = Depends(require_no_session_token)):
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        provider_id = row[0]
        _unbind_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_unbind_cred and _sb_cred_report_owner(_unbind_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
        from src.domains.mgmt import public as _mg_pub_unbind
        _mg_pub_unbind.unbind_sandbox_template_binding(
            provider_id, engine_type, tpl_id,
            datetime.now(timezone.utc).isoformat(),
            created_by=str(user.get("username") or ""), cursor=c)
        db.commit()
    return {"message": "引擎已解绑"}

from src.domains.mgmt.routes.sandbox_template_probe import (
    probe_sandbox_template, router as _sandbox_template_probe_router)

router.include_router(_sandbox_template_probe_router)

@router.post("/sandbox-providers/{provider_id}/scan-templates", operation_id="settings_sandbox_provider_scan_templates",
             summary="Scan platform templates and import new ones")
@audited
def scan_sandbox_templates(provider_id: str, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        prow = _provider_repo.provider_row(c, provider_id, ("platform",))
        _scan_cred = _sb_provider_credential_id(provider_id, cursor=c)
    if not prow:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Provider 不存在"})
    if not (_scan_cred and _sb_cred_report_owner(_scan_cred, user)):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})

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
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT t.template_id, t.provider_id, spc.platform "
            "FROM grape_t_sandbox_templates t LEFT JOIN grape_t_sandbox_provider_config spc ON spc.id = t.provider_id "
            "WHERE t.id=?", (tpl_id,))
        row = c.fetchone()
        _check_cred = _sb_provider_credential_id(row[1], cursor=c) if row else 0
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
    if not (_check_cred and _sb_cred_report_owner(_check_cred, user)):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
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
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_templates SET last_check_at=?, last_check_status=?, last_check_error=? WHERE id=?",
                  (_now, result["status"], result["error"], tpl_id))
        db.commit()
    return result


def _enqueue_template_check(tpl_id: str) -> None:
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
    except Exception as _e:
        log.debug(f"template auto check enqueue skipped tpl={tpl_id}: {_e}")


def _provider_config_from_db(platform: str, provider_id: str | None = None) -> dict | None:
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




def _validate_extra_config(platform: str, extra: dict) -> dict:
    from src.domains.runtime.public import validate_sandbox_provider_extra_config
    try:
        return validate_sandbox_provider_extra_config(platform, extra or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})


@router.get("/sandbox-provider-configs", operation_id="settings_provider_configs",
            summary="List sandbox provider configs",
            description="Lists all sandbox provider configs. api_key is masked (***).")
def list_provider_configs(user: dict = Depends(require_no_session_token)):
    from src.kernel.bulk_read import reader
    with reader() as c:
        rows = _provider_repo.provider_config_rows(c)
    _is_admin = _is_platform_admin(user)
    _cred_map = _sb_provider_credential_ids([str(r.get("id") or "") for r in rows])
    if not _is_admin:
        rows = [r for r in rows
                if _provider_config_owner_visible(r.get("id"), user)]
    _brief = _sb_cred_brief_map()
    result = []
    for r in rows:
        extra = json.loads(r["extra_config"]) if r["extra_config"] else {}
        _cid = int(_cred_map.get(str(r.get("id") or ""), 0) or 0)
        result.append({
            "id": r["id"],
            "provider": r["platform"],
            "name": (_brief.get(int(_cid), ("",))[0] if _cid else "") or "",
            "endpoint": (r["endpoint"] if _is_admin else ""),
            "api_key": "***" if r["api_key_enc"] else "",
            "extra_config": (extra if _is_admin else {}),
            "enabled": r["enabled"],
            "updated_at": str(r["updated_at"]) if r["updated_at"] else "",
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
        row = _provider_repo.provider_row_by_platform(c, provider, ("id", "api_key_enc"))
        enabled_val = body.get("enabled")
        if row:
            api_key_plain = body.get("api_key")
            if api_key_plain is not None:
                api_key_enc = encrypt(api_key_plain) if api_key_plain else ""
            else:
                api_key_enc = row[1]
            _upd = {"endpoint": endpoint, "api_key_enc": api_key_enc,
                    "extra_config": extra_json, "updated_by": user["username"]}
            if enabled_val is not None:
                _upd["enabled"] = 1 if enabled_val else 0
            _provider_repo.update_provider_config(c, row[0], **_upd)
        else:
            raise HTTPException(status_code=404, detail={
                "code": 404,
                "message": f"provider 配置不存在: {provider}；请先通过平台凭据创建 Provider 后再更新",
            })
        db.commit()
    log.info(f"provider config updated: user={user['username']} provider={provider}")
    return {"provider": provider, "message": "配置已更新"}



def _validate_platform(platform: str) -> str:
    from src.domains.runtime.public import get_cloud_platforms
    supported = get_cloud_platforms()
    if platform not in supported:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"platform 必须为 {supported}"})
    return platform


@router.get("/sandbox-platforms", operation_id="settings_sandbox_platforms",
            summary="List supported sandbox platforms",
            description="Returns supported platform names and their extra_config fields. Driven by backend registry + Pydantic models, no hardcoding.")
def list_sandbox_platforms(user: dict = Depends(require_no_session_token_or_admin)):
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
            "manifest": getattr(adapter, "MANIFEST", None),
        })
    return {"platforms": platforms}


@router.get("/sandbox-engines", operation_id="settings_sandbox_engines",
            summary="List supported sandbox engines",
            description="Returns engine types supported by cloud sandbox orchestration (driven by ENGINE_REGISTRY, no hardcoding).")
def list_sandbox_engines(user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import engine_plugins_info
    return {"engines": engine_plugins_info()}


class LLMCredentialBody(BaseModel):
    provider: str = "custom"
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    engine_type: str = "common"


def _require_repo_llm_admin(repo_key: str, user: dict):
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
    if user.get("role", "") == "admin":
        return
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




def _settings_write_error_response(request: Request, exc: BaseException, *, default_message: str) -> HTTPException:
    """settings 域写路径异常按类型映射为结构化错误体，由全局异常处理器统一记录 ERROR 日志。

    ``EncryptionKeyUnavailable`` 属服务端配置缺失（配置后即恢复），映射 503 + Retry-After；
    其余异常映射 500，响应只带稳定 error_code 与通用 message，异常原文仅进服务端日志。
    """
    from src.api.exception_handlers import request_id, retry_after_s
    from src.kernel.crypto import EncryptionKeyUnavailable
    rid = request_id(request)
    if isinstance(exc, EncryptionKeyUnavailable):
        retry_after = retry_after_s()
        return HTTPException(status_code=503, headers={"Retry-After": str(retry_after)}, detail={
            "code": 503,
            "error_code": "ENCRYPTION_KEY_UNAVAILABLE",
            "retry_after_s": retry_after,
            "request_id": rid,
            "message": "LLM 凭据加密密钥未配置（GRAPE_DB_ENCRYPTION_KEY 环境变量或 "
                       "configs/crypto.json），无法保存凭据；请配置后重试。"
        })
    return HTTPException(status_code=500, detail={
        "code": 500,
        "error_code": "SETTINGS_WRITE_FAILED",
        "request_id": rid,
        "message": default_message,
    })


@router.post("/llm-credentials/repo", operation_id="settings_repo_llm_credential_upsert",
             summary="Create or update repo LLM credential")
@audited
def upsert_repo_llm_credential(body: RepoLLMCredentialBody, request: Request,
                               user: dict = Depends(require_no_session_token)):
    from src.kernel.crypto import encrypt
    from src.kernel.db_lock_metrics import LockAcquireTimeout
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
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT id, api_key_enc FROM grape_t_repo_llm_credentials WHERE repo_key=? AND engine_type=?",
                            (repo_key, body.engine_type)).fetchone()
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
    except HTTPException:
        raise
    except LockAcquireTimeout:
        raise
    except Exception as e:
        raise _settings_write_error_response(request, e, default_message="保存仓库 LLM 凭据失败") from e
    return {"id": rid, "message": "仓库 LLM 凭据已保存"}


@router.put("/llm-credentials/repo/{cred_id}/toggle", operation_id="settings_repo_llm_credential_toggle")
@audited
def toggle_repo_llm_credential(cred_id: str, body: dict, user: dict = Depends(require_no_session_token)):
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
    from src.kernel.session_manager import db, db_lock
    _deleted, _repo_key = False, ""
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT repo_key FROM grape_t_repo_llm_credentials WHERE id=?", (cred_id,)).fetchone()
        if not row:
            _deleted = False
        else:
            _require_repo_llm_admin(row[0], user)
            _repo_key = row[0] or ""
            c.execute("DELETE FROM grape_t_repo_llm_credentials WHERE id=?", (cred_id,))
            db.commit()
            _deleted = True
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
def create_llm_credential(body: LLMCredentialBody, request: Request,
                          user: dict = Depends(require_no_session_token)):
    from src.kernel.crypto import encrypt
    from src.kernel.db_lock_metrics import LockAcquireTimeout
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone

    if not body.api_key.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API key 不能为空"})

    from src.domains.runtime.public import has_engine_type
    if body.engine_type != "common" and not has_engine_type(body.engine_type):
        raise HTTPException(400, detail={"code": 400, "message": f"invalid engine_type: {body.engine_type}"})

    VALID_PROVIDERS = {"openai", "azure", "deepseek", "zhipu", "moonshot", "qwen", "custom"}
    if body.provider not in VALID_PROVIDERS:
        raise HTTPException(400, detail={"code": 400, "message": f"unsupported provider: {body.provider}, must be one of: {', '.join(sorted(VALID_PROVIDERS))}"})

    _now = datetime.now(timezone.utc).isoformat()
    try:
        _enc = encrypt(body.api_key.strip())
        with db_lock:
            c = db.cursor()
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
    except HTTPException:
        raise
    except LockAcquireTimeout:
        raise
    except Exception as e:
        raise _settings_write_error_response(request, e, default_message="保存 LLM 凭据失败") from e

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
    from src.domains.runtime.public import engine_types
    types = [{"value": "common", "label": "通用（兜底）"}]
    for engine in engine_types():
        types.append({"value": engine, "label": engine})
    return {"engine_types": types}


@router.put("/llm-credentials/{cred_id}/toggle", operation_id="settings_llm_credential_toggle", summary="Toggle LLM credential", description="Enable/disable a user-owned LLM credential (owner only).")
@audited
def toggle_llm_credential(cred_id: str, body: dict, user: dict = Depends(require_no_session_token)):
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
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_llm_credentials WHERE id=? AND user_id=?", (cred_id, user["id"]))
        db.commit()
        if c.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "LLM 凭据不存在"})
    return {"status": "deleted"}
