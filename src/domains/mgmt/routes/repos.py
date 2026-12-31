from src.kernel.audit.decorators import audited
import concurrent.futures
import os
import re
import threading
import time
from datetime import datetime, timezone
from fastapi import APIRouter, Body, HTTPException, Depends, Request, Query
from pydantic import BaseModel, ConfigDict, Field
from src.kernel.config import log, WORKSPACE_DIR
from src.kernel.db_lock_metrics import LockAcquireTimeout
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
from src.api.deps import get_current_user_or_api_key, get_bot_token, get_user_token, get_user_token_with_refresh, get_user_token_for, get_user_github_token_with_refresh, require_admin, require_no_session_token, require_no_session_token_or_admin, require_org_member
from src.api.oauth_token import with_oauth_token
from src.kernel.auth_sdk.auth_token import is_takeover_session

from src.domains.mgmt.git_credential_grant import GIT_CREDENTIAL_TTL as _CREDENTIAL_TTL
from src.domains.mgmt.auth.audit import log_audit
from src.kernel import probe_stale_observability as _probe_stale_obs
from src.domains.mgmt.user.repo_ownership import (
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
from src.domains.mgmt.user.hosting_permission import (
    can_claim_orphan_hosting,
    can_repair_hosting,
)
from src.domains.mgmt.user.hosting_repair import (
    _repair_denied_message,
    _repair_preserve_host_user_id,
    _require_repair_hosting,
    _token_for_user_provider,
)
from src.kernel.vcs_token_metrics import record_auth_failure_safe
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile
from src.kernel.agent_identity_metrics import observe as _observe_agent_identity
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
from src.kernel.subgroup_routing import add_subgroup_routes
from src.kernel.markdown_truncate import DEFAULT_SUMMARY_CHARS, truncate_markdown

router = APIRouter(prefix="/api/repos", tags=["repos"])


REPOS_CACHE_TTL = 1800  # 列表缓存/角色快照过期阈值（既有配置，30 分钟）


def _vcs_snapshot_fresh(at: str, *, now=None, ttl: int = REPOS_CACHE_TTL) -> bool:
    """docs/issue-8322/spec.md 第 144 行：vcs_role 快照过期不得继续放行。"""
    raw = str(at or "").strip()
    if not raw:
        return False
    parsed = None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except Exception:
            return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    try:
        age = (cur - parsed).total_seconds()
    except Exception:
        return False
    return age <= ttl





from src.domains.mgmt import managed_repo_metadata as _managed_meta_refresh_mod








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




_MEMBER_REFRESH_WAIT_GRACE = 5.0


REPO_PROBE_INTERVAL = int(os.environ.get("REPO_PROBE_INTERVAL", "300") or 0)

PROBE_STALE_BATCH_DEFAULT = 2
PROBE_STALE_BATCH_MAX = 20
def _env_nonneg_int(name: str) -> int:
    try:
        raw = str(os.environ.get(name, "") or "").strip()
        value = int(raw) if raw else 0
        return value if value > 0 else 0
    except (TypeError, ValueError):
        return 0


def _resolve_probe_stale_batch(raw=None) -> int:
    if raw is None:
        raw = os.environ.get("PROBE_STALE_BATCH")
    try:
        value = int(raw) if raw not in (None, "") else PROBE_STALE_BATCH_DEFAULT
    except (TypeError, ValueError):
        value = PROBE_STALE_BATCH_DEFAULT
    return max(1, min(PROBE_STALE_BATCH_MAX, value))


PROBE_STALE_BATCH = _resolve_probe_stale_batch()





from src.domains.mgmt.user.host_status import (  
    TERMINAL as _HOST_STATUS_TERMINAL,
    
    apply_credential_health as _apply_push_credential_health,
    compose as _compose_host_status,
)


_probe_guard = threading.Lock()
_last_probe_ts: dict[int, float] = {}



_REFRESH_GUARD = threading.Lock()
_REFRESH_INFLIGHT: dict[tuple, threading.Event] = {}


def _repo_web_url(repo_key: str) -> str:
    from src.domains.mgmt.repo_web_urls import repo_url

    return repo_url(repo_key)


class RepoAction(BaseModel):
    full_name: str
    
    
    repo_key: str = ""
    provider: str = ""
    
    
    org_id: str = ""


class CreateRepoBody(BaseModel):
    name: str
    description: str = ""
    private: bool = False
    visibility: str = ""
    auto_init: bool = True
    default_branch: str = "main"
    org: str = ""
    host_after_create: bool = True
    provider: str = ""  
    owner: str = ""     
    path: str = ""      


class MigrateRepoBody(BaseModel):
    repo_key: str  
    target_owner: str  
    target_repo: str = ""  





def _default_token_provider_order() -> tuple[str, ...]:
    try:
        from src.domains.platform.public import hosting_providers

        return tuple(sorted(hosting_providers()))
    except Exception:
        return ()


def _get_user_provider_and_token(username: str, login_provider: str = "", user_id: int = 0) -> tuple[str, str]:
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
        
        return hits.pop() if len(hits) == 1 else ""
    except Exception:
        pass
    return ""




def _provider_from_user_repos(user: dict, full_name: str) -> str:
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






def _hosting_implemented_providers() -> frozenset:
    from src.domains.platform.public import hosting_providers
    return hosting_providers()





def _platform_links_read(uid):
    from src.domains.mgmt.auth.grape_account_db import list_platform_links as _lpl
    try:
        return _lpl(uid, read_only=True)
    except TypeError:
        return _lpl(uid)


def _repo_listable_providers() -> set:
    from src.domains.mgmt.user.repo_platform_binding import (
        PlatformScanError, listable_repo_providers,
    )
    try:
        return set(listable_repo_providers())
    except PlatformScanError as e:
        log.warning(f"repo platform directory unavailable: {e}")
        return set()


def _repo_key_matches(repo_key: str, provider: str) -> bool:
    from src.kernel.repo_key import parse_repo_key
    return parse_repo_key(repo_key or "")[0] == provider


def _credential_broken_label(reason: str) -> str:
    if reason in ("decrypt_failed", "parse_failed"):
        return "凭据无法解密（记录已损坏或密钥已变更）"
    return "登录授权已失效（无可用令牌）"


def _credential_broken_notice(broken_providers, broken_reason) -> dict:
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

    degraded: bool = False
    degraded_reasons: tuple = ()


def _fetch_and_cache(user_id: int, api_token: str, provider: str = "gitcode") -> list[dict]:
    from src.domains.mgmt.vcs import RepoCapability, create_provider
    prov = create_provider(provider)
    status: dict = {}
    if isinstance(prov, RepoCapability):
        repos, status = prov.fetch_repos_with_role_with_status(api_token)
    else:
        repos = prov.fetch_repos_with_role(api_token)
    if not repos:
        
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
    with _REFRESH_GUARD:
        event = _REFRESH_INFLIGHT.get(key)
    if event is None:
        return True
    return event.wait(timeout)


def _fetch_member_repos_parallel(user: dict, providers: list[str]):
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
        
        
        
        pool.shutdown(wait=False, cancel_futures=True)
    return all_repos, failed_providers, reauth_provider, fatal_errors, degraded_providers


def _merge_member_repos(cached: list[dict], all_repos: list[dict],
                        failed_providers: list[str],
                        degraded_providers: list[str] | None = None) -> list[dict]:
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
    _save_repos_with_self_heal(user, repos, providers, failed_providers,
                               "member repos", degraded_providers)


def _save_synced_repos(user: dict, repos: list[dict], providers: list[str],
                       failed_providers: list[str],
                       degraded_providers: list[str] | None = None) -> None:
    _save_repos_with_self_heal(user, repos, providers, failed_providers,
                               "sync repos", degraded_providers)


def _refresh_member_repos_cache(user: dict, providers: list[str]) -> None:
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


def vcs_role_is_host(provider: str, role: str, state: str) -> bool:
    if str(state or "").lower() != "ok":
        return False
    from src.domains.mgmt.vcs.capabilities import role_allows_host

    return role_allows_host(provider, role)


def _repo_vcs_role_allows(provider: str, role: str, state: str, is_admin: bool,
                          vcs_role_at: str = "", *, predicate, now=None) -> bool:
    _state = str(state or "").lower()
    if _state == "ok":
        if not _vcs_snapshot_fresh(vcs_role_at, now=now):
            return False
        return bool(predicate(provider, role))
    if _state in ("denied", "unknown", "none"):
        return False
    return bool(is_admin)


def _repo_vcs_can_host(provider: str, role: str, state: str, is_admin: bool,
                       vcs_role_at: str = "", *, now=None) -> bool:
    from src.domains.mgmt.vcs.capabilities import role_allows_host

    return _repo_vcs_role_allows(provider, role, state, is_admin, vcs_role_at,
                                 predicate=role_allows_host, now=now)


def _repo_vcs_is_repo_admin(provider: str, role: str, state: str, is_admin: bool,
                            vcs_role_at: str = "", *, now=None) -> bool:
    from src.domains.mgmt.vcs.capabilities import role_allows_admin

    return _repo_vcs_role_allows(provider, role, state, is_admin, vcs_role_at,
                                 predicate=role_allows_admin, now=now)


def _repo_vcs_snapshots(user_id: int) -> dict:
    try:
        from src.kernel.bulk_read import reader
        with reader("mgmt") as c:
            c.execute("SELECT repo_key, COALESCE(vcs_role,''), COALESCE(vcs_role_state,''), "
                      "COALESCE(vcs_role_at,'') FROM user_repos WHERE user_id=?", (user_id,))
            return {row[0]: (row[1] or "", row[2] or "", row[3] or "")
                    for row in c.fetchall()}
    except Exception as exc:
        log.warning(f"_repo_vcs_snapshots failed user={user_id}: {exc}")
        return {}


def _filter_repos(user_id: int, repos: list[dict], org_id: str = "", q: str = "") -> list[dict]:
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.repo_visibility import org_managed_repos
    repos = list(repos)
    favorites = user_db.get_user_repo_favorites(user_id) if user_id else {}
    _vcs_snapshots = _repo_vcs_snapshots(user_id) if user_id else {}
    managed = {}
    managed_org = {}
    managed_org_name = {}
    managed_status = {}
    managed_webhook_url = {}
    
    
    _UNKNOWN_ORG = object()
    _my_orgs = _member_org_ids(user_id)
    managed_org_display = {}
    managed_org_name_display = {}
    try:
        
        
        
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
        
        
        
        
        
        
        
        managed_org_display = {}
        managed_org_name_display = {}
        for _rk0, _oid0 in list(managed_org.items()):
            if _oid0 and str(_oid0) in _my_orgs:
                managed_org_display[_rk0] = _oid0
                managed_org_name_display[_rk0] = managed_org_name.get(_rk0, "")
            else:
                managed_org_display[_rk0] = ""
                managed_org_name_display[_rk0] = ""
    except Exception as e:  
        log.warning(f"_filter_repos managed lookup failed, failing closed: {e}")
        for r in user_db.get_all_managed_repos():
            managed[r["repo_key"]] = r["webhook_id"]
            managed_org[r["repo_key"]] = _UNKNOWN_ORG
            managed_org_name[r["repo_key"]] = ""
            managed_status[r["repo_key"]] = r.get("host_status", "") or ""
            managed_webhook_url[r["repo_key"]] = r.get("webhook_url", "") or ""
        managed_org_display = {}
        managed_org_name_display = {}
    
    
    _cred_states = {}
    try:
        _cred_states = user_db.managed_repo_credential_states(list(managed.keys()))
    except Exception as e:  
        log.warning(f"_filter_repos credential state failed: {e}")
    
    
    
    _health_keys = list(dict.fromkeys(
        to_repo_key(r.get("repo_key", "") or r.get("full_name", ""))
        for r in repos))
    _health_keys = [k for k in _health_keys if k and k in managed]
    _health_states = {}
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_bulk
        _health_states = push_credential_health_bulk(_health_keys)
    except Exception as e:  
        log.warning(f"_filter_repos push credential health failed: {e}")
    
    _wh_authority = user_db.get_webhook_url()
    result = []
    for r in repos:
        full_name = r.get("full_name", "")
        repo_key = to_repo_key(r.get("repo_key", "") or full_name)
        is_admin = r.get("is_admin", False)
        in_managed = repo_key in managed
        _cred = _cred_states.get(repo_key) if in_managed else None
        if _cred is not None:
            
            
            _cred_out = user_db.credential_state_fields(_cred)
            hosted = _cred_out["is_hosted"]
            cred_missing = _cred_out["credential_missing"]
        else:
            
            
            _cred_out = None
            hosted = in_managed and bool(managed.get(repo_key))
            cred_missing = False
        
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

        
        if in_managed and repo_org_id is _UNKNOWN_ORG:
            continue

        
        
        
        
        if in_managed and repo_org_id and org_id and repo_org_id != org_id:
            continue

        _prov = repo_key.split(":", 1)[0] if ":" in repo_key else ""
        _snap = _vcs_snapshots.get(repo_key)
        _vcs_role = (_snap[0] if _snap else str(r.get("vcs_role") or ""))
        _vcs_state = (_snap[1] if _snap else str(r.get("vcs_role_state") or ""))
        _vcs_at = (_snap[2] if _snap else str(r.get("vcs_role_at") or ""))
        _can_host = _repo_vcs_can_host(_prov, _vcs_role, _vcs_state, is_admin, _vcs_at)
        _is_repo_admin = _repo_vcs_is_repo_admin(_prov, _vcs_role, _vcs_state, is_admin, _vcs_at)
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
            "can_host_by_role": bool(_can_host),
            "is_repo_admin": bool(_is_repo_admin),
            "vcs_role": _vcs_role,
            "vcs_role_state": _vcs_state,
            "vcs_role_at": _vcs_at,
            "in_managed": in_managed,
            "is_joined": in_managed,
            "is_hosted": hosted,
            
            
            
            "credential_complete": (_cred_out["credential_complete"] if _cred_out else None),
            "missing": (list(_cred_out.get("missing") or []) if _cred_out else []),
            
            "credential_missing": cred_missing,
            "credential_missing_fields": (_cred_out["credential_missing_fields"]
                                          if _cred_out else []),
            "host_status": _host_status,
            
            
            "push_credential_health": _health_val,
            "expires_at": _health.get("expires_at") or "",
            "checked_at": _health.get("checked_at") or "",
            
            "webhook_state": (user_db.webhook_state_for_row(
                managed.get(repo_key) or 0,
                managed_webhook_url.get(repo_key, "") or "",
                _wh_authority,
                provider=user_db.webhook_authority_provider(repo_key)) if in_managed else ""),
            "created_at": r.get("created_at", "") or "",
            "org_id": (managed_org_display.get(repo_key, "") if in_managed else ""),
            "org_name": (managed_org_name_display.get(repo_key, "") if in_managed else ""),
            
            "is_favorite": repo_key in favorites,
            "favorite_at": favorites.get(repo_key, ""),
        })
    return _apply_favorite_order(_filter_by_query(result, q))


def _member_org_ids(user_id) -> set:
    from src.kernel.bulk_read import reader
    try:
        with reader("mgmt") as _c2:
            _c2.execute("SELECT org_id FROM org_member WHERE user_id=?", (str(user_id),))
            return {str(_row[0]) for _row in _c2.fetchall()}
    except Exception as exc:  
        
        
        log.warning(f"repos: org member lookup failed for user {user_id}: {exc}")
        return set()


def _filter_by_query(repos: list[dict], q: str) -> list[dict]:
    needle = (q or "").strip().lower()
    if not needle:
        return repos
    fields = ("name", "full_name", "repo_key")
    return [r for r in repos
            if any(needle in (r.get(k) or "").lower() for k in fields)]


def _apply_favorite_order(repos: list[dict]) -> list[dict]:
    favorites = [r for r in repos if r.get("is_favorite")]
    others = [r for r in repos if not r.get("is_favorite")]
    favorites.sort(key=lambda r: r.get("favorite_at") or "", reverse=True)
    return favorites + others


def operable_repo_keys(user: dict, org_id: str = "") -> set:
    uid = str((user or {}).get("id") or (user or {}).get("user_id") or "").strip()
    if not uid or uid == "0":
        return set()
    _org_id = str(org_id or (user or {}).get("org_id") or "").strip()
    from src.domains.mgmt.user.org_db import is_org_personal
    _personal_org = bool(_org_id) and is_org_personal(_org_id)
    
    
    
    _listable = _repo_listable_providers()
    _broken_providers = {
        i.get("provider") for i in _platform_links_read(uid)
        if i.get("provider") in _listable and not i.get("token_usable", True)
    }
    cached = user_db.get_user_repos(uid)
    
    visible = _drop_broken_platform_rows(cached, _broken_providers)
    filtered = _filter_repos(uid, visible, org_id=0 if _personal_org else _org_id)
    return {r.get("repo_key") for r in filtered if r.get("repo_key")}


def _platform_api_root(provider: str, owner: str, repo: str) -> str:
    import urllib.parse
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(provider)
    if card is None:
        raise ValueError(f"平台卡缺失: {provider}")
    base = (card.api_base or "").rstrip("/")
    if not base:
        raise ValueError(f"平台卡 api_base 为空: {provider}")
    if (card.dialect or "").lower() == "gitlab":
        
        
        
        
        return f"{base}/projects/{urllib.parse.quote(f'{owner}/{repo}', safe='')}"
    return f"{base}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"


def _platform_api_get(provider: str, token: str, url: str, timeout: int = 5):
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
    try:
        from src.api.deps import get_user_token_for
        return get_user_token_for(username, user_id=str(user_id), provider=provider) or ""
    except Exception as e:
        log.warning(f"probe: token lookup failed for provider={provider}: {e}")
        return ""


def _probe_stale_signals(stale_hits):
    signals = []
    from src.kernel.token_resolver import TokenResolver
    from src.domains.mgmt.vcs import create_provider
    for repo_key, provider, owner, repo_name in stale_hits:
        bot_token = ""
        try:
            bot_token = TokenResolver(create_provider(provider)).read_stored_token(repo_key)
        except Exception as e:
            log.warning(
                f"probe: bot token read failed repo={repo_key} provider={provider}: "
                f"{type(e).__name__}: {e}")
            bot_token = ""
        bot_token_404 = False
        if bot_token:
            try:
                import urllib.error
                with _platform_api_get(provider, bot_token,
                                       _platform_api_root(provider, owner, repo_name)) as resp:
                    status = getattr(resp, "status", 200)
                log.info(
                    f"probe: vcs api repo={repo_key} provider={provider} "
                    f"status={status} outcome=ok")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    bot_token_404 = True
                    log.info(
                        f"probe: vcs api repo={repo_key} provider={provider} "
                        f"status=404 outcome=not_found")
                else:
                    log.warning(
                        f"probe: vcs api repo={repo_key} provider={provider} "
                        f"status={e.code} outcome=http_error")
            except Exception as e:
                log.warning(
                    f"probe: vcs api repo={repo_key} provider={provider} "
                    f"status=error outcome=error error={type(e).__name__}")
        signals.append({
            "repo_key": repo_key,
            "user_token_404": True,
            "bot_token_404": bot_token_404,
        })
    return signals


def _emit_stale_fuse(user_id, stale_repos):
    stale_count = len(stale_repos)
    payload = {
        "stale_count": stale_count,
        "batch": PROBE_STALE_BATCH,
        "pending": stale_count,
        "repos": stale_repos,
    }
    from src.domains.insight.observability.events import Event, bus
    bus.publish(Event(type="probe_stale_fuse", payload=payload))
    _probe_stale_obs.observe_fuse(stale_count)
    log_audit("probe_stale_fuse", user_id=user_id, detail=dict(payload))


def _probe_stale_repos(user_id):
    import concurrent.futures, urllib.request, urllib.error, json as _json
    
    
    from src.kernel.repo_key import repo_address

    all_repos = user_db.get_managed_repos(user_id)
    if not all_repos:
        _probe_stale_obs.set_pending(0)
        return

    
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

    
    def _check_exists(item) -> None:
        r = item
        repo_key = r["repo_key"]
        
        
        provider, owner, repo_name = repo_address(r)
        if not owner or not repo_name:
            return
        if provider not in _listable:
            return  
        token = _token_for(provider)
        if not token:
            return  
        try:
            with _platform_api_get(provider, token, _platform_api_root(provider, owner, repo_name)) as resp:
                pass  
        except urllib.error.HTTPError as e:
            if e.code == 404:
                
                
                log.warning(f"probe: {repo_key} unreachable (404, unverifiable) — "
                            f"keep managed row, owner action required")
                return repo_key, provider, owner, repo_name
        except Exception:
            pass  

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        
        list(executor.map(_check_exists, all_repos))

    probe_targets = list(all_repos)  

    
    
    
    webhook_lost_keys = []  
    
    
    
    _backfill_hooks: list[tuple] = []  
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
            except Exception as _e:  
                log.debug(f"probe: expected hook url unavailable ({provider}): {_e}")
            _hook_url_cache[provider] = _url
        return _hook_url_cache[provider]

    def _looks_hosted(row) -> bool:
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
            
            if not hook_ids:
                log.info(f"probe: {repo_key} hooks list empty (uncertain, keep row)")
                continue
            if not expected_wh:
                
                _want = _expected_hook_url(provider)
                if not _want:
                    
                    
                    log.info(f"probe: {repo_key} expected hook url unavailable, skip judgement")
                    continue
                _hit = 0
                from src.kernel.hook_lookup import CONFIG_URL_FIELD, hook_url as _hook_url
                _want_norm = _want.rstrip("/")
                for _h in hooks:
                    if not isinstance(_h, dict):
                        continue
                    
                    
                    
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
            
            
            
            if e.code in (403, 404):
                log.info(f"probe: {repo_key} hooks probe returned {e.code} (uncertain, keep row)")
            
        except Exception:
            pass  

    
    for repo_key, provider, hook_id in _backfill_hooks:
        try:
            if user_db.set_managed_repo_webhook_id(repo_key, hook_id):
                log.info(f"managed repos: backfilled webhook_id={hook_id} for {repo_key}")
                _audit_probe_backfill(repo_key, provider, hook_id)
            else:
                log.warning(f"managed repos: backfill verify failed for {repo_key}")
        except Exception as _e:  
            log.warning(f"managed repos: backfill failed for {repo_key}: {_e}")

    
    
    for repo_key, owner, repo_name in webhook_lost_keys:
        log.info(f"managed repos: webhook lost for {repo_key}, set pending-repair (no data deletion)")
        try:
            user_db.set_host_status(repo_key, "webhook_missing", "create_webhook",
                                    _host_error_text("webhook_lost"))
        except Exception:
            log.warning(f"managed repos: failed to set pending-repair for {repo_key}")

    
    
    
    
    

def _start_stale_probe_async(user: dict, providers: list[str]) -> None:
    import time as _time
    from src.domains.runtime.public import list_vcs_platforms
    try:
        _listable = set(list_vcs_platforms())
    except Exception:
        return
    if not [p for p in (providers or []) if p in _listable]:
        return  
    uid = user.get("id", 0) or 0
    if not uid:
        return
    interval = REPO_PROBE_INTERVAL
    with _probe_guard:
        last = _last_probe_ts.get(uid, 0.0)
        now = _time.time()
        if interval > 0 and (now - last) < interval:
            return  
        _last_probe_ts[uid] = now

    def _run():
        try:
            _probe_stale_repos(uid)
        except Exception as e:
            log.warning(f"member: stale probe failed (non-fatal): {e}")

    import threading
    threading.Thread(target=_run, daemon=True).start()


def _reauth_hint(provider: str, user: dict) -> "tuple[str, str]":
    has_identity = False
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities

        has_identity = any(str(i.get("provider") or "") == str(provider)
                           for i in get_user_identities(str(user.get("id"))))
    except Exception as e:  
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
    except Exception:  
        log.warning("local demo repo ensure failed", exc_info=True)
    rows = [row for row in user_db.get_user_repos(uid)
            if row["repo_key"] == _LOCAL_DEMO_REPO_KEY
            and row.get("description") == _LOCAL_DEMO_DESCRIPTION and row.get("is_join")]
    if not rows:
        return []
    return [
        {**row, "is_local_demo": True, "can_host": False, "can_host_by_role": False}
        for row in _filter_repos(uid, rows, org_id=org_id, q=q)
        if row["in_managed"] and not row["is_hosted"]
    ]


@router.get("/member", operation_id="repos_member", summary="List repos I can operate", description="Lists repositories the current user can operate (local loopback sqlite requests first upsert the local demo fixture cache rows). Reads the user_repos cache with stale-while-revalidate: fresh cache returns directly, stale cache returns immediately while a background refresh (parallel across providers) updates it; empty cache fetches once. Supports ?provider=gitcode|github to filter by platform, and ?refresh=1 to skip the cache and fetch from VCS synchronously before answering (the released contract used by write-then-read paths: the request waits up to MEMBER_REFRESH_DEADLINE and degrades to the cached rows on timeout, which then answer _cached=true plus _refresh_requested=true). Issue #4962: ?q=<substring> filters rows by project name or repo key (name / full_name / <provider>:<owner>/<repo>, case-insensitive, trimmed), every row carries is_favorite/favorite_at, and favorited rows always sort first (most recently favorited first).")
def list_member_repos(user: dict = Depends(require_org_member), provider: str = "", refresh: int = 0, q: str = "",
                     request: Request = None):
    from datetime import datetime, timezone

    
    
    _listable = _repo_listable_providers()
    
    
    
    
    _links = _platform_links_read(user["id"])
    
    
    
    _declared_providers = {i["provider"] for i in _links if i.get("provider") in _listable}
    _bound_providers = {i["provider"] for i in _links
                        if i.get("provider") in _listable and i.get("token_usable", True)}
    _broken_providers = _declared_providers - _bound_providers
    _broken_reason = {i["provider"]: str(i.get("credential_error") or "")
                      for i in _links if i.get("provider") in _broken_providers}

    def _broken_hint(providers) -> str:
        p = sorted(providers)[0]
        return (f"{p} 的{_credential_broken_label(_broken_reason.get(p, ''))}，"
                f"请到设置页重新配置 {p} 的 PAT，或重新授权一次")

    
    
    
    from src.domains.platform.public import is_platform_visible as _is_platform_visible
    _notice = _credential_broken_notice(
        {p for p in _broken_providers if _is_platform_visible(p)}, _broken_reason)

    
    
    
    from src.domains.platform.public import is_platform_visible
    if provider and not is_platform_visible(provider):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PLATFORM_DISABLED",
            "message": f"{provider} 已在本实例对用户面关闭（grape_t_repo_platforms.enabled=0），用户面不可列仓"})

    
    org_id = user.get("org_id", 0)
    _is_personal_org = False
    if org_id:
        from src.domains.mgmt.user.org_db import is_org_personal
        _is_personal_org = is_org_personal(org_id)
    _filter_org_id = 0 if _is_personal_org else org_id

    if not _bound_providers:
        
        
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
        
        
        
        
        
        
        
        
        
        
        
        
        _hint = "绑定的登录渠道不是代码托管平台——绑定 Gitee/GitCode 等代码平台后，仓库会显示在这里"
        return {
            "repos": _ensure_and_list_local_demo_repos(request, user, _filter_org_id, q),
            "_no_vcs_binding": True,
            **(_notice or {"hint": _hint}),
        }

    
    if provider in _listable:
        if provider not in _bound_providers:
            if provider in _broken_providers:
                
                
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "CREDENTIAL_UNAVAILABLE",
                    "needs_reauth": True, "provider": provider,
                    "credential_error": _broken_reason.get(provider, ""),
                    "message": _broken_hint({provider}),
                })
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"{provider} API Token 未配置，请先绑定 {provider} 平台"})
        _providers = [provider]
    else:
        
        
        _providers = [p for p in _bound_providers if is_platform_visible(p)]

    
    cached = user_db.get_user_repos(user["id"])
    synced_at = user_db.get_user_repos_synced_at(user["id"])

    def _is_expired() -> bool:
        if not synced_at:
            return True
        try:
            
            
            
            
            t = datetime.strptime(synced_at, "%Y-%m-%d %H:%M:%S")
            now = datetime.now()
            age = (now - t).total_seconds()
            
            if abs(age) > 6 * 3600:
                age = (datetime.now(timezone.utc).replace(tzinfo=None) - t).total_seconds()
            return age > REPOS_CACHE_TTL
        except Exception:
            return True

    def _filter_by_provider(repos_list):
        if provider in _listable and len(_providers) == 1:
            return [r for r in repos_list if _repo_key_matches(r.get("repo_key", ""), provider)]
        return repos_list

    if cached:
        expired = _is_expired()
        if not refresh and not expired:
            return {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(cached), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q),
                    "_cached": True, **_notice}
        
        
        
        
        
        started = _schedule_member_refresh(user, _providers)
        _waited = False
        if refresh:
            
            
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

    
    all_repos, failed_providers, _reauth_provider, fatal_errors, degraded_providers = \
        _fetch_member_repos_parallel(user, _providers)
    if fatal_errors:
        
        raise fatal_errors[0][1]

    
    
    
    if _reauth_provider and all_repos:
        
        _deduped = _merge_member_repos([], all_repos, failed_providers, degraded_providers)
        
        _save_member_repos(user, _providers, _deduped, failed_providers, degraded_providers)
        return {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(_deduped), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q),
                **_notice, "_partial": True, "_reauth_provider": _reauth_provider}
    
    
    
    
    
    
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
        _base.update(_notice)   
        return _base

    if not all_repos and failed_providers:
        
        raise HTTPException(status_code=502, detail={"code": 502, "message": "加载仓库列表失败，请稍后重试"})
    
    

    
    repos = _merge_member_repos([], all_repos, failed_providers, degraded_providers)
    _save_member_repos(user, _providers, repos, failed_providers, degraded_providers)

    
    try:
        _start_stale_probe_async(user, _providers)
    except Exception as e:
        log.warning(f"member: stale probe start failed (non-fatal): {e}")

    
    result = {"repos": _filter_repos(user["id"], _drop_broken_platform_rows(_filter_by_provider(repos), _broken_providers, _bound_providers), org_id=_filter_org_id, q=q), "_cached": False}
    if failed_providers:
        result["_partial"] = True
        result["_failed_providers"] = failed_providers
    result.update(_notice)   
    return result


@router.post("/sync", operation_id="repos_sync", summary="Sync repo list from VCS", description="Manually syncs the repository list from VCS, refreshes the user_repos cache and probes/cleans stale managed records.")
@audited
def sync_repos(user: dict = Depends(require_org_member), request: Request = None):
    
    _listable = _repo_listable_providers()
    
    
    
    
    _links = _platform_links_read(user["id"])
    _providers = [i["provider"] for i in _links
                  if i.get("provider") in _listable and i.get("token_usable", True)]
    
    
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
        _broken = sorted(_broken_sync)   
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
        
        try:
            _start_stale_probe_async(user, _providers)
        except Exception as e:
            log.warning(f"sync: stale probe start failed (non-fatal): {e}")

    all_repos, failed_providers, _reauth_provider, fatal_errors, degraded_providers = \
        _fetch_member_repos_parallel(user, _providers)
    if fatal_errors:
        raise fatal_errors[0][1]

    
    _has_reauth = bool(_reauth_provider)

    if not all_repos and failed_providers:
        
        raise HTTPException(status_code=502, detail={"code": 502, "message": "同步失败，请稍后重试"})
    

    seen_keys = set()
    deduped = []
    for r in all_repos:
        rk = r.get("repo_key", "")
        if rk not in seen_keys:
            seen_keys.add(rk)
            deduped.append(r)
    repos = deduped
    
    
    
    _save_synced_repos(user, repos, _providers, failed_providers, degraded_providers)

    org_id = user.get("org_id", "")
    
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
        
        return {"repos": _filter_repos(user["id"], repos, org_id=_filter_org_id), "message": "同步成功",
                **_notice_sync}
    return {"repos": _filter_repos(user["id"], repos, org_id=0), "message": "同步成功",
            **_notice_sync}


@router.get("/check-name", operation_id="repos_check_name", summary="Check repo name availability", description="Checks whether a repository with the same name already exists under the current user.")
def check_repo_name(name: str,
                    provider: str = Query("", description="目标平台，空=按已绑令牌自动选择"),
                    owner: str = Query("", description="所属空间路径（GitLab 可填组/子组），空=个人空间"),
                    user: dict = Depends(require_no_session_token)):
    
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

    
    
    
    
    
    from src.domains.mgmt.vcs import create_provider
    from src.api.oauth_token import sanitize_upstream_error
    from src.domains.runtime.public import VcsApiClient
    try:
        
        _used_token = {"v": api_token}
        def _verify_identity(t, _p=provider):
            _used_token["v"] = t
            return create_provider(_p).verify_token(t)
        _uinfo = with_oauth_token(user, provider, _verify_identity)
        
        
        login = str((_uinfo or {}).get("login", "") or (_uinfo or {}).get("username", "") or "") if isinstance(_uinfo, dict) else ""
        login = _space or login          
        if not login:
            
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
    
    
    from src.domains.mgmt.vcs import namespaces as _targets

    return _targets.create_targets(provider, api_token)


def _assert_owner_visible(provider: str, api_token: str, owner: str, user: dict) -> None:
    from src.domains.mgmt.user.namespaces import NamespaceNotVisible, assert_owner_visible

    try:
        assert_owner_visible(provider, api_token, owner,
                             {"login": str(user.get("username") or "")})
    except NamespaceNotVisible as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "NAMESPACE_NOT_VISIBLE", "message": str(exc)})


def _owner_from_full_name(full_name: str) -> str:
    _fn = str(full_name or "")
    return _fn.rpartition("/")[0] if "/" in _fn else ""


def _valid_space_path(value: str) -> bool:
    import re as _re

    if not value or value.startswith("/") or value.endswith("/"):
        return False
    for seg in value.split("/"):
        if not seg or seg in (".", "..") or not _re.match(r"^[\w\-.]+$", seg):
            return False
    return True


def _webhook_password_for_entry(webhook_secret: str) -> str:
    if not webhook_secret:
        raise RuntimeError("webhook_secret is empty; refusing to create a hook "
                           "without a per-repo random secret")
    return webhook_secret


def _enqueue_backfill_best_effort(repo_key: str, hosted: bool = True) -> None:
    """托管成功后异步入队一次历史 Issue 回填；失败只告警，不回滚托管。

    凭据缺失（``hosted=False``）不算托管成功，不入队。
    """
    if hosted is False:
        return
    try:
        from src.domains.runtime.public import issue_backfill_enqueue_hosting
        issue_backfill_enqueue_hosting(repo_key)
    except Exception as _bf_exc:  # noqa: BLE001 - 回填入队失败不影响托管结果
        log.warning(f"issue-backfill hook skipped repo={repo_key}: {_bf_exc}")


@router.post("/create", operation_id="repos_create", summary="Create repository (optionally auto-host)", description="Creates a repository via the VCS API; optionally auto-hosts it afterwards.")
@audited
def create_new_repo(body: CreateRepoBody, user: dict = Depends(require_no_session_token)):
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

    
    if body.provider:
        provider = body.provider
        
        
        api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=provider)
    else:
        provider, api_token = _get_user_provider_and_token(user["username"], user.get("login_provider", ""), user.get("id", 0))
    if not api_token:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_NOT_BOUND",
            "message": "API Token 未配置，请先通过 OAuth 登录或配置个人 Token",
            "missing": ["token"], "step": "resolve_token"})

    
    
    _assert_owner_visible(provider, api_token, owner, user)

    _precheck_repo_create_duplicate(provider, api_token, owner=owner, name=name, path=repo_path)

    
    
    
    repo_info = _create_repo_via_provider(
        provider, api_token, name=name, description=body.description, private=private,
        owner=owner, path=repo_path,
        auto_init=body.auto_init, default_branch=body.default_branch)

    full_name = repo_info.get("full_name") or ""
    owner = repo_info.get("owner") or ""
    if isinstance(owner, dict):
        owner = owner.get("login") or owner.get("username") or owner.get("name") or ""
    
    
    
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
            
            
            
            _webhook_missing_warning = _host_error_text("webhook_url_missing")
            try:
                _repo_key = to_repo_key(full_name, provider=provider)
                user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=None,
                                         dev_scene=None, bot_username=None)
                user_db.mark_user_repo_join(user["id"], _repo_key, is_join=True, is_admin=True)
                user_db.set_host_status(_repo_key, "webhook_missing", "configure_webhook_url", _webhook_missing_warning)
            except Exception as _reg_e:
                log.warning(f"create_new_repo: fallback registration failed: {_reg_e}")
            try:
                _fetch_and_cache(user["id"], api_token, provider)
            except Exception:
                pass
            return {
                "repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name,
                "provider": provider, "hosted": False, "host_status": "webhook_missing",
                "error_code": "WEBHOOK_URL_NOT_CONFIGURED", "step": "configure_webhook_url",
                "host_warning": _webhook_missing_warning, "host_error": _webhook_missing_warning,
                "message": "仓库已创建，但 webhook_url 未配置，请稍后手动托管",
            }
        
        
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
        _hcfg = get_hosting_provider_config(provider)
        
        
        
        from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider as _rebuild_wh_url
        webhook_url = _rebuild_wh_url(webhook_url, provider)

        
        
        
        
        _repo_key = to_repo_key(full_name, provider=provider)
        _create_global_bot_token = _hcfg["bot_token"]
        _use_path_b = resolve_use_path_b(_hcfg, _create_global_bot_token)
        
        _owner_webhook = _owner_webhook_mode(_hcfg, _use_path_b)
        _webhook_secret = _new_webhook_secret() if _owner_webhook else ""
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
                
                
                
                _path_token = api_token if _use_path_b else (_create_global_bot_token or api_token)
                
                
                
                _wh_token = api_token if _owner_webhook else _path_token
                existing_id = _hcfg["find_webhook"](_wh_token, owner, repo_name, webhook_url)
                wh_col = _hcfg["db_token_field"]
                _bot_token_col = _hcfg["db_bot_token_field"]
                if existing_id:
                    
                    
                    
                    _reuse = resolve_webhook_reuse(
                        _hcfg, _repo_key, existing_id, _owner_webhook,
                        remove_args=(_wh_token, owner, repo_name),
                        actor_user_id=user.get("id") or 0,
                        webhook_url=webhook_url)
                    existing_id = _reuse["hook_id"]
                    _webhook_secret = _reuse["secret"]
                    
                    
                    _hook_rebuilt = _reuse_rebuilt(_reuse)
                    _webhook_verified = _reuse.get("verified")
                    if _reuse["action"] == WEBHOOK_REUSE_ERROR:
                        _reuse_failed = _host_error_text("webhook_mismatch")
                        raise RuntimeError(
                            f"create_new_repo: webhook reuse failed ({_reuse['reason']}) "
                            f"hook={_reuse['hook_id']}")
                if existing_id:
                    
                    _db_wh_token = ""  
                    user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=existing_id,
                        **{wh_col: _db_wh_token, _bot_token_col: (_create_global_bot_token if not _use_path_b else "")},
                        host_user_id=(user["id"] if _use_path_b else 0), webhook_secret=_webhook_secret,
                        
                        webhook_url=webhook_url)
                    _hook_id = existing_id
                else:
                    hook_id = _hcfg["setup_webhook"](
                        _wh_token, owner, repo_name, webhook_url,
                        **_hcfg["setup_webhook_kwargs"](_webhook_secret, _wh_token, _owner_webhook))
                    
                    _audit_hook_created(_repo_key, provider, hook_id,
                                        user.get("id") or 0, entry="create_new_repo",
                                        after_rebuild=_hook_rebuilt)
                    
                    _db_wh_token = ""  
                    user_db.add_managed_repo(_repo_key, owner, repo_name, webhook_id=hook_id,
                        **{wh_col: _db_wh_token, _bot_token_col: (_create_global_bot_token if not _use_path_b else "")},
                        host_user_id=(user["id"] if _use_path_b else 0), webhook_secret=_webhook_secret,
                        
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
            
            
            
            
            _retry_count = max(0, _attempts - 1)
            _last_text = _host_error_text_for(_last_code, _last_err)
            _rate_limited = _last_code == "rate_limited"
            if _rate_limited:
                
                _host_err = _last_text
                _retry_after = _upstream_retry_after(_last_err)
            else:
                _host_err = f"{_reuse_failed or _last_text}（已重试 {_retry_count} 次）"
            
            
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
            
            _post_failure_reconcile(_repo_key, provider, owner, repo_name,
                                    _wh_token, webhook_url, _host_err)
            _result = {
                "repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name,
                "provider": provider, "hosted": False, "host_status": _fail_status,
                "host_error": _host_err, "host_warning": _host_err,
                "error_code": _create_host_error_code(_last_code, _reuse_failed),
                "step": _fail_step, "retry_count": _retry_count,
                "message": f"仓库已创建，但托管失败: {_host_err}",
            }
            if _rate_limited:
                
                _result["retryable"] = True
                _result["retry_after"] = _retry_after
            return _result

        try:
            from src.api.session_store import ensure_default_agent_sessions
            ensure_default_agent_sessions(_repo_key)
        except Exception as _se:
            log.warning(f"create_new_repo: ensure_default_agent_sessions failed: {_se}")
        
        try:
            user_db.set_host_status(_repo_key, "")
        except Exception:
            pass
        try:
            _fetch_and_cache(user["id"], api_token, provider)
        except Exception:
            pass
        _enqueue_backfill_best_effort(_repo_key)
        return {"repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name, "provider": provider,
                "hosted": True, "webhook_id": _hook_id,
                "webhook_verified": _webhook_verified,
                "error_code": "", "step": "", "host_warning": "",
                "web_url": _repo_web_url(to_repo_key(full_name, provider=provider)),
                "message": "仓库创建并托管成功"}

    return {"repo": repo_info, "full_name": full_name, "owner": owner, "name": repo_name, "provider": provider, "hosted": False, "message": "仓库创建成功",
                "error_code": "", "step": "", "host_warning": "",
                "web_url": _repo_web_url(to_repo_key(full_name, provider=provider))}


def _bound_repo_bot_username(repo_key: str, bot_token: str,
                             known_login: str = "") -> str:
    try:
        from src.domains.mgmt.user.db import get_managed_repo_bot_username
        _u = get_managed_repo_bot_username(repo_key)
        if _u:
            return _u
    except Exception as e:
        log.warning(f"_bound_repo_bot_username: db read failed repo={repo_key}: {type(e).__name__}")

    def _persist(_login: str) -> None:
        
        try:
            from src.domains.mgmt.user.db import update_managed_repo_bot_username
            if not update_managed_repo_bot_username(repo_key, _login):
                log.debug(f"_bound_repo_bot_username: persist skipped repo={repo_key}")
        except Exception as _pe:  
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
        except Exception as e:  
            log.warning(f"_bound_repo_bot_username: verify_token failed repo={repo_key}: {type(e).__name__}")
    return ""


def _repo_owner_type_for_invite(provider: str, token: str, owner: str, repo: str) -> str:
    try:
        from src.domains.mgmt.user.repo_manager import (
            _dialect_of, get_github_repo_owner_type)
        if _dialect_of(provider) == "github_web":
            return get_github_repo_owner_type(token, owner, repo)
    except Exception:
        return ""
    return ""


def _try_github_bot_collaborator(user_token: str, bot_token: str, bot_username: str,
                                 owner: str, repo: str, provider: str = "github",
                                 owner_type: str = "") -> dict:
    if not bot_token or not bot_username:
        return {"bot_collaborator_needed": True, "bot_username": "", "bot_status": "not_configured",
                "reason": "missing_credentials", "retryable": False}
    try:
        from src.domains.mgmt.user.repo_manager import ensure_bot_maintainer
        out = ensure_bot_maintainer(
            provider, owner, repo, bot_token, bot_username, user_token,
            owner_type=owner_type) or {}
        if out.get("ok"):
            return {"bot_collaborator_needed": False, "bot_username": bot_username,
                    "bot_status": "ok"}
        _status = str(out.get("bot_status") or "insufficient_permission")
        return {"bot_collaborator_needed": True, "bot_username": bot_username,
                "bot_status": _status,
                "access_level": int(out.get("access_level") or 0),
                "reason": str(out.get("reason") or _status),
                "retryable": bool(out.get("retryable")),
                "upstream_status": int(out.get("upstream_status") or 0),
                "detail": str(out.get("detail") or "")}
    except Exception as e:
        log.warning(f"_try_github_bot_collaborator: error "
                    f"({type(e).__name__})")
        return {"bot_collaborator_needed": True, "bot_username": bot_username,
                "bot_status": "error", "reason": "invite_upstream_error",
                "retryable": True, "upstream_status": 0, "detail": str(e)}




_UPSTREAM_CODE_RE = _vcs_error_map._UPSTREAM_FAILED_CODE_RE

_upstream_status_code = _vcs_error_map.upstream_status_code

_host_502_detail = _vcs_error_map.host_502_detail


_host_rate_limited_detail = _vcs_error_map.host_rate_limited_detail

_upstream_retry_after = _vcs_error_map.upstream_retry_after

_rate_limited_message = _vcs_error_map.rate_limited_message


def _post_failure_reconcile(repo_key: str, provider: str, owner: str, repo_name: str,
                            webhook_token: str, webhook_url: str, reason: str) -> None:
    try:
        from src.domains.mgmt.user.webhook_alignment import reconcile_after_host_failure
        _outcome = reconcile_after_host_failure(
            repo_key, token=webhook_token or "", owner=owner, repo=repo_name,
            webhook_url=webhook_url or "", reason=reason or "",
            cool_unknown=True)
        log.info(f"host failure reconcile: {repo_key} provider={provider or '-'} "
                 f"outcome={_outcome.get('action')}")
    except Exception as _re:  
        log.warning(f"host failure reconcile failed ({repo_key}, "
                    f"provider={provider or '-'}): {_re}")


def _host_status_marker(repo_key: str, scope: str = "host_repo"):
    def _mark(status: str, step: str = "", error: str = ""):
        try:
            from src.domains.mgmt.user.db import upsert_host_status
            upsert_host_status(repo_key, status, step, error)
        except Exception as e:
            log.warning(f"{scope}: set host_status={status} failed: {e}")
    return _mark


def _host_owner_conflict(repo_key: str, user: dict, org_id: str = "") -> None:
    from src.domains.mgmt.user.db import get_managed_repo_owner_row_strict

    
    
    try:
        row = get_managed_repo_owner_row_strict(repo_key)
    except Exception as _e:  
        log.warning(f"host owner conflict: ownership lookup failed ({repo_key}): {_e}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
            "message": "暂时无法确认该仓库的托管归属，请稍后重试",
            "retryable": True})
    if not row:
        return
    uid = str((user or {}).get("id") or "")
    row_uid = str(row.get("host_user_id") or "")
    
    
    
    if row_uid and row_uid not in ("0", "None") and uid and row_uid != uid:
        
        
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


_HOST_PRECHECK_STEP = "precheck_permission"


def _raise_unless_host_probe_allowed(res, *, deny_message: str,
                                     fail_message: str, error_code: str) -> None:
    if not isinstance(res, dict):
        res = {}
    state = str(res.get("state") or "").lower()
    if state in ("allowed", "pass", "ok"):
        return
    if state in ("denied", "deny"):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": deny_message, "step": _HOST_PRECHECK_STEP})
    if int(res.get("upstream_status") or 0) == 429:
        retry_after = _vcs_error_map.default_retry_after_seconds()
        raise HTTPException(
            status_code=429,
            detail=_host_rate_limited_detail(
                "host_precheck", RuntimeError("rate limited (429)"),
                message=_vcs_error_map.rate_limited_message(retry_after),
                retry_after=retry_after, step=_HOST_PRECHECK_STEP),
            headers={"Retry-After": str(retry_after)})
    raise HTTPException(status_code=502, detail={
        "code": 502, "error_code": error_code, "message": fail_message,
        "step": _HOST_PRECHECK_STEP})


def _gitlab_host_precheck(provider: str, owner: str, repo_name: str, api_token: str) -> None:
    from src.domains.mgmt.vcs import create_provider

    try:
        prov = create_provider(provider)
        info = prov.verify_token(api_token) or {}
    except HTTPException:
        raise
    except Exception as e:  
        log.warning(f"host_repo gitlab identity failed: {e}")
        if _classify_host_error(e) == "rate_limited":
            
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
    _probe = getattr(prov, "is_upstream_repo_admin", None)
    if callable(_probe):
        try:
            _res = _probe(api_token, owner, repo_name, login) or {}
        except Exception as e:  # 兼容 provider 直接抛出
            log.warning(f"host_repo gitlab admin probe failed ({owner}/{repo_name}): {e}")
            if _classify_host_error(e) == "rate_limited":
                raise _host_failure_exception("gitlab_permission", e, "rate_limited")
            raise HTTPException(status_code=502, detail={
                "code": 502, "error_code": "GITLAB_PERMISSION_CHECK_FAILED",
                "message": "无法读取该 GitLab 仓库的成员权限"})
        _raise_unless_host_probe_allowed(
            _res,
            deny_message="无权限托管该仓库：需要仓库管理员权限",
            fail_message="无法读取该仓库的成员权限",
            error_code="HOST_PERMISSION_CHECK_FAILED")
        return
    try:
        perm = prov.get_collaborator_permission(api_token, owner, repo_name, login) or {}
    except Exception as e:  
        log.warning(f"host_repo gitlab permission check failed ({owner}/{repo_name}): {e}")
        if _classify_host_error(e) == "rate_limited":
            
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
            "message": "无权限托管该仓库：需要 Maintainer 及以上权限",
            "step": _HOST_PRECHECK_STEP})


def _v5_host_precheck(provider: str, owner: str, repo_name: str, api_token: str,
                      user: dict, fail_record=None) -> None:
    from src.domains.mgmt.user.repo_manager import _check_collaborator_admin, _req
    
    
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
            _prov_pre = None
            try:
                from src.domains.mgmt.vcs import create_provider as _cp_pre
                _prov_pre = _cp_pre(provider)
            except Exception as exc:
                log.warning(f"host_repo provider factory failed ({provider}): {exc}")
                if _classify_host_error(exc) == "rate_limited":
                    raise _host_failure_exception(_HOST_PRECHECK_STEP, exc,
                                                  "rate_limited")
                raise HTTPException(status_code=502, detail={
                    "code": 502, "error_code": "HOST_PERMISSION_CHECK_FAILED",
                    "message": "无法读取该仓库的成员权限"})
            _port = getattr(_prov_pre, "is_upstream_repo_admin", None)
            if callable(_port):
                def _check_admin(token, _owner=owner, _repo=repo_name, _cu=current_user):
                    res = _port(token, _owner, _repo, _cu) or {}
                    _raise_unless_host_probe_allowed(
                        res,
                        deny_message="无权限托管该仓库：需要仓库管理员权限",
                        fail_message="无法读取该仓库的成员权限",
                        error_code="HOST_PERMISSION_CHECK_FAILED")
                    return True
            else:
                def _check_admin(token, _owner=owner, _repo=repo_name, _cu=current_user):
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
            raise HTTPException(status_code=403, detail={"code": 403, "error_code": "PERMISSION_DENIED", "message": "无权限托管该仓库：请使用该仓库所有者的凭据，或授予机器人管理员权限后再试", "step": _HOST_PRECHECK_STEP})
    except HTTPException as _he:
        
        if fail_record is not None:
            fail_record(_HOST_PRECHECK_STEP, _host_http_error_code(getattr(_he, "detail", None)), "partial")
        raise
    except RuntimeError as e:
        
        
        
        
        log.warning(f"host_repo upstream failed: {e}")
        _class = _classify_host_error(e)
        if _class == "repo_not_found":
            
            if fail_record is not None:
                fail_record(_HOST_PRECHECK_STEP, "repo_not_found", "partial")
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "REPO_NOT_FOUND", "message": "仓库不存在或无权访问", "step": _HOST_PRECHECK_STEP})
        if _class == "permission_denied":
            
            
            if fail_record is not None:
                fail_record(_HOST_PRECHECK_STEP, "permission_denied", "partial")
            raise HTTPException(status_code=403, detail={"code": 403, "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
                "message": "Token 权限不足或已过期，请更新后重试或改用 OAuth",
                "step": _HOST_PRECHECK_STEP})
        if _class == "rate_limited":
            
            _retry_after = _upstream_retry_after(e)
            if fail_record is not None:
                
                
                
                fail_record(_HOST_PRECHECK_STEP, "rate_limited", "partial", e)
            raise HTTPException(
                status_code=429,
                detail=_host_rate_limited_detail(
                    "gitcode_user_permission", e,
                    message=_host_rate_limited_text(e),
                    retry_after=_retry_after, step=_HOST_PRECHECK_STEP),
                headers={"Retry-After": str(_retry_after)})
        if fail_record is not None:
            fail_record(_HOST_PRECHECK_STEP, "upstream_unavailable", "partial")
        raise HTTPException(status_code=502, detail=_host_502_detail("gitcode_user_permission", e, step=_HOST_PRECHECK_STEP))
    except Exception as e:
        
        log.warning(f"host_repo upstream failed: {e}")
        if fail_record is not None:
            fail_record(_HOST_PRECHECK_STEP, "upstream_unavailable", "partial")
        raise HTTPException(status_code=502, detail=_host_502_detail("gitcode_user", e, step=_HOST_PRECHECK_STEP))


def _credential_subject_for(token, *, use_path_b: bool = False,
                            vcs_source: str = "") -> str:
    kind = str(getattr(token, "credential_kind", "") or "")
    if kind in ("pat", "oauth"):
        return "user_token"
    if use_path_b:
        return "user_token"
    if (vcs_source or "").strip() == "rc":
        return "repo_bot"
    return "global_bot"


def _pat_fallback_state_for(token) -> str:
    outcome = str(getattr(token, "_pat_fb_outcome", "") or "")
    if outcome in ("ok", "failed", "unavailable"):
        return {"ok": "succeeded", "failed": "failed",
                "unavailable": "unavailable"}[outcome]
    if getattr(token, "_pat_fb_attempted", False):
        return "succeeded" if getattr(token, "_pat_fb_ok", False) else "failed"
    return "not_attempted"


def _token_401_rejected(token, message: str = "") -> bool:
    if str(getattr(token, "_pat_fb_status", "") or "") == "401" \
            and not getattr(token, "_pat_fb_ok", False):
        return True
    text = str(message or "")
    return "Token 已过期" in text or "凭据已失效" in text


_GITCODE_401_MESSAGES = {
    "user_token": ("用户 GitCode 凭据/PAT 已失效，请更新或删除该 PAT，"
                   "或重新登录/授权 GitCode 后重试"),
    "repo_bot": "仓库级机器人凭据已失效，请重新托管以重建机器人凭据后重试",
    "global_bot": "全局 bot 不可用（令牌失效或无权限），请检查平台全局 bot 配置后重试",
}


def _credential_401_message(token, *, use_path_b: bool = False,
                            vcs_source: str = "") -> str:
    subject = _credential_subject_for(token, use_path_b=use_path_b,
                                      vcs_source=vcs_source)
    return _GITCODE_401_MESSAGES.get(subject, _GITCODE_401_MESSAGES["user_token"])


def _gitcode_webhook_502_detail(code: int, owner: str = "", repo_name: str = "",
                                *, credential: str = "",
                                fallback_state: str = "") -> dict:
    if code == 401:
        subject = credential or "user_token"
        detail = {
            "code": 502, "error_code": "WEBHOOK_TOKEN_INVALID",
            "message": _GITCODE_401_MESSAGES.get(subject, _GITCODE_401_MESSAGES["user_token"]),
            "host_status": "webhook_missing", "missing": ["webhook"], "step": "create_webhook",
            "failed_credential": subject,
        }
        if fallback_state:
            detail["oauth_fallback"] = fallback_state
        return detail
    _target = f"{owner}/{repo_name}" if owner and repo_name else "该仓库"
    return {
        "code": 502, "error_code": "REPO_NOT_FOUND",
        "message": f"仓库 {_target} 不存在于 GitCode，请确认仓库所属平台与托管账号平台一致",
        "host_status": "webhook_missing", "missing": ["webhook"], "step": "create_webhook",
    }



_HOST_PATH_B_FALLBACK_TEXT = "全局 bot 不可用，已切换为用户令牌模式"


_HOST_ERROR_TEXT = {
    "permission_denied": "权限不足：请使用仓库所有者凭据，或授予机器人管理员权限",
    "repo_not_found": "仓库不存在或无权访问",
    
    
    
    
    "rate_limited": "操作过于频繁，请稍后重试",
    "upstream_unavailable": "代码托管平台暂时不可用，请稍后重试",
    "token_missing": _CREDENTIAL_ERROR_MESSAGES["TOKEN_MISSING"],
    
    "token_decrypt_failed": "凭据密文解密失败（密钥变更或密文损坏），请重新绑定 Bot Token 或重新 OAuth 绑定",
    "token_rejected_upstream": "凭据已被上游平台拒绝（401，已失效或被吊销），请重新生成 PAT 并绑定",
    
    
    "credential_invalid_auto_fixable": "机器人凭据已失效（令牌被吊销或机器人已离开仓库），重新托管/修复会自动清理旧凭据并重新邀请机器人",
    "permission_denied_user_action": "当前账号对仓库权限不足：请使用仓库所有者凭据，或授予机器人管理员权限",
    "webhook_url_missing": "webhook_url 未配置，请先配置服务公网地址",
    "webhook_failed": "webhook 创建失败，请检查权限后重试",
    
    
    "webhook_permission_denied": "webhook 创建失败：机器人/凭据对仓库没有管理员权限（GitHub 仅允许仓库管理员创建 webhook），请将机器人提升为 Admin 或使用仓库所有者令牌后重试",
    
    "webhook_credential_expired": "托管凭据已被上游拒绝（401，已失效或缺少 webhook 管理授权），请重新登录/重新授权该平台账号后重试",
    
    "webhook_permission_denied_owner": "托管失败：当前账号对该仓库没有 webhook 管理权限（平台按提交者本人身份建 hook）。请用仓库管理员账号托管，或请仓库管理员为你的账号开通 hooks 权限后重试",
    "webhook_lost": "webhook 已被删除或丢失，请使用一键修复重建",
    
    
    "webhook_mismatch": "webhook 验签密钥与仓库平台不一致：旧 hook 无法替换（多为权限不足），本次未写入密钥，请检查仓库管理员权限后重新托管/修复",
    "bot_failed": "bot 加入项目失败，请检查邀请权限",
    "host_failed": "托管流程未完成，请稍后重试或使用一键修复",
}


def _host_error_text(code: str) -> str:
    return _HOST_ERROR_TEXT.get(code or "", _HOST_ERROR_TEXT["host_failed"])


def _host_error_text_for(code: str, err_or_data=None) -> str:
    if code == "rate_limited":
        if err_or_data is None:
            return _HOST_ERROR_TEXT["rate_limited"]
        return _host_rate_limited_text(err_or_data)
    return _host_error_text(code)


def _host_rate_limited_text(err_or_data=None) -> str:
    return _rate_limited_message(_upstream_retry_after(err_or_data))



_WEBHOOK_CLEAR_FAILED_TEXT = "仓库已托管但旧验签密钥未清除，投递将持续 403，请重试托管"


def _webhook_mismatch_http(message: str = "") -> HTTPException:
    return HTTPException(status_code=502, detail={
        "code": 502, "error_code": "WEBHOOK_MISMATCH",
        "message": message or _host_error_text("webhook_mismatch"),
        "host_status": "webhook_mismatch", "missing": ["webhook"],
        "step": "webhook_mismatch"})


def _secret_clear_failed_http() -> HTTPException:
    return HTTPException(status_code=502, detail={
        "code": 502, "error_code": "WEBHOOK_SECRET_CLEAR_FAILED",
        "message": _WEBHOOK_CLEAR_FAILED_TEXT,
        "host_status": "webhook_mismatch", "missing": ["webhook"],
        "step": "clear_webhook_secret"})


def _reuse_rebuilt(reuse: dict) -> bool:
    return reuse.get("action") == WEBHOOK_REUSE_REBUILD or bool(reuse.get("rebuilt"))


def _apply_webhook_reuse(hcfg, repo_key: str, existing_id, owner_webhook, *,
                         remove_args=None, remove_args_provider=None,
                         verify_args_provider=None,
                         stored_secret=None, actor_user_id="", mark=None,
                         entry: str = "host_repo", webhook_url: str = ""):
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
    audit_webhook_write("webhook.rebuild", {
        "repo_key": repo_key, "provider": provider,
        "hook_id": int(hook_id or 0), "action": "create",
        
        
        "reason": f"{entry}:{'after_rebuild' if after_rebuild else 'no_existing_hook'}"},
        actor_user_id=actor_user_id)


def _host_fail_step(detail, default: str = _HOST_PRECHECK_STEP) -> str:
    return str(detail.get("step")) if isinstance(detail, dict) and detail.get("step") else default


def _validate_and_maybe_invalidate_rc(provider: str, token: str, owner: str,
                                      repo_name: str, bot_username: str,
                                      repo_key: str, log_prefix: str) -> dict:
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



_CREATE_HOST_ERROR_CODES = {
    "rate_limited": "RATE_LIMITED",
    "permission_denied": "PERMISSION_DENIED",
    "webhook_permission_denied": "PERMISSION_DENIED",
    "webhook_permission_denied_owner": "PERMISSION_DENIED",
    "webhook_credential_expired": "TOKEN_PERMISSION_INSUFFICIENT",
    "repo_not_found": "REPO_NOT_FOUND",
    "upstream_unavailable": "UPSTREAM_UNAVAILABLE",
    "webhook_url_missing": "WEBHOOK_URL_NOT_CONFIGURED",
    "token_missing": "TOKEN_NOT_BOUND",
    "webhook_mismatch": "WEBHOOK_MISMATCH",
}


def _create_host_error_code(code: str, reuse_failed: str = "") -> str:
    if reuse_failed:
        return "WEBHOOK_MISMATCH"
    return _CREATE_HOST_ERROR_CODES.get(str(code or ""), "HOST_FAILED")


_HOST_AFTER_CREATE_RETRY_DELAYS = (5, 15, 45)

_HOST_AFTER_CREATE_RETRYABLE = ("repo_not_found",)


def _host_after_create_sleep(seconds: int) -> None:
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
    if isinstance(err_or_dict, dict):
        return " ".join(str(err_or_dict.get(k) or "")
                        for k in ("error", "detail", "message"))
    return str(err_or_dict or "")


def _repo_create_is_timeout(err_or_dict) -> bool:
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
    if _upstream_status_code(err_or_dict):
        return False
    _text = _repo_create_failure_text(err_or_dict).lower()
    if any(marker in _text for marker in _REPO_CREATE_INDETERMINATE_MARKERS):
        return False
    return any(marker in _text for marker in _REPO_CREATE_CONNECT_MARKERS)


def _repo_create_failure_kind(err_or_dict) -> str:
    if _upstream_status_code(err_or_dict) == 429:
        return _REPO_CREATE_KIND_RATE_LIMITED
    if _repo_create_is_timeout(err_or_dict):
        return _REPO_CREATE_KIND_TIMEOUT
    if _repo_create_is_connect_failure(err_or_dict):
        return _REPO_CREATE_KIND_CONNECT
    return _REPO_CREATE_KIND_OTHER


def _repo_create_retry_delay(err_or_dict, kind: str, fallback: int) -> int:
    if kind != _REPO_CREATE_KIND_RATE_LIMITED:
        return fallback
    return min(_REPO_CREATE_RATE_LIMIT_MAX_WAIT,
               max(1, _upstream_retry_after(err_or_dict, default=1)))


def _repo_create_conflict_detail(message: str = "", upstream_status: int = 0) -> dict:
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
    return {
        "code": 504,
        "error_code": "UPSTREAM_REPO_CREATE_TIMEOUT_UNCERTAIN",
        "message": "建仓请求超时，仓库可能已创建",
        "upstream": {"stage": _REPO_CREATE_STAGE, "status": 0, "retryable": True},
        "retryable": True,
        "retry_hint": _REPO_CREATE_UNCERTAIN_HINT,
    }


def _repo_create_invalid_response_detail() -> dict:
    return {
        "code": 502,
        "error_code": "UPSTREAM_REPO_CREATE_INVALID_RESPONSE",
        "message": "建仓接口返回了无法识别的响应",
        "upstream": {"stage": _REPO_CREATE_STAGE, "status": None, "retryable": False},
        "retryable": False,
        "retry_hint": _REPO_CREATE_UNCERTAIN_HINT,
    }


def _repo_create_exc_label(err_or_dict) -> str:
    return type(err_or_dict).__name__ if isinstance(err_or_dict, Exception) \
        else "upstream_error_dict"


def _log_repo_create_failure(provider: str, owner: str, name: str, path: str,
                             err_or_dict, attempt: int, duration_ms: float) -> None:
    log.error(
        "repo_create_failed provider=%s owner=%s name=%s path=%s exc=%s upstream_status=%s "
        "attempt=%s duration_ms=%.0f",
        provider, owner or "-", name, path or name,
        f"{_repo_create_exc_label(err_or_dict)}: "
        f"{_vcs_error_map.upstream_error_message(err_or_dict)}",
        _upstream_status_code(err_or_dict),
        attempt, duration_ms)


def _map_repo_create_failure(err_or_dict, provider: str, owner: str, name: str) -> HTTPException:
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
    from src.domains.mgmt.vcs import create_provider

    _info = create_provider(provider).verify_token(api_token)
    if not isinstance(_info, dict):
        return ""
    return str(_info.get("login") or _info.get("username") or "")


def _precheck_repo_create_duplicate(provider: str, api_token: str, *, owner: str, name: str,
                                    path: str) -> None:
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
    return owner_webhook_mode(hcfg, use_path_b)


_HOOK_PERMISSION_RE = re.compile(r"/hooks(?:/\d+)? failed \((?:403|404)\)")
_HOOK_UNAUTHORIZED_RE = re.compile(r"/hooks(?:/\d+)? failed \(401\)")


_HOOK_FORBIDDEN_RE = re.compile(r"/hooks(?:/\d+)? failed \(403\)")


def _is_webhook_permission_error(err: Exception, dialect: str = "") -> bool:
    return dialect == "github_web" and bool(_HOOK_PERMISSION_RE.search(str(err)))


def _classify_host_failure(err: Exception, dialect: str = "",
                          use_path_b: bool = False) -> str:
    if dialect == "github_web":
        if _HOOK_UNAUTHORIZED_RE.search(str(err)):
            return "webhook_credential_expired"
        if _HOOK_PERMISSION_RE.search(str(err)):
            return "webhook_permission_denied"
    elif use_path_b and _HOOK_FORBIDDEN_RE.search(str(err)):
        
        
        return "webhook_permission_denied_owner"
    return _classify_host_error(err)


def _host_failure_exception(stage: str, err: Exception, code: str) -> HTTPException:
    if code in _HOST_PERMISSION_CODES:
        return HTTPException(status_code=403, detail=_vcs_error_map.host_permission_detail(
            stage, _host_error_text(code),
            upstream_status=_upstream_status_code(err), step=stage))
    if code == "rate_limited":
        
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
    if not bot_token:
        return "unknown"
    if not bot_username:
        
        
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
        _writer = _res.get("is_writer")
        if _writer is None:
            _role = str(_res.get("role") or "").lower()
            try:
                _level = int(_res.get("access_level") or 0)
            except (TypeError, ValueError):
                _level = 0
            from src.domains.mgmt.user.repo_manager import (
                _BOT_AGENT_WRITE_ACCESS_LEVEL,
                _BOT_AGENT_WRITE_ROLES,
            )
            _writer = (bool(_res.get("is_maintainer"))
                       or _level >= _BOT_AGENT_WRITE_ACCESS_LEVEL
                       or _role in _BOT_AGENT_WRITE_ROLES
                       or _role in ("write", "developer"))
        return "valid" if _writer else "invalid"
    return "unknown"


def _apply_stale_rc_fallback(provider: str, *, repo_key: str, api_token: str,
                             owner: str, repo_name: str, cred_login: str,
                             use_path_b: bool, global_bot_token: str,
                             owner_token: str, webhook_token: str) -> dict:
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
    
    _new_api = global_bot_token or owner_token or api_token
    _new_wh = webhook_token
    if not _new_wh or _new_wh == api_token:
        _new_wh = (owner_token or "") if use_path_b else (global_bot_token or "")
    out.update({"invalidated": True, "api_token": _new_api, "webhook_token": _new_wh,
                "state": state})
    return out


def _raise_unbind_precheck_failed(user: dict, repo_key: str, err) -> None:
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
    _gated = None
    try:
        from src.domains.mgmt.user.db import reconcile_credential_host_status as _recon
        _st = _recon(_repo_key)
    except Exception as _ce:  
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
        
        return _finalize(_repo_key, _gated) if _finalize else _gated
    if _mark_fn:
        _mark_fn("")
    return _finalize(_repo_key, _payload) if _finalize else None


def _audit_agent_identity_event(repo_key: str, provider: str, agent_identity: str,
                               credential_level: str, user_id="", reason: str = "") -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        event = ("repo_agent_identity_resolved" if agent_identity == "bot"
                 else "repo_agent_identity_fallback")
        log_audit(event, user_id=str(user_id or ""), operator_id=str(user_id or ""),
                  detail={"repo_key": repo_key, "provider": provider,
                          "agent_identity": agent_identity,
                          "credential_level": credential_level,
                          "reason": reason or ""})
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断托管
        log.warning(f"audit agent identity failed repo={repo_key}: {e}")


def _new_webhook_secret() -> str:
    """#5374: per-repo random webhook secret, never the bot token."""
    import secrets
    return secrets.token_urlsafe(32)


def _persist_repo_bot_binding(repo_key: str, bot_username: str, bot_token: str) -> bool:
    from src.domains.mgmt.user.db import (
        set_repo_bot_credential_encrypted, update_managed_repo_bot_username)
    update_managed_repo_bot_username(repo_key, bot_username)
    set_repo_bot_credential_encrypted(repo_key, bot_token)
    return True


_BOT_FAILURE_ACTIONS = {
    "invite_permission_denied": "请使用该仓库管理员账号重新托管，或先在仓库成员中授予平台机器人维护者权限后重试",
    "invite_not_found": "请确认仓库归属与托管账号所属平台一致后重试",
    "invite_invalid": "请检查平台机器人配置与仓库状态后重试；GitHub 个人仓需将机器人授予 Admin 权限",
    "invite_member_conflict": "机器人已是仓库成员但权限不足，请将机器人权限提升为维护者（Maintainer）后重试",
    "invite_rate_limited": "上游平台调用频繁，请稍后重试",
    "invite_upstream_error": "上游平台暂时异常，请稍后重试；若已创建 webhook 可使用“修复托管”",
    "invite_failed": "请检查仓库管理员权限与平台机器人配置后重试",
    "accept_failed": "请前往仓库成员或邀请页面确认并接受机器人邀请，或手动将机器人设为维护者后重试",
    "insufficient_permission": "请将平台机器人权限提升为维护者（Maintainer）后重新托管",
    "missing_credentials": "请先配置平台全局机器人凭据后重试",
    "credentials_unavailable": "请先配置平台全局机器人凭据后重试",
    "owner_token": "请重新登录或绑定仓库所有者凭据后重试",
    "host_token_missing": "请重新登录仓库所有者账号后重试",
}


def _suggested_action_for_bot_reason(reason: str) -> str:
    reason = str(reason or "")
    if reason.startswith("permission_probe_failed"):
        return "上游平台权限校验暂时失败，请稍后重试"
    return _BOT_FAILURE_ACTIONS.get(
        reason, "请检查仓库权限与平台机器人配置后重试，或使用“修复托管”")


def _raise_bot_permission_required(repo_key: str, provider: str, step: str, *,
                                   access_level: int = 0,
                                   credential_level: str = "global_bot",
                                   reason: str = "",
                                   bot_username: str = "",
                                   retryable: bool = False,
                                   upstream_status: int = 0,
                                   suggested_action: str = "",
                                   detail: str = "",
                                   upstream_message: str = "",
                                   mark=None) -> None:
    from fastapi import HTTPException
    from src.domains.mgmt.auth.audit import log_audit
    from src.api.oauth_token import sanitize_upstream_error
    reason = str(reason or step or "bot_permission_required")
    if not retryable and (reason in ("invite_rate_limited", "invite_upstream_error")
                          or reason.startswith("permission_probe_failed")):
        retryable = True
    action = str(suggested_action or _suggested_action_for_bot_reason(reason))
    _upstream_message = sanitize_upstream_error(upstream_message or detail or "")
    try:
        log_audit("bot_permission_required", detail={
            "repo_key": repo_key, "provider": provider,
            "step": step, "reason": reason,
            "bot_username": str(bot_username or ""),
            "retryable": bool(retryable),
            "upstream_status": int(upstream_status or 0),
            "upstream_message": _upstream_message,
            "access_level": int(access_level or 0),
            "credential_level": credential_level,
            "agent_identity": "blocked"})
    except Exception as e:
        log.warning(f"bot permission audit failed repo={repo_key} provider={provider}: {e}")
    if mark is not None:
        _bot_text = ("仓库机器人已配置但凭据不可用"
                     if credential_level in ("rc_bot", "repo_bot")
                     else "全局机器人已配置但凭据不可用")
        mark("bot_missing", "check_bot", _bot_text)
    payload = {"error_code": "bot_permission_required",
               "host_status": "bot_missing",
               "missing": ["bot"],
               "step": step,
               "reason": reason,
               "provider": provider,
               "bot_username": str(bot_username or ""),
               "retryable": bool(retryable),
               "upstream_status": int(upstream_status or 0),
               "upstream_message": _upstream_message,
               "suggested_action": action}
    if detail:
        payload["detail"] = sanitize_upstream_error(detail)[:300]
    raise HTTPException(status_code=409, detail=payload)


def _ensure_bot_identity_for_hosting(repo_key: str, owner: str, repo_name: str,
                                     global_bot_token: str, global_bot_username: str,
                                     owner_token: str, provider: str, accept_fn=None,
                                     *, credential_level: str = "global_bot",
                                     persist: bool = True,
                                     owner_type: str = "") -> dict:
    """Configured bot must be maintainer; failure is explicit block."""
    from src.domains.mgmt.user.repo_manager import ensure_bot_maintainer

    out = ensure_bot_maintainer(
        provider, owner, repo_name, global_bot_token,
        global_bot_username, owner_token, accept_fn=accept_fn,
        owner_type=owner_type) or {}
    if not out.get("ok"):
        _step = str(out.get("bot_status") or out.get("reason") or "invite")
        _raise_bot_permission_required(
            repo_key, provider, _step,
            access_level=int(out.get("access_level") or 0),
            credential_level=credential_level,
            reason=str(out.get("reason") or _step),
            bot_username=global_bot_username,
            retryable=bool(out.get("retryable")),
            upstream_status=int(out.get("upstream_status") or 0),
            detail=str(out.get("detail") or ""),
            upstream_message=str(out.get("detail") or ""))
    if persist:
        _persist_repo_bot_binding(repo_key, global_bot_username, global_bot_token)
    return {"bot_username": global_bot_username,
            "access_level": int(out.get("access_level") or 0),
            "identity": "bot"}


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
    from src.kernel.repo_key import to_repo_key
    
    _provider_arg = str(provider or "").strip()
    
    
    _hook_rebuilt = False
    
    
    
    
    
    _org_id = (str(getattr(body, "org_id", "") or "")).strip()
    if not _org_id and isinstance(user, dict):
        _org_id = str(user.get("org_id", "") or "")
    if _org_id:
        from src.domains.mgmt.user.org_db import get_member_role as _gmr
        if not _gmr(str(user.get("id") or ""), _org_id):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "ORG_NOT_MEMBER",
                "message": "不是该组织的成员"})
    
    if not provider:
        provider = _provider_from_hint(body.full_name)
    if not provider:
        
        provider = _provider_from_user_repos(user, body.full_name)
    
    from src.kernel.repo_key import parse_repo_key as _prk
    _raw = body.full_name
    if ":" in _raw:
        _pfx, _powner, _prepo = _prk(_raw)
        if _pfx in _repo_listable_providers() and _powner and _prepo:
            _raw = f"{_powner}/{_prepo}"
            body.full_name = _raw
    
    
    
    if "/" not in _raw:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    owner, repo_name = _raw.rsplit("/", 1)
    if not owner or not repo_name:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})

    
    _listable = _repo_listable_providers()
    _legacy_user_token = ""
    if provider and provider in _listable:
        
        _legacy_user_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=provider)
    else:
        provider, _legacy_user_token = _provider_from_token(user)

    _rk_resolve = to_repo_key(body.full_name, provider=provider)

    _mark_host = _host_status_marker(_rk_resolve, "host_repo")

    def _fail_record(_step: str, _code: str, _status: str = "failed", _err=None) -> None:
        _mark_host(_status, _step, _host_error_text_for(_code, _err))

    
    
    
    _provider_arg = _provider_arg.lower()
    if _provider_arg:
        from src.domains.runtime.public import get_platform_card as _get_platform_card
        if _get_platform_card(_provider_arg) is None:
            _fail_record("hosting_not_implemented", "host_failed")
            raise HTTPException(status_code=422, detail={
                "code": 422, "error_code": "PLATFORM_NOT_REGISTERED",
                "message": f"平台 {_provider_arg} 未在平台卡目录注册，无法托管；"
                           f"请确认平台名或先在平台卡中注册该平台"})

    
    if provider and provider not in _hosting_implemented_providers():
        _fail_record("hosting_not_implemented", "host_failed")
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "HOSTING_NOT_IMPLEMENTED",
            "message": f"平台 {provider} 的托管全流程（bot 合作者/webhook）尚未接入；"
                       f"如 DB 已有托管行可用 /api/repos/{owner}/{repo_name}/repair-host 修复"})
    from src.domains.mgmt.user.db import get_webhook_url
    webhook_url = get_webhook_url()
    if not webhook_url:
        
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
    
    
    
    
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider as _rebuild_wh_url
    webhook_url = _rebuild_wh_url(webhook_url, provider)

    
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config as _get_hcfg
    from src.domains.mgmt.user.repo_manager import _dialect_of as _dialect_of_provider
    _hcfg = _get_hcfg(provider)
    _dialect = _dialect_of_provider(provider)

    
    
    from src.kernel.repo_key import to_repo_key as _to_rk_pre
    
    
    
    _host_owner_conflict(_to_rk_pre(body.full_name, provider=provider), user, _org_id)

    
    
    
    
    
    
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    from src.kernel.credential_errors import (CredentialErrorCode,
                                              credential_error_code_for,
                                              credential_error_detail_for)
    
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
          == CredentialErrorCode.TOKEN_MISSING.value):
        log.info(f"host_repo: credential resolver miss "
                 f"error_code={credential_error_code_for(_cred)}, "
                 f"fallback user token repo={_rk_resolve}")
        api_token = _legacy_user_token
    else:
        _detail = credential_error_detail_for(_cred, _pname_tok)
        _detail["repo_key"] = _rk_resolve
        _fail_record("resolve_token", _host_http_error_code(_detail), _err=_detail)
        raise HTTPException(status_code=_detail["code"], detail=_detail)

    
    
    
    
    
    _cred_source = ((_cred.source or "") if (_cred is not None and _cred.ok) else "")
    _owner_token = _host_identity.resolve_owner_token(_legacy_user_token, _cred_source, api_token)

    
    
    
    
    
    
    
    if request is not None:
        _claim_rk = _to_rk_pre(body.full_name, provider=provider)
        try:
            from src.domains.mgmt.user.db import (
                get_managed_repo_owner_row_strict as _claim_row_of)
            _claim_row = _claim_row_of(_claim_rk) or {}
        except Exception as _ce:  
            log.warning(f"host_repo: claim gate lookup failed ({_claim_rk}): {_ce}")
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                "message": "暂时无法确认该仓库的托管归属，请稍后重试",
                "retryable": True})
        _claim_uid = str(_claim_row.get("host_user_id") or "")
        
        
        if _claim_uid in ("", "0", "None") \
                and not _claim_allowed(user, _claim_rk):
            _raise_claim_forbidden(user, _claim_rk)


    def _path_b_owner_token() -> str:
        if not _owner_token:
            _fail_record("owner_token", "token_missing", "partial")
            
            
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "TOKEN_NOT_BOUND",
                "message": "缺少该平台的用户令牌：托管降级为用户令牌模式需要它，请重新登录或绑定 Token 后重试",
                "missing": ["token"], "step": "owner_token"})
        return _owner_token

    def _finalize_host_write(_repo_key: str, _payload: dict) -> dict:
        from src.api.session_store import ensure_default_agent_sessions
        user_db.mark_user_repo_join(user["id"], _repo_key, is_join=True, is_admin=True)
        ensure_default_agent_sessions(_repo_key)
        user_db.invalidate_user_repos(user["id"])
        _enqueue_backfill_best_effort(
            _repo_key, hosted=dict(_payload or {}).get("hosted", True))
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
                        except Exception as _ae:  
                            log.warning(f"host repo analysis trigger failed org={_org_id} repo={_repo_key}: {_ae}")

                    _th.Thread(target=_analysis_run, name=f"org-analysis-{_org_id}-{_repo_key}",
                               daemon=True).start()
            except Exception as _hook_exc:  
                log.debug(f"host repo org-analysis hook skipped: {_hook_exc}")
        
        
        _payload = dict(_payload or {})
        _payload["org_id"] = str(_org_id or "")
        _payload["org_attached"] = bool(_org_id)
        return _payload

    
    if _dialect == "github_web":
        repo_key = to_repo_key(body.full_name, provider=provider)
        _gh_owner_type = ""

        
        _gh_mark = _host_status_marker(repo_key, f"host_repo {provider}")

        
        gh_bot_username = _hcfg["bot_username"]

        
        
        
        _gh_source = ((getattr(_cred, "source", "") or "")
                      if (_cred is not None and _cred.ok) else "")
        
        
        _gh_bot_token = api_token if _gh_source in ("rc", "global") else ""
        if _gh_source == "rc":
            
            
            
            _gh_bot_username = _bound_repo_bot_username(
                repo_key, api_token, getattr(_cred, "login", "") or "")
            
            
            
            _gh_rc_val = _validate_and_maybe_invalidate_rc(
                provider, api_token, owner, repo_name, _gh_bot_username,
                repo_key, "host_repo GitHub")
            if _gh_rc_val.get("usable"):
                from src.domains.mgmt.user.repo_manager import bot_is_maintainer
                _gh_rc_maint = False
                try:
                    _gh_rc_maint = bot_is_maintainer(
                        provider, api_token, owner, repo_name, _gh_bot_username)
                except Exception:
                    _gh_rc_maint = False
                if not _gh_rc_maint:
                    _gh_owner_type = _repo_owner_type_for_invite(
                        provider, _owner_token or api_token, owner, repo_name)
                    _gh_bot_result = _try_github_bot_collaborator(
                        _owner_token, api_token, _gh_bot_username,
                        owner, repo_name, provider=provider,
                        owner_type=_gh_owner_type)
                    if _gh_bot_result.get("bot_status") != "ok":
                        _raise_bot_permission_required(
                            repo_key, provider,
                            str(_gh_bot_result.get("bot_status") or "verify"),
                            access_level=int(_gh_bot_result.get("access_level") or 0),
                            credential_level="rc_bot",
                            reason=str(_gh_bot_result.get("reason") or _gh_bot_result.get("bot_status") or ""),
                            bot_username=_gh_bot_username,
                            retryable=bool(_gh_bot_result.get("retryable")),
                            upstream_status=int(_gh_bot_result.get("upstream_status") or 0),
                            detail=str(_gh_bot_result.get("detail") or ""),
                            upstream_message=str(_gh_bot_result.get("detail") or ""))
            else:
                _gh_state = str(_gh_rc_val.get("state") or "")
                log.warning(f"host_repo GitHub: repo-level bot credential not usable "
                            f"repo={repo_key} state={_gh_state} "
                            f"reason={_gh_rc_val.get('reason')} "
                            f"http={_gh_rc_val.get('http_code')} -> fall back to invite")
                _gh_source = "global"
                _gh_bot_token = _hcfg["bot_token"] or ""
                _gh_bot_username = gh_bot_username
                
                _owner_token = _host_identity.resolve_owner_token(
                    _legacy_user_token, "global", "")
                _gh_mark("partial", "validate_rc_bot",
                         _host_error_text("credential_invalid_auto_fixable"
                                          if _gh_state == "invalid"
                                          else "upstream_unavailable"))
        else:
            _gh_bot_username = gh_bot_username

        from src.kernel.token_resolver import agent_credential_requires_bot
        _gh_bot_required = agent_credential_requires_bot(provider)
        if _gh_bot_required and not (_gh_bot_token and _gh_bot_username):
            _raise_bot_permission_required(
                repo_key, provider, "credentials_unavailable",
                credential_level="global_bot", mark=_gh_mark,
                reason="credentials_unavailable",
                bot_username=_gh_bot_username)

        _gh_use_path_b = not _gh_bot_token
        from src.domains.mgmt.user.db import (
            clear_managed_repo_webhook_token as _clear_gh_webhook_token,
            get_webhook_secret as _gh_stored_secret_of)
        
        
        _gh_owner_webhook = _owner_webhook_mode(_hcfg, _gh_use_path_b)
        _gh_webhook_secret = _new_webhook_secret() if _gh_owner_webhook else ""
        _gh_hook_token = ""

        try:
            
            
            
            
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
                _owner_type = str(
                    ((_info or {}).get("owner") or {}).get("type") or ""
                ) if isinstance(_info, dict) else ""
                return {"info": _info, "login": _login, "perms": _perms,
                        "owner_type": _owner_type}

            try:
                
                
                
                
                
                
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
                        "step": _HOST_PRECHECK_STEP,
                    })
                if _gh_pre_code in (401, 403):
                    raise HTTPException(status_code=403, detail={
                        "code": 403, "error_code": "PERMISSION_DENIED",
                        "message": "无法访问该 GitHub 仓库（权限不足）：请使用该仓库所有者的凭据，或授予机器人管理员权限后再试",
                        "step": _HOST_PRECHECK_STEP,
                    })
                
                log.warning(f"host_repo GitHub: permission pre-check skipped (network/unknown: {_gh_pre_err})")
            if isinstance(_gh_pre, dict) and _gh_pre.get("info"):
                _gh_info = _gh_pre["info"]
                _gh_login = _gh_pre.get("login", "")
                _gh_perms = _gh_pre.get("perms") or {}
                _gh_owner_type = str(_gh_pre.get("owner_type") or "")
                _gh_is_owner = bool(((_gh_info.get("owner") or {}).get("login") or "") == _gh_login)
                if not _gh_is_owner and not _gh_perms.get("admin"):
                    log.warning(f"host_repo GitHub: permission pre-check failed (owner={_gh_is_owner}, admin={_gh_perms.get('admin', False)}) for {owner}/{repo_name}")
                    raise HTTPException(status_code=403, detail={
                        "code": 403,
                        "error_code": "PERMISSION_DENIED",
                        "message": "无权限托管该 GitHub 仓库：请使用该仓库所有者的凭据，或授予机器人管理员权限后再试",
                        "step": _HOST_PRECHECK_STEP,
                    })

            _bot_result = {"bot_collaborator_needed": False}
            _gh_agent_identity = "owner"
            _gh_credential_level = "user"
            if _gh_bot_token and _gh_bot_username:
                if _gh_source != "rc":
                    _bot_result = _try_github_bot_collaborator(
                        _owner_token, _gh_bot_token, _gh_bot_username,
                        owner, repo_name, provider=provider,
                        owner_type=_gh_owner_type)
                    if _bot_result.get("bot_status") != "ok":
                        _raise_bot_permission_required(
                            repo_key, provider,
                            str(_bot_result.get("bot_status") or "verify"),
                            access_level=int(_bot_result.get("access_level") or 0),
                            credential_level="global_bot",
                            reason=str(_bot_result.get("reason") or _bot_result.get("bot_status") or ""),
                            bot_username=_gh_bot_username,
                            retryable=bool(_bot_result.get("retryable")),
                            upstream_status=int(_bot_result.get("upstream_status") or 0),
                            detail=str(_bot_result.get("detail") or ""),
                            upstream_message=str(_bot_result.get("detail") or ""))
                    _persist_repo_bot_binding(
                        repo_key, _gh_bot_username, _gh_bot_token)
                    _bot_result = {"bot_collaborator_needed": False,
                                   "bot_username": _gh_bot_username,
                                   "bot_status": "ok"}
                    _gh_use_path_b = False
                else:
                    _bot_result = {"bot_collaborator_needed": False,
                                   "bot_username": _gh_bot_username,
                                   "bot_status": "ok"}
                _gh_agent_identity = "bot"
                _gh_credential_level = ("rc_bot" if _gh_source == "rc"
                                        else "global_bot")
            if _gh_agent_identity != "bot":
                _gh_mark("partial", "agent_identity_owner",
                         "未配置全局机器人，使用仓库所有者身份")
                try:
                    from src.domains.mgmt.auth.audit import log_audit as _gh_log_owner
                    _gh_log_owner("repo_agent_identity_fallback",
                                  user_id=str(user.get("id") or ""),
                                  operator_id=str(user.get("id") or ""),
                                  detail={"repo_key": repo_key, "provider": provider,
                                          "agent_identity": "owner",
                                          "credential_level": "user",
                                          "reason": "global_bot_not_configured"})
                except Exception as e:
                    log.warning(f"host_repo: owner fallback audit failed repo={repo_key}: {e}")
            _audit_agent_identity_event(
                repo_key, provider, _gh_agent_identity, _gh_credential_level,
                user_id=user.get("id") or "",
                reason="" if _gh_agent_identity == "bot" else "global_bot_not_configured")

            _find_hook = _hcfg["find_webhook"]
            if _gh_source == "rc":
                
                
                
                existing_id = _find_hook(_owner_token, owner, repo_name, webhook_url)
            else:
                existing_id = with_oauth_token(
                    user, provider,
                    lambda t: _find_hook(t, owner, repo_name, webhook_url))
            if existing_id:
                
                
                
                
                _gh_reuse = _apply_webhook_reuse(
                    _hcfg, repo_key, existing_id, _gh_owner_webhook,
                    stored_secret=(_gh_stored_secret_of(repo_key) if _gh_owner_webhook else ""),
                    actor_user_id=user.get("id") or 0,
                    
                    
                    
                    
                    verify_args_provider=(lambda: ((_owner_token, owner, repo_name)
                                                   if _owner_token else None)),
                    remove_args_provider=lambda: (_path_b_owner_token(), owner, repo_name),
                    mark=_gh_mark, entry="host_repo GitHub", webhook_url=webhook_url)
                existing_id = _gh_reuse["hook_id"]
                _gh_webhook_secret = _gh_reuse["secret"]
                _hook_rebuilt = _reuse_rebuilt(_gh_reuse)
                
            if existing_id:
                if existing_id:
                    
                    
                    
                    _gh_db_wh_token = "" if (_gh_use_path_b or _gh_owner_webhook) else api_token
                    user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=existing_id,
                                             **{_hcfg["db_token_field"]: _gh_db_wh_token,
                                                _hcfg["db_bot_token_field"]: ("" if _gh_use_path_b else _gh_bot_token)},
                                             bot_username=(_gh_bot_username if not _gh_use_path_b else ""), org_id=_org_id,
                                             host_user_id=(user["id"] if _gh_use_path_b else 0), webhook_secret=_gh_webhook_secret,
                                             webhook_url=webhook_url)
                    if _gh_owner_webhook:
                        
                        _clear_gh_webhook_token(repo_key, provider)
                    return _apply_credential_gate(
                        repo_key,
                        {"message": ("仓库已托管（已重建 webhook）" if _hook_rebuilt
                                     else "仓库已托管（复用已有 webhook）"),
                         "webhook_id": existing_id,
                         "webhook_verified": _gh_reuse.get("verified"), **_bot_result},
                        _mark_fn=_gh_mark, _finalize=_finalize_host_write)

            # 建 webhook 是仓库管理员动作，必须用仓库所有者令牌：GitHub 只允许仓库
            # admin 管理 webhook，而平台机器人通常只有 push（POST /hooks 返回 404）。
            # 密钥固定用随机值，绝不复用令牌本身——令牌刷新/重新登录后验签不能失效。
            _gh_hook_token = _path_b_owner_token()
            if not _gh_webhook_secret:
                _gh_webhook_secret = _new_webhook_secret()
            hook_id = _hcfg["setup_webhook"](
                _gh_hook_token, owner, repo_name, webhook_url,
                **_hcfg["setup_webhook_kwargs"](_gh_webhook_secret, _gh_hook_token, True))
            _audit_hook_created(repo_key, provider, hook_id, user.get("id") or 0,
                                entry="host_repo_github", after_rebuild=_hook_rebuilt)
            from src.domains.runtime.onboarding import cleanup_stale_repo_data
            cleanup_stale_repo_data(repo_key)
            
            _gh_db_wh_token = ""
            user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=hook_id,
                                     **{_hcfg["db_token_field"]: _gh_db_wh_token,
                                        _hcfg["db_bot_token_field"]: ("" if _gh_use_path_b else _gh_bot_token)},
                                     bot_username=(_gh_bot_username if not _gh_use_path_b else ""), org_id=_org_id,
                                     host_user_id=(user["id"] if _gh_use_path_b else 0), webhook_secret=_gh_webhook_secret,
                                     webhook_url=webhook_url)
            if _gh_owner_webhook:
                
                _clear_gh_webhook_token(repo_key, provider)
            return _apply_credential_gate(
                repo_key, {"message": "仓库托管成功", "webhook_id": hook_id, **_bot_result},
                _mark_fn=_gh_mark, _finalize=_finalize_host_write)
        except HTTPException as _he:
            
            
            _he_detail = getattr(_he, "detail", None)
            _gh_mark("partial", _host_fail_step(_he_detail),
                     _host_error_text_for(_host_http_error_code(_he_detail), _he_detail))
            
            _post_failure_reconcile(
                repo_key, provider, owner, repo_name,
                _gh_hook_token or _owner_token or api_token, webhook_url,
                str(_he_detail or _he)[:_ERR_TEXT_MAX])
            raise
        except Exception as e:
            
            
            _gh_code = _classify_host_failure(e, "github_web")
            _gh_mark("partial", "github_host", _host_error_text_for(_gh_code, e))
            log.warning(f"host_repo GitHub failed: {e}")
            
            _post_failure_reconcile(
                repo_key, provider, owner, repo_name,
                _gh_hook_token or _owner_token or api_token, webhook_url,
                str(e)[:_ERR_TEXT_MAX])
            
            raise _host_failure_exception("github_host", e, _gh_code)

    
    
    
    global_bot_token = _hcfg["bot_token"]
    global_bot_username = _hcfg["bot_username"]

    
    
    
    
    _vcs_source = _cred_source

    
    
    
    
    repo_key = to_repo_key(body.full_name, provider=provider)
    _mark = _host_status_marker(repo_key)
    _bot_usable = False
    if _vcs_source == "rc":
        _rc_user = (getattr(_cred, "login", "") or "") or _bound_repo_bot_username(
            repo_key, api_token, "")
        _rc_val = _validate_and_maybe_invalidate_rc(
            provider, api_token, owner, repo_name, _rc_user, repo_key, "host")
        if _rc_val.get("usable"):
            from src.domains.mgmt.user.repo_manager import bot_is_maintainer
            _rc_maint = False
            try:
                _rc_maint = bot_is_maintainer(provider, api_token, owner, repo_name, _rc_user)
            except Exception:
                _rc_maint = False
            if not _rc_maint:
                _mark("partial", "invite_bot", "")
                _ensure_bot_identity_for_hosting(
                    repo_key, owner, repo_name, api_token, _rc_user,
                    _owner_token, provider, credential_level="rc_bot")
            _bot_usable = True
            log.info(f"host: repo bound to repo-level bot (source=rc) and maintenance "
                     f"verified, skip global bot invite {owner}/{repo_name}")
        else:
            _rc_state = str(_rc_val.get("state") or "")
            log.warning(f"host: repo-level bot credential not usable "
                        f"repo={repo_key} state={_rc_state} "
                        f"reason={_rc_val.get('reason')} http={_rc_val.get('http_code')} "
                        f"-> fall back to invite")
            
            _vcs_source = "global"
            
            
            _owner_token = _host_identity.resolve_owner_token(
                _legacy_user_token, "global", "")
            _mark("partial", "validate_rc_bot",
                  _host_error_text("credential_invalid_auto_fixable"
                                   if _rc_state == "invalid"
                                   else "upstream_unavailable"))

    
    
    
    
    
    _use_path_b = resolve_use_path_b(_hcfg, global_bot_token)
    if _use_path_b:
        
        
        webhook_token = _path_b_owner_token()
        
        _webhook_secret = _new_webhook_secret()
    else:
        
        webhook_token = global_bot_token
        _webhook_secret = ""
        if webhook_token and global_bot_username:
            from src.domains.mgmt.user.repo_manager import (bot_is_maintainer,
                                                            ensure_bot_maintainer)
            _wh_maint = False
            try:
                _wh_maint = bot_is_maintainer(
                    provider, webhook_token, owner, repo_name, global_bot_username)
            except Exception:
                _wh_maint = False
            if not _wh_maint:
                _wh_owner_type = _repo_owner_type_for_invite(
                    provider, _owner_token, owner, repo_name)
                _wh_out = ensure_bot_maintainer(
                    provider, owner, repo_name, webhook_token,
                    global_bot_username, _owner_token,
                    owner_type=_wh_owner_type) or {}
                if not _wh_out.get("ok"):
                    if _token_401_rejected(_owner_token):
                        _mark("partial", "invite_bot",
                              _GITCODE_401_MESSAGES["user_token"])
                        raise HTTPException(
                            status_code=502,
                            detail=_gitcode_webhook_502_detail(
                                401, owner, repo_name,
                                credential=_credential_subject_for(
                                    _owner_token, use_path_b=_use_path_b,
                                    vcs_source=_vcs_source),
                                fallback_state=_pat_fallback_state_for(_owner_token)))
                    _raise_bot_permission_required(
                        repo_key, provider,
                        str(_wh_out.get("bot_status") or _wh_out.get("reason") or "verify"),
                        access_level=int(_wh_out.get("access_level") or 0),
                        credential_level="global_bot",
                        reason=str(_wh_out.get("reason") or _wh_out.get("bot_status") or ""),
                        bot_username=global_bot_username,
                        retryable=bool(_wh_out.get("retryable")),
                        upstream_status=int(_wh_out.get("upstream_status") or 0),
                        detail=str(_wh_out.get("detail") or ""))

    
    
    
    
    try:
        if _dialect == "gitlab_v4":
            
            _gitlab_host_precheck(provider, owner, repo_name, _owner_token)
        else:
            _v5_host_precheck(provider, owner, repo_name, _owner_token, user, _fail_record)
    except HTTPException as _he:
        if _dialect == "gitlab_v4":
            
            _he_detail = getattr(_he, "detail", None)
            _fail_record(_host_fail_step(_he_detail), _host_http_error_code(_he_detail),
                         "partial", _err=_he_detail)
        raise

    try:
        from src.domains.mgmt.user.repo_manager import add_collaborator, accept_invite_for_repo, get_member_permission, _PermissionProbeError
        
        
        

        
        
        
        
        
        if _dialect == "gitlab_v4":
            user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=None,
                                     host_user_id=str(user["id"]), org_id=_org_id)
            _mark("hosting", "reserve", "")

        
        
        
        
        
        
        
        
        
        
        
        if _vcs_source == "rc":
            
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
        from src.kernel.token_resolver import agent_credential_requires_bot
        _global_bot_required = agent_credential_requires_bot(provider)
        _global_bot_ready = bool(global_bot_token and global_bot_username)
        if not _bot_usable and _global_bot_required and not _global_bot_ready:
            _raise_bot_permission_required(
                repo_key, provider, "credentials_unavailable",
                credential_level="global_bot",
                reason="credentials_unavailable",
                bot_username=global_bot_username)
        if not _bot_usable and _global_bot_ready and _owner_token:
            _mark("partial", "invite_bot", "")
            try:
                _ensure_bot_identity_for_hosting(
                    repo_key, owner, repo_name, global_bot_token,
                    global_bot_username, _owner_token, provider,
                    accept_fn=lambda _t, _o, _r: accept_invite_for_repo(_t, _o, _r, provider))
            except HTTPException as _bhe:
                _bd = getattr(_bhe, "detail", None)
                if (isinstance(_bd, dict)
                        and _bd.get("error_code") == "bot_permission_required"
                        and _token_401_rejected(_owner_token)):
                    _mark("partial", "invite_bot", _GITCODE_401_MESSAGES["user_token"])
                    raise HTTPException(
                        status_code=502,
                        detail=_gitcode_webhook_502_detail(
                            401, owner, repo_name,
                            credential=_credential_subject_for(
                                _owner_token, use_path_b=_use_path_b,
                                vcs_source=_vcs_source),
                            fallback_state=_pat_fallback_state_for(_owner_token)))
                raise
            _bot_usable = True
        if not _bot_usable and _global_bot_ready:
            _raise_bot_permission_required(
                repo_key, provider, "owner_token", credential_level="global_bot",
                reason="owner_token", bot_username=global_bot_username)
        elif not _bot_usable:
            log.info(f"host: no global bot configured for {provider}; "
                     f"allow explicit owner identity for {owner}/{repo_name}")

        if _bot_usable and _vcs_source == "rc":
            _credential_level = "rc_bot"
        elif _bot_usable:
            _credential_level = "global_bot"
        else:
            _credential_level = "user"
        _agent_identity = "bot" if _bot_usable else "owner"
        if _agent_identity != "bot":
            _mark("partial", "agent_identity_owner",
                  "未配置全局机器人，使用仓库所有者身份")
            try:
                from src.domains.mgmt.auth.audit import log_audit as _log_owner
                _log_owner("repo_agent_identity_fallback",
                           user_id=str(user.get("id") or ""),
                           operator_id=str(user.get("id") or ""),
                           detail={"repo_key": repo_key, "provider": provider,
                                   "agent_identity": "owner",
                                   "credential_level": "user",
                                   "reason": "global_bot_not_configured"})
            except Exception as e:
                log.warning(f"create_new_repo: owner fallback audit failed repo={repo_key}: {e}")
        _audit_agent_identity_event(
            repo_key, provider, _agent_identity, _credential_level,
            user_id=user.get("id") or "",
            reason="" if _bot_usable else "global_bot_not_configured")

        
        
        
        _owner_webhook = _owner_webhook_mode(_hcfg, _use_path_b)
        try:
            existing_id = _hcfg["find_webhook"](webhook_token, owner, repo_name, webhook_url)
        except Exception as _fe:
            
            
            log.warning(f"host: query existing webhook failed: {_fe}")
            _fe_code = _classify_host_failure(
                _fe, _hcfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
            _fe_status = _upstream_status_code(_fe)
            from src.domains.mgmt.user.db import set_host_status as _shs
            _shs(repo_key, "webhook_missing", "query_webhook",
                 _credential_401_message(webhook_token, use_path_b=_use_path_b,
                                         vcs_source=_vcs_source)
                 if _fe_status == 401 else _host_error_text_for(_fe_code, _fe))
            
            
            _post_failure_reconcile(repo_key, provider, owner, repo_name,
                                    webhook_token, webhook_url, str(_fe)[:_ERR_TEXT_MAX])
            
            
            
            # Issue #5993 能力位（原 #7632 的方言分支收敛）：gitee_v5 家族的
            # 401/404 上报可操作 502 详情，读 hcfg 能力位（卡派生），不写方言二元分支。
            if _hcfg.get("webhook_query_40x_detail") and _fe_status in (401, 404):
                raise HTTPException(
                    status_code=502,
                    detail=_gitcode_webhook_502_detail(
                        _fe_status, owner, repo_name,
                        credential=_credential_subject_for(
                            webhook_token, use_path_b=_use_path_b,
                            vcs_source=_vcs_source),
                        fallback_state=(_pat_fallback_state_for(webhook_token)
                                        if _fe_status == 401 else "")))
            if _fe_code in _HOST_PERMISSION_CODES or _fe_code == "rate_limited":
                raise _host_failure_exception("query_webhook", _fe, _fe_code)
            raise HTTPException(status_code=502, detail={
                "code": 502, "error_code": "WEBHOOK_QUERY_FAILED",
                "message": "查询现有 webhook 失败，未重复创建，请稍后重试托管",
                "host_status": "webhook_missing", "missing": ["webhook"],
                "step": "query_webhook",
            })
        if existing_id:
            
            
            
            
            
            
            
            _reuse = _apply_webhook_reuse(
                _hcfg, repo_key, existing_id, _owner_webhook,
                remove_args=(webhook_token, owner, repo_name),
                actor_user_id=user.get("id") or 0, mark=_mark, entry="host_repo",
                webhook_url=webhook_url)
            existing_id = _reuse["hook_id"]
            _webhook_secret = _reuse["secret"]
            _hook_rebuilt = _reuse_rebuilt(_reuse)
        if existing_id:
            
            _db_webhook_token = ""  
            user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=existing_id,
                                     **{_hcfg["db_token_field"]: _db_webhook_token,
                                        _hcfg["db_bot_token_field"]: _bot_db_fields(_hcfg, usable=_bot_usable)[0]},
                                     bot_username=_bot_db_fields(_hcfg, usable=_bot_usable)[1],
                                     org_id=_org_id,
                                     host_user_id=(user["id"] if (_use_path_b and _vcs_source != "rc") else 0), webhook_secret=_webhook_secret,
                                     webhook_url=webhook_url)
            return _apply_credential_gate(
                repo_key, {"message": ("仓库已托管（已重建 webhook）" if _hook_rebuilt
                                       else "仓库已托管（复用已有 webhook）"),
                           "webhook_id": existing_id,
                           "webhook_verified": _reuse.get("verified"),
                           "agent_identity": _agent_identity,
                           "credential_level": _credential_level},
                _mark_fn=(None if _agent_identity != "bot" else _mark),
                _finalize=_finalize_host_write)

        
        try:
            hook_id = _hcfg["setup_webhook"](
                webhook_token, owner, repo_name, webhook_url,
                
                **_hcfg["setup_webhook_kwargs"](
                    _webhook_secret, webhook_token, _owner_webhook))
            _audit_hook_created(repo_key, provider, hook_id, user.get("id") or 0,
                                entry="host_repo", after_rebuild=_hook_rebuilt)
        except RuntimeError as _wh_err:
            
            import re as _re
            _msg = str(_wh_err)
            _codes = _re.findall(r"\((\d{3})\)", _msg)
            _code = int(_codes[0]) if _codes else 0
            _mark("webhook_missing", "create_webhook",
                  _credential_401_message(webhook_token, use_path_b=_use_path_b,
                                          vcs_source=_vcs_source)
                  if _code == 401 else _host_error_text(
                      "permission_denied" if _code == 403 else
                      "repo_not_found" if _code == 404 else "webhook_failed"))
            
            
            _post_failure_reconcile(repo_key, provider, owner, repo_name,
                                    webhook_token, webhook_url, _msg[:_ERR_TEXT_MAX])
            if _code in (401, 404):
                raise HTTPException(
                    status_code=502,
                    detail=_gitcode_webhook_502_detail(
                        _code, owner, repo_name,
                        credential=_credential_subject_for(
                            webhook_token, use_path_b=_use_path_b,
                            vcs_source=_vcs_source),
                        fallback_state=(_pat_fallback_state_for(webhook_token)
                                        if _code == 401 else "")))
            raise
        
        from src.domains.runtime.onboarding import cleanup_stale_repo_data
        cleanup_stale_repo_data(repo_key)
        
        _db_webhook_token = ""  
        user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=hook_id,
                                 **{_hcfg["db_token_field"]: _db_webhook_token,
                                    _hcfg["db_bot_token_field"]: _bot_db_fields(_hcfg, usable=_bot_usable)[0]},
                                 bot_username=_bot_db_fields(_hcfg, usable=_bot_usable)[1],
                                 org_id=_org_id,
                                 host_user_id=(user["id"] if (_use_path_b and _vcs_source != "rc") else 0), webhook_secret=_webhook_secret,
                                 webhook_url=webhook_url)
        return _apply_credential_gate(
            repo_key, {"message": "仓库托管成功", "webhook_id": hook_id,
                       "web_url": _repo_web_url(repo_key),
                       "agent_identity": _agent_identity,
                       "credential_level": _credential_level},
            _mark_fn=(None if _agent_identity != "bot" else _mark),
            _finalize=_finalize_host_write)
    except HTTPException:
        raise
    except Exception as e:
        
        _outer_code = _classify_host_failure(
            e, _hcfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
        try:
            _mark("partial", "host_setup", _host_error_text_for(_outer_code, e))
        except Exception:
            pass
        log.warning(f"host_repo failed (outer): {e}")
        
        
        _post_failure_reconcile(repo_key, provider, owner, repo_name,
                                webhook_token, webhook_url, str(e)[:_ERR_TEXT_MAX])
        
        
        raise _host_failure_exception("host_setup", e, _outer_code)


def _bot_db_fields(cfg: dict, usable: "bool | None" = None) -> tuple:
    tok = str(cfg.get("bot_token") or "")
    ok = bool(tok) if usable is None else bool(usable and tok)
    return (tok, str(cfg.get("bot_username") or "")) if ok else ("", "")


def _vcs_role_label(provider: str, result: dict) -> tuple[str, str]:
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
    except Exception:  
        identity = None
    token = user_db.get_user_platform_token(uid, prov)
    if not token and identity:
        token = str(identity.get("access_token") or "")
    if not token:
        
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
        except Exception:  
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
    except Exception as exc:  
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
    except Exception:  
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
        _raw_keys = ([_rk] if _rk else []) + list(_cands or [])
        _raw_keys.extend(repo_key_candidates(f"{owner}/{repo}"))
        _keys = []
        _seen_keys = set()
        for _k in _raw_keys:
            if not _k:
                continue
            _norm_k = to_repo_key(_k)
            if _norm_k in _seen_keys:
                continue
            _seen_keys.add(_norm_k)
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
        from src.api.deps import check_repo_access
        check_repo_access(user, _k)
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
        from src.domains.mgmt.repo_hosting import is_repo_hosted
        if is_repo_hosted(_f["repo_key"]):
            from src.api.deps import check_repo_access
            check_repo_access(user, _f["repo_key"])
        return {"repo_key": _f["repo_key"], "registered": False,
                "host_status": _f["status"], "host_step": _f["step"],
                "host_error": _f["error"], "updated_at": _f["updated_at"]}
    _fallback = _keys[0] if _keys else to_repo_key(f"{owner}/{repo}", provider=provider)
    from src.domains.mgmt.repo_hosting import is_repo_hosted
    if is_repo_hosted(_fallback):
        from src.api.deps import check_repo_access
        check_repo_access(user, _fallback)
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
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config, _PermissionProbeError
    from src.domains.mgmt.user.db import get_webhook_url, set_host_status
    from src.api.deps import get_user_token_with_refresh, get_user_github_token_with_refresh

    
    
    
    
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
    repo_key, _rk_cands = _resolve_rk(f"{owner}/{repo}", provider=provider)
    if not repo_key:
        if _rk_cands:
            
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "error_code": "REPO_PLATFORM_AMBIGUOUS",
                "message": "同名仓库在多个平台都有托管，请先选择具体平台再修复托管",
                "candidates": _rk_cands,
            })
        repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    from src.api.deps import check_repo_write_access
    from src.domains.mgmt.user.db import managed_repo_exists

    
    _mark = _host_status_marker(repo_key, "repair_host")

    
    _provider, _, _ = parse_repo_key(repo_key)
    
    api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=_provider)
    if not api_token:
        _mark("partial", "user_token", _host_error_text("token_missing"))
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_NOT_BOUND",
            "message": "缺少用户 API Token，请重新登录",
            "missing": ["token"], "step": "user_token"})

    
    
    
    try:
        check_repo_write_access(user, repo_key, "repo.settings.write")
    except HTTPException:
        if managed_repo_exists(repo_key):
            raise
        log.info(f"repair_host: unregistered repo {repo_key} enters claim gate")

    _require_repair_hosting(user, repo_key, "修复托管", api_token=api_token)

    # 托管修复需求：修复托管不改托管归属——路径 A 写回时显式保留现有 host_user_id，
    # 避免 add_managed_repo 在传入 bot token 时把它清空（也会误清 rehost 刚设的托管人）。
    _preserve_host_user_id = _repair_preserve_host_user_id(repo_key)

    _cfg = get_hosting_provider_config(_provider)
    bot_token = _cfg["bot_token"]
    bot_username = _cfg["bot_username"]
    _repair_owner_type = _repo_owner_type_for_invite(
        _provider, api_token, owner, repo)
    _rc_bot_ready = False
    _rc_bot_token = ""
    _rc_bot_username = ""

    
    
    
    
    
    
    
    _rc_token = ""
    _rc_user = ""
    try:
        from src.domains.mgmt.public import repo_credential_value as _rc_read
        from src.domains.mgmt.user.db import get_managed_repo_bot_username as _rc_user_read
        from src.domains.mgmt.user.repo_manager import (
            validate_repo_bot_credential as _validate_rc_readonly,
            bot_is_maintainer,
            ensure_bot_maintainer,
        )
        _rc_token = _rc_read(repo_key, "bot") or ""
        if _rc_token:
            _rc_user = _rc_user_read(repo_key) or ""
            _rc_val = _validate_rc_readonly(
                _provider, _rc_token, owner, repo, _rc_user)
            _rc_state = str(_rc_val.get("state") or "")
            if not _rc_val.get("usable"):
                log.warning(f"repair_host: repo-level bot credential not usable; "
                            f"keep credential repo={repo_key} state={_rc_state} "
                            f"reason={_rc_val.get('reason')} "
                            f"http={_rc_val.get('http_code')}")
                _mark("partial", "validate_rc_bot",
                      _host_error_text("credential_invalid_auto_fixable"
                                       if _rc_state == "invalid"
                                       else "upstream_unavailable"))
            else:
                _rc_maint = False
                try:
                    _rc_maint = bot_is_maintainer(
                        _provider, _rc_token, owner, repo, _rc_user)
                except Exception:
                    _rc_maint = False
                if not _rc_maint:
                    _out = ensure_bot_maintainer(
                        _provider, owner, repo, _rc_token, _rc_user, api_token,
                        owner_type=_repair_owner_type) or {}
                    if not _out.get("ok"):
                        _raise_bot_permission_required(
                            repo_key, _provider,
                            str(_out.get("bot_status") or _out.get("reason") or "verify"),
                            access_level=int(_out.get("access_level") or 0),
                            credential_level="rc_bot",
                            reason=str(_out.get("reason") or _out.get("bot_status") or ""),
                            bot_username=_rc_user,
                            retryable=bool(_out.get("retryable")),
                            upstream_status=int(_out.get("upstream_status") or 0),
                            detail=str(_out.get("detail") or ""),
                            upstream_message=str(_out.get("detail") or ""),
                            mark=lambda *a, **k: _mark(
                                "bot_missing", "check_rc_bot",
                                "仓库机器人已配置但凭据不可用"))
                    _rc_maint = True
                if _rc_maint:
                    _rc_bot_ready = True
                    _rc_bot_token = _rc_token
                    _rc_bot_username = _rc_user
    except HTTPException:
        raise
    except Exception as _rc_val_err:  # noqa: BLE001 - 校验失败不阻断修复主流程
        log.warning(f"repair_host: validate repo bot credential skipped: {type(_rc_val_err).__name__}")

    
    
    _effective_bot_token = _rc_bot_token if _rc_bot_ready else bot_token
    _effective_bot_username = _rc_bot_username if _rc_bot_ready else bot_username
    _use_path_b = resolve_use_path_b(_cfg, _effective_bot_token)
    
    
    _owner_webhook = _owner_webhook_mode(_cfg, _use_path_b)
    _webhook_secret = resolve_hosting_webhook_secret(generate=_new_webhook_secret)

    
    webhook_url = get_webhook_url()
    if not webhook_url:
        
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
    
    
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider as _rebuild_wh_url
    webhook_url = _rebuild_wh_url(webhook_url, _provider)

    from src.kernel.token_resolver import agent_credential_requires_bot

    def _repair_mark(_status, _step, _msg):
        _mark(_status, _step, _msg)

    _global_bot_required = agent_credential_requires_bot(_provider)
    _global_bot_ready = bool(bot_token and bot_username)
    if _rc_bot_ready:
        bot_ok = True
        _repair_agent_identity = "bot"
        _repair_credential_level = "rc_bot"
    elif _global_bot_required and not _global_bot_ready:
        _raise_bot_permission_required(
            repo_key, _provider, "credentials_unavailable",
            credential_level="global_bot", mark=_repair_mark,
            reason="credentials_unavailable",
            bot_username=bot_username)
    elif _global_bot_ready:
        try:
            _ensure_bot_identity_for_hosting(
                repo_key, owner, repo, bot_token, bot_username, api_token, _provider,
                owner_type=_repair_owner_type)
        except _PermissionProbeError as _rl:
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
        bot_ok = True
        _repair_agent_identity = "bot"
        _repair_credential_level = "global_bot"
    else:
        bot_ok = False
        _repair_agent_identity = "owner"
        _repair_credential_level = "user"
        _mark("partial", "agent_identity_owner",
              "未配置全局机器人，使用仓库所有者身份")
        try:
            from src.domains.mgmt.auth.audit import log_audit as _repair_log_owner
            _repair_log_owner("repo_agent_identity_fallback",
                              user_id=str(user.get("id") or ""),
                              operator_id=str(user.get("id") or ""),
                              detail={"repo_key": repo_key, "provider": _provider,
                                      "agent_identity": "owner",
                                      "credential_level": "user",
                                      "reason": "global_bot_not_configured"})
        except Exception as e:
            log.warning(f"repair_host: owner fallback audit failed repo={repo_key}: {e}")

    
    
    _wh_token = api_token if _owner_webhook else _effective_bot_token
    
    
    _wh_password = _webhook_password_for_entry(_webhook_secret)

    _find_fn = _cfg["find_webhook"]
    _setup_fn = _cfg["setup_webhook"]

    hid = None
    _reuse: dict = {}
    _hook_rebuilt = False
    try:
        hid = _find_fn(_wh_token, owner, repo, webhook_url)
    except Exception as _fe:
        
        
        log.warning(f"repair_host: query existing webhook failed: {_fe}")
        _qe_code = _classify_host_error(_fe)
        if _qe_code == "rate_limited":
            
            
            _qe_result = {"status": "error", "host_status": "webhook_missing",
                          "missing": ["webhook"], "step": "query_webhook",
                          "message": _host_error_text_for(_qe_code, _fe),
                          "retryable": True,
                          "retry_after": _upstream_retry_after(_fe)}
        else:
            
            
            
            _qe_text = (_HOST_ERROR_TEXT.get(_qe_code)
                        if _qe_code in _HOST_PERMISSION_CODES
                        else "查询现有 webhook 失败，未重复创建：请稍后重试修复")
            _qe_result = {"status": "error", "host_status": "webhook_missing",
                          "missing": ["webhook"], "step": "query_webhook",
                          "message": _qe_text}
        
        
        _mark("webhook_missing", "query_webhook", _host_error_text_for(_qe_code, _fe))
        
        _post_failure_reconcile(repo_key, _provider, owner, repo, _wh_token,
                                webhook_url, str(_fe)[:_ERR_TEXT_MAX])
        
        _raise_host_failure(_qe_result, _qe_code)
    if hid:
        
        
        
        
        _reuse = resolve_webhook_reuse(
            _cfg, repo_key, hid, _owner_webhook,
            remove_args=(_wh_token, owner, repo),
            actor_user_id=user.get("id") or 0, webhook_url=webhook_url)
        hid = _reuse["hook_id"]
        _webhook_secret = _reuse["secret"]
        _wh_password = _webhook_password_for_entry(_webhook_secret)
        
        _hook_rebuilt = _reuse_rebuilt(_reuse)
        if _reuse.get("action") == WEBHOOK_REUSE_ERROR:
            _mark("webhook_mismatch", "webhook_mismatch",
                  _host_error_text("webhook_mismatch"))
            log.warning(f"repair_host: webhook reuse failed ({_reuse['reason']}) "
                        f"repo={repo_key} hook={_reuse['hook_id']}, nothing written")
            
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
                            **_cfg["setup_webhook_kwargs"](_wh_password, _effective_bot_token, _owner_webhook))
            _audit_hook_created(repo_key, _provider, hid, user.get("id") or 0,
                                entry="repair_host",
                                after_rebuild=_hook_rebuilt)
            # 新建后回读上游确认 webhook 真实存在且 id 一致，结果写入 webhook_verified。
            try:
                _readback_id = _find_fn(_wh_token, owner, repo, webhook_url)
                _reuse["verified"] = bool(hid and _readback_id == hid)
                if not _reuse["verified"]:
                    _reuse["missing"] = ["webhook"]
            except Exception as _verify_exc:
                log.warning(f"repair_host: verify created webhook failed "
                            f"({owner}/{repo} hook={hid}): {_verify_exc}")
                _reuse["verified"] = False
                _reuse["missing"] = ["webhook"]
        except Exception as _we:
            log.warning(f"repair_host: create webhook failed: {_we}")
            _we_code = _classify_host_failure(
                _we, _cfg.get("webhook_dialect", ""), use_path_b=_use_path_b)
            _we_text = _host_error_text_for(_we_code, _we)
            _mark("webhook_missing", "create_webhook", _we_text)
            
            
            _post_failure_reconcile(repo_key, _provider, owner, repo, _wh_token,
                                    webhook_url, str(_we)[:_ERR_TEXT_MAX])
            _we_result = {"status": "error", "host_status": "webhook_missing",
                          "missing": ["webhook"], "step": "create_webhook",
                          "message": _we_text}
            if _we_code == "rate_limited":
                
                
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

    
    try:
        from src.domains.mgmt.user.db import add_managed_repo
        # owner 模式（路径 B / github_web）写空串（不写 stale 用户 token），验签依赖 webhook_secret
        _db_wh_token = "" if _owner_webhook else _wh_token
        _bot_tok_db, _bot_name_db = _bot_db_fields(_cfg, usable=bot_ok)
        if _rc_bot_ready:
            _bot_tok_db = _rc_bot_token
            _bot_name_db = _rc_bot_username
        _db_kwargs = {
            "webhook_id": hid,
            "bot_username": _bot_name_db,
            "webhook_secret": _webhook_secret,
            "host_user_id": _preserve_host_user_id,
            
            "webhook_url": webhook_url,
            _cfg["db_token_field"]: _db_wh_token,
            _cfg["db_bot_token_field"]: _bot_tok_db,
        }
        add_managed_repo(repo_key, owner, repo, **_db_kwargs)
        _audit_agent_identity_event(
            repo_key, _provider, _repair_agent_identity, _repair_credential_level,
            user_id=user.get("id") or "", reason="" if bot_ok else "bot_not_maintainer")
        if not _owner_webhook:
            from src.domains.mgmt.user.db import clear_managed_repo_webhook_secret as _clear_secret
            if not _clear_secret(repo_key, actor_user_id=user.get("id") or 0):
                _mis = _host_error_text("webhook_mismatch")
                set_host_status(repo_key, "webhook_mismatch", "clear_webhook_secret", _mis)
                return {"status": "error", "host_status": "webhook_mismatch",
                        "missing": ["webhook"], "step": "clear_webhook_secret",
                        "webhook_id": hid,
                        "message": "托管未修复：库内旧验签密钥未清除，投递仍会 403，请稍后重试修复"}
    except Exception as _e:
        log.warning(f"repair_host: write back webhook_id failed: {_e}")
    if _reuse.get("verified") is False or (_reuse.get("missing") or []):
        _v_missing = list(_reuse.get("missing") or ["webhook"]) or ["webhook"]
        _mark("webhook_missing", "verify_webhook",
              _host_error_text("webhook_failed"))
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "WEBHOOK_VERIFY_FAILED",
            "message": "webhook 构建结果未通过验证，托管未修复",
            "status": "error", "host_status": "webhook_missing",
            "missing": _v_missing, "step": "verify_webhook",
            "webhook_verified": False, "webhook_id": hid})
    _final_host_status = "" if _repair_agent_identity == "bot" else "partial"
    set_host_status(repo_key, _final_host_status,
                    "" if not _final_host_status else "agent_identity_owner",
                    "" if not _final_host_status else "未配置全局机器人，使用仓库所有者身份")
    return {"status": "ok", "host_status": _final_host_status, "missing": [], "step": "done", "webhook_id": hid,
            "webhook_verified": _reuse.get("verified"),
            "agent_identity": _repair_agent_identity,
            "credential_level": _repair_credential_level,
            "message": "托管已修复（webhook 已就绪）" if _use_path_b else "托管已修复（bot 已加入成员，webhook 已就绪）"}


def _resolve_backfill_repo_key(owner: str, repo: str, provider: str) -> str:
    """Issue #7692：按已托管前缀解析仓库 key（同名仓跨平台隔离）。"""
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.repo_key_resolve import resolve_repo_key as _resolve_rk
    _rk, _ = _resolve_rk(f"{owner}/{repo}", provider=provider)
    return _rk or to_repo_key(f"{owner}/{repo}", provider=provider)


@router.post("/{owner}/{repo}/issue-backfill",
             operation_id="repos_issue_backfill_start",
             summary="Batch sync historical issues",
             description="Issue #7692: enqueue (or reuse) a batch that re-emits issue_opened for open issues not yet in the pipeline. Same repo runs at most one batch at a time; re-running skips already-backfilled issues via idempotency keys.")
@audited
def start_repo_issue_backfill(owner: str, repo: str,
                              provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                              user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import issue_backfill_start
    repo_key = _resolve_backfill_repo_key(owner, repo, provider)
    _require_repo_admin(user, repo_key, "触发历史 Issue 回填")
    return issue_backfill_start(repo_key, trigger="manual")


@router.get("/{owner}/{repo}/issue-backfill",
            operation_id="repos_issue_backfill_get",
            summary="Get historical issue backfill result",
            description="Issue #7692: returns a batch (latest when batch_id empty) with per-issue success/failed/skipped status and reason.")
def get_repo_issue_backfill(owner: str, repo: str,
                            provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                            batch_id: str = Query("", description="批次 ID；空=最近一条"),
                            user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import issue_backfill_get_batch, issue_backfill_list_items
    repo_key = _resolve_backfill_repo_key(owner, repo, provider)
    _require_repo_admin(user, repo_key, "查看历史 Issue 回填结果")
    batch = issue_backfill_get_batch(repo_key, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "BACKFILL_BATCH_NOT_FOUND",
            "message": "未找到该仓库的历史 Issue 回填批次"})
    return {"batch": batch, "items": issue_backfill_list_items(repo_key, batch["batch_id"])}


# 兼容入口：测试与既有调用方仍按原私有名访问（#6277 刷新链已拆出）。
_managed_meta_refreshed_at = _managed_meta_refresh_mod.refreshed_at


def _wait_managed_meta_refresh(timeout: float = 0) -> bool:
    return _managed_meta_refresh_mod.wait(timeout)


def _schedule_managed_repo_metadata_refresh(user: dict, repos: list[dict]) -> None:
    _managed_meta_refresh_mod.schedule(user, repos)


def _derived_agent_identity(repo_key: str, has_bot: bool, hosted: bool,
                            blocked_keys: set) -> str:
    if repo_key in blocked_keys:
        return "blocked"
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.kernel.token_resolver import global_bot_configured
        _prov = parse_repo_key(repo_key or "")[0]
        if has_bot or (_prov and global_bot_configured(_prov)):
            return "bot"
    except Exception:
        if has_bot:
            return "bot"
    return "owner" if hosted else ""


@router.get("/managed", operation_id="repos_managed", summary="List managed repositories", description="Lists repositories hosted by the platform for the current user. Issue #4962: ?q=<substring> filters rows by project name or repo key (name / full_name / <provider>:<owner>/<repo>, case-insensitive, trimmed), every row carries is_favorite/favorite_at, and favorited rows always sort first (most recently favorited first).")
def list_managed_repos(user: dict = Depends(require_org_member), q: str = ""):
    org_id = user.get("org_id", "")
    
    
    _personal_org = False
    if org_id:
        try:
            from src.domains.mgmt.user.org_db import is_org_personal_read
            _personal_org = bool(is_org_personal_read(org_id))
        except Exception:
            _personal_org = False
    repos = user_db.get_managed_repos(user["id"], org_id=org_id, personal_org=_personal_org,
                                      include_secrets=False)
    
    
    from src.domains.mgmt.repo_visibility import org_managed_repos

    _seen_keys = {r["repo_key"] for r in repos}
    for _row in org_managed_repos(user["id"], "" if _personal_org else org_id):
        if _row["repo_key"] in _seen_keys:
            continue
        _seen_keys.add(_row["repo_key"])
        repos.append({**_row, "is_org_repo": bool(_row.get("is_org_repo")),
                      "vcs_status": "", "vcs_missing": False})
    
    
    _schedule_managed_repo_metadata_refresh(user, repos)
    
    
    _wh_authority = user_db.get_webhook_url()
    _wh_states = {
        r["repo_key"]: user_db.webhook_state_for_row(
            r.get("webhook_id") or 0, r.get("webhook_url") or "", _wh_authority,
            provider=user_db.webhook_authority_provider(r.get("repo_key") or ""))
        for r in repos
    }
    _favorites = user_db.get_user_repo_favorites(user["id"])
    
    try:
        _cred_states = user_db.managed_repo_credential_states([r["repo_key"] for r in repos])
    except Exception as _cse:  
        log.warning(f"list_managed_repos credential state failed: {_cse}")
        _cred_states = {}
    
    try:
        from src.domains.mgmt.user.credential_health import push_credential_health_bulk
        _health_states = push_credential_health_bulk([r["repo_key"] for r in repos])
    except Exception as _hse:  
        log.warning(f"list_managed_repos credential health failed: {_hse}")
        _health_states = {}
    
    _my_orgs = _member_org_ids(user["id"])
    
    
    _cred_flags = {}
    _repo_keys = [r["repo_key"] for r in repos]
    _bot_cred_map = {}
    try:
        _bot_cred_map = user_db.repo_has_bot_credential_bulk(_repo_keys)
    except Exception as _bce:  
        log.warning(f"list_managed_repos bot credential bulk failed: {_bce}")
    try:
        _blocked_identity = {
            b["repo_key"] for b in user_db.get_path_b_blocked_repos(
                user_id=str(user.get("id") or ""), org_id=org_id,
                personal_org=_personal_org)
        }
    except Exception as _bid:
        log.warning(f"list_managed_repos blocked identity lookup failed: {_bid}")
        _blocked_identity = set()
    for r in repos:
        _st = _cred_states.get(r["repo_key"])
        if _st is not None:
            
            _flags = user_db.credential_state_fields(_st)
            _flags["host_status"] = _compose_host_status(
                _flags["credential_complete"], r.get("host_status", ""))
            _cred_flags[r["repo_key"]] = _flags
        else:
            
            _cred_flags[r["repo_key"]] = {
                "is_hosted": bool(r.get("webhook_id")),
                "credential_complete": None,
                "missing": [],
                "credential_missing": False,
                "credential_missing_fields": [],
                "host_status": r.get("host_status", "") or "",
            }
    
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
        
        return "personal" if bool(r.get("is_admin")) else "external"

    _rows = [{
        "repo_key": r["repo_key"],
        "full_name": r["full_name"],
        "web_url": _repo_web_url(r["repo_key"]),
        
        "name": r.get("repo_name", "") or r["full_name"].rpartition("/")[2],
        "role": "Admin" if r["is_admin"] else "Member",
        
        
        
        
        "is_hosted": _cred_flags[r["repo_key"]]["is_hosted"],
        
        "in_managed": True,
        "credential_complete": _cred_flags[r["repo_key"]].get("credential_complete"),
        "missing": list(_cred_flags[r["repo_key"]].get("missing") or []),
        "credential_missing": _cred_flags[r["repo_key"]]["credential_missing"],
        "credential_missing_fields": _cred_flags[r["repo_key"]]["credential_missing_fields"],
        
        
        "webhook_ok": _wh_states[r["repo_key"]] in ("ok", "unknown"),
        "webhook_stale": _wh_states[r["repo_key"]] == "stale",
        "webhook_state": _wh_states[r["repo_key"]],
        "branch": "main",
        "status": "Active" if r["is_admin"] else "Joined",
        
        
        "has_bot_token": bool(_bot_cred_map.get(r["repo_key"], False)),
        "host_status": _cred_flags[r["repo_key"]]["host_status"],
        "agent_identity": _derived_agent_identity(
            r["repo_key"], bool(_bot_cred_map.get(r["repo_key"], False)),
            bool(r.get("host_user_id")), _blocked_identity),
        "push_credential_health": _cred_flags[r["repo_key"]].get("push_credential_health", ""),
        "expires_at": _cred_flags[r["repo_key"]].get("expires_at", ""),
        "checked_at": _cred_flags[r["repo_key"]].get("checked_at", ""),
        
        
        "org_id": (r.get("org_id", "") or "") if str(r.get("org_id", "") or "") in _my_orgs else "",
        "org_name": (r.get("org_name", "") or "") if str(r.get("org_id", "") or "") in _my_orgs else "",
        
        "is_org_repo": bool(r.get("is_org_repo")) and str(r.get("org_id", "") or "") in _my_orgs,
        "repo_scope": _repo_scope(r),
        
        
        "vcs_status": r.get("vcs_status", "") or "",
        "vcs_missing": bool(r.get("vcs_missing")),
        "vcs_missing_since": r.get("vcs_missing_since", "") or "",
        "vcs_last_error_code": r.get("vcs_last_error_code", "") or "",
        "vcs_next_probe_at": r.get("vcs_next_probe_at", "") or "",
        
        "is_favorite": r["repo_key"] in _favorites,
        "favorite_at": _favorites.get(r["repo_key"], ""),
    } for r in repos]
    
    
    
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
    
    try:
        log_audit("repos_favorite_add", user_id=user["id"], operator_id=user["id"],
                  detail=(f"repo={rk} before_is_favorite={str(rk in before).lower()} "
                          f"after_is_favorite=true after_favorite_at={result.get('favorite_at') or '-'}"))
    except Exception as exc:  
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
    except Exception as exc:  
        log.warning(f"repos favorite remove: audit write failed ({rk}): {exc}")
    return result


@router.post("/{owner}/{repo}/vcs-health/reset", operation_id="repos_vcs_health_reset",
             summary="Reset repo VCS breaker", description="Issue #3759: clears the repo-level VCS missing breaker (`vcs_status`/`vcs_fail_count`/probe ledger). Use after rebinding the provider or confirming the upstream repository exists again; the next issue read re-probes upstream. Idempotent.")
@audited
def reset_repo_vcs_health(owner: str, repo: str,
                          pr_number: int = Query(0, ge=0, description="Optional PR number; 0 resets all PR read ledger rows for the repo"),
                          user: dict = Depends(require_no_session_token)):
    from src.api.deps import check_repo_write_access
    from src.domains.mgmt.public import get_repo_vcs_health, set_repo_vcs_health
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    from src.kernel.repo_key import to_repo_key

    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    check_repo_write_access(user, repo_key, "repo.settings.write")
    
    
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
    except Exception as exc:  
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
    
    
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repos_vcs_health_reset", user_id=user["id"], operator_id=user["id"],
                  detail=(f"repo={repo_key} before_status={before.get('vcs_status') or '-'} "
                          f"before_fail={int(before.get('vcs_fail_count') or 0)} "
                          f"after_status={after.get('vcs_status') or '-'} "
                          f"after_fail={int(after.get('vcs_fail_count') or 0)}"))
    except Exception as exc:  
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
    token: str = ""
    login: str = ""


class BotTokenBody(BaseModel):
    full_name: str
    
    
    
    bot_token: "str | None" = None
    
    
    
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


def _require_repo_admin(user: dict, repo_key: str, action: str) -> None:
    """仓库级管理动作鉴权：check_repo_access 之后，仅平台管理员/Worker 或该仓托管人放行。

    非管理员且非本仓托管人时 403（``NOT_REPO_OWNER``），文案点名托管人并给出
    ``host-request`` 申请入口；无托管人时仅平台管理员/Worker 可操作，不放行普通成员。
    """
    from src.api.deps import check_repo_access, check_repo_write_access
    from src.domains.mgmt.user.db import get_host_user_id, get_host_vcs_username
    check_repo_write_access(user, repo_key, "repo.settings.write")
    
    
    
    
    _is_admin = (str(user.get("role") or "") == "admin"
                 or bool(user.get("is_platform_admin")))
    if not _is_admin:
        
        _host_uid = str(get_host_user_id(repo_key) or "")
        if _host_uid not in ("", "0") and _host_uid != str(user.get("id") or "") \
                and not _repo_takeover_override(user, repo_key,
                                                allow_vcs_tier=False):
            try:
                _host_login = get_host_vcs_username(repo_key) or ""
            except Exception:  
                _host_login = ""
            _who = _host_login or "另一账号"
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "NOT_REPO_OWNER",
                "message": f"本仓托管人为 {_who}，需其本人或平台管理员处理（{action} Bot Token）",
                "host_user_id": _host_uid,
                "host_user_login": _host_login,
                "host_request": ("POST /repos/{owner}/{repo}/host-request"
                                 " 可通知托管人处理"),
            })
        
        
        
        if _host_uid in ("", "0") and not _claim_allowed(user, repo_key):
            _raise_claim_forbidden(user, repo_key)


def _require_repo_bot_token_owner(user: dict, repo_key: str, verb: str = "配置") -> None:
    """Issue #3427：仓库级 bot token 写接口的统一鉴权口径（防水平越权）。

    与存量 set_repo_bot_token / 新 PUT /{owner}/{repo}/bot-token 共用：
    1. check_repo_access（托管人/成员权限）；
    2. 非 admin 只能是该仓库 host_user 本人（路径 B 防越权）。

    Issue #7037 D3：403 文案分层——有托管人时点名「本仓托管人为 X，需 X 本人或平台
    管理员处理」并回 ``host_user_login``；无托管人时说明「尚未指定托管人」。``error_code``
    保持 ``NOT_REPO_OWNER``（下游依赖），只补面向结果的话术与申请入口 ``host-request``。
    """
    _require_repo_admin(user, repo_key, f"{verb} Bot Token")


@router.put("/bot-token", operation_id="repos_bot_token_set", summary="Set repository bot token", description="Sets the repository DevOps bot token and automatically adds the repo bot as a maintainer.")
@audited
def set_repo_bot_token(body: BotTokenBody, user: dict = Depends(require_no_session_token)):
    from src.kernel.repo_key import to_repo_key, parse_repo_key, split_owner_repo
    from src.kernel.session_manager import db, db_lock

    parts = body.full_name.split("/", 1)
    if len(parts) != 2:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_KEY_INVALID",
            "message": "无效的仓库标识"})
    owner, repo_name = parts
    owner = _strip_provider_prefix(owner)
    
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(owner, repo_name)
    
    _require_repo_bot_token_owner(user, repo_key, "配置")

    
    _provider_str, _, _ = parse_repo_key(repo_key)
    from src.domains.runtime.public import get_platform_card as _get_pc
    _pc = _get_pc(_provider_str)
    _bot_col = getattr(_pc, "token_storage_field", "") if _pc is not None else ""
    _bot_col = _bot_col or f"bot_{_provider_str}_token"
    if not __import__("re").match(r"^[A-Za-z0-9_]+$", _bot_col):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "bot token 列名非法（平台卡配置）"})

    
    
    _wf_req = getattr(body, "requires_workflow_write", None)
    _wf_req_ok = None
    if _wf_req is not None:
        try:
            from src.domains.mgmt.user.repo_manager import (
                set_repo_requires_workflow_write as _set_wf_req,
            )
            _wf_req_ok = _set_wf_req(repo_key, bool(_wf_req))
            if _wf_req_ok:
                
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

    
    
    if _wf_req is not None and not _wf_req_ok:
        raise HTTPException(status_code=500, detail={
            "code": 500,
            "error_code": "WORKFLOW_REQUIREMENT_PERSIST_FAILED",
            "message": "workflow 需求开关写入失败；仓库 Bot Token 未被改动，请重试",
        })

    
    
    
    if _wf_req is not None and body.bot_token is None:
        return {
            "message": "workflow 需求开关已更新，仓库 Bot Token 未改动",
            "repo_key": repo_key,
            "requires_workflow_write": bool(_wf_req),
        }

    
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
        
        _remove_old_bot_collaborator(repo_key, owner, repo_name, _provider_str, user)
        
        
        try:
            from src.domains.insight.public import delete_repo_credential_value as _rc_del
            _rc_del(repo_key, "workflows_write")
        except Exception as _cfe:
            log.warning(f"set_repo_bot_token: clear workflows_write failed: {_cfe}")
        return {"message": "Bot Token 已清除", "bot_username": ""}

    

    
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

    
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    _vcs_provider = create_provider_from_repo_key(repo_key)
    _bot_headers: dict = {}
    try:
        
        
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

    
    repo_bot_username = (user_data.get("login") or "") if isinstance(user_data, dict) else ""
    if not repo_bot_username:
        
        
        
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

    
    _need_invite = (repo_bot_username != _old_bot_username)
    if _need_invite:
        
        _invite_token = ""
        from src.domains.mgmt.user.db import get_host_user_id
        _host_uid = get_host_user_id(repo_key)
        
        
        if str(_host_uid or "") not in ("", "0"):
            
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
            
            _invite_token = get_user_token_for(
                user["username"], user_id=str(user.get("id") or ""), provider=_provider_str) or ""

        if _invite_token:
            try:
                from src.domains.mgmt.user.repo_manager import invite_permission_for as _inv_perm_for
                _invite_owner_type = _repo_owner_type_for_invite(
                    _provider_str, _invite_token, owner, repo_name)
                _permission = _inv_perm_for(_provider_str, _invite_owner_type)
                _vcs_provider.add_collaborator(_invite_token, owner, repo_name, repo_bot_username, _permission)
            except Exception as _ae:
                
                log.warning(f"set_repo_bot_token: add_collaborator failed (continuing): {_ae}")

    
    if _old_bot_username and _old_bot_username != repo_bot_username:
        _remove_old_bot_collaborator(repo_key, owner, repo_name, _provider_str, user, _old_bot_username)

    
    _token_result = update_managed_repo_bot_token(repo_key, body.bot_token)
    if not _token_result.get("ok"):
        raise HTTPException(status_code=500, detail={
            "code": 500, "error_code": "WEBHOOK_REBUILD_FAILED",
            "message": "Webhook 重建失败，请检查 Bot Token 权限后重试，或使用 repair_host 恢复"
        })

    
    if repo_bot_username:
        update_managed_repo_bot_username(repo_key, repo_bot_username)

    
    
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
                               "capability": bool(_wf_cap), "source": "repos_bot_token"})
        except Exception as _wfe:
            log.warning(f"set_repo_bot_token: persist workflows_write failed: {_wfe}")

    
    _resp = {
        "message": "Bot Token 已更新",
        "bot_username": repo_bot_username,
        "scope_warnings": _wf_warnings,
        "pat_no_refresh_hint": "此 Token 为 PAT 类型，不会自动续期，过期后需手动重新配置",
    }
    
    
    if _wf_req is not None:
        _resp["requires_workflow_write"] = bool(_wf_req)
    return _resp


class BotTokenBindBody(BaseModel):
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

    
    from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
    try:
        from src.kernel.token_resolver import create_provider_from_repo_key
        _vcs_provider = create_provider_from_repo_key(repo_key)
        user_data = _vcs_provider.verify_token(_token)
    except Exception as e:
        _http_code = extract_http_status_from_exc(e)
        if _http_code == 401:
            
            _detail = credential_error_detail("TOKEN_REJECTED_UPSTREAM", _provider_str)
            raise HTTPException(status_code=_detail["code"], detail=_detail)
        if not _http_code:
            
            log.warning(f"bind_repo_bot_token: provider/verify failed: {type(e).__name__}")
            raise HTTPException(status_code=502, detail=credential_error_detail(
                "TOKEN_VERIFY_UNAVAILABLE", _provider_str))
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_INVALID",
            "message": "Bot Token 校验失败（无法通过上游验证），请检查 Token 有效性与网络后重试"
        })

    repo_bot_username = (user_data.get("login") or "") if isinstance(user_data, dict) else ""
    if not repo_bot_username:
        
        from src.domains.mgmt.user.repo_manager import (
            credential_username_mismatch_detail as _cu_mismatch,
            repo_bot_clone_username_required as _cu_required,
        )
        if _cu_required(repo_key, _provider_str, repo_bot_username):
            _detail = _cu_mismatch(
                repo_key, _provider_str,
                "令牌验证成功但无法解析所属账号 login，克隆用户名无法派生")
            raise HTTPException(status_code=_detail["code"], detail=_detail)

    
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
    
    log_audit("repos_bot_token_bind", user_id=user["id"], operator_id=user["id"],
              detail={"repo_key": repo_key, "bot_username": repo_bot_username,
                      "source": "explicit_bind", "verified": True})
    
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
    return _bind_repo_host_user_flow(owner, repo_name, body, provider, repo_key, user)


def _bind_repo_host_user_flow(owner: str, repo_name: str,
                              body: HostUserBindBody | None = None,
                              provider: str = "", repo_key: str = "",
                              user: dict | None = None, *,
                              authorization: dict | None = None):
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
    if authorization is None:
        _require_repo_bot_token_owner(user, repo_key, "补绑")
    _provider, _, _ = parse_repo_key(repo_key)
    _me = str(user.get("id") or "")
    _target = (body.host_user_id.strip() if body and body.host_user_id else _me) or _me
    if authorization is not None:
        _target = _me
    if _target != _me and str(user.get("role") or "") != "admin":
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "只有管理员可指定他人为托管人；普通成员只能把当前账号设为托管人"})
    if _target == _me:
        _target_username = str(user.get("username") or "")
    else:
        
        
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
            except Exception as _he:  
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
    if authorization is not None:
        from src.domains.mgmt.user.db import update_managed_repo_host_user_cas
        _host_res = update_managed_repo_host_user_cas(
            repo_key, _target, authorization.get("old_host_user_id", ""))
        if _host_res == "not_found":
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "REPO_NOT_FOUND", "message": "仓库未找到"})
        if _host_res == "conflict":
            raise HTTPException(status_code=409, detail={
                "code": 409, "error_code": "REPO_HOST_CONFLICT",
                "message": "托管归属已发生变化，请重新确认权限后再托管"})
        if _host_res == "error":
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "REPO_HOST_CLAIM_FAILED",
                "message": "托管人写入失败，请稍后重试", "retryable": True})
    elif not set_managed_repo_host_user(repo_key, _target):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND", "message": "仓库未找到"})
    
    
    
    
    try:
        from src.domains.mgmt.public import set_credential_health_any
        set_credential_health_any(
            _target, _provider, "pat", "valid", "",
            time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
        from src.domains.mgmt.user.db import set_host_status_for_host_credential
        set_host_status_for_host_credential(
            _target, _provider, "",
            only_from=("credential_expired", "credential_denied"))
    except Exception as _che:  
        log.warning(f"bind_repo_host_user: clear credential health failed: {_che}")
    state = reconcile_credential_host_status(repo_key) or {}
    _bind_detail = {"repo_key": repo_key, "host_user_id": _target,
                    "verified_credential": True}
    if authorization is not None:
        _bind_detail["authorization"] = str(authorization.get("reason_code") or "")
    log_audit("repos_host_user_bind", user_id=user["id"], operator_id=user["id"],
              detail=_bind_detail)
    return {
        "message": "托管人已补绑",
        "repo_key": repo_key,
        "host_user_id": _target,
        "is_hosted": bool(state.get("complete")),
        "credential_complete": bool(state.get("complete")),
        "missing": state.get("missing", []),
        
        
        
        "host_status": _compose_host_status(state.get("complete"),
                                            get_host_status(repo_key) or ""),
    }


class HostRequestBody(BaseModel):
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
    except Exception:  
        _host_login = ""
    _note = (body.message if body else "") or "有成员请求补齐该仓库的托管凭据"
    try:
        from src.domains.runtime.public import notify_repo_group
        notify_repo_group(_rk, "repo_host_request",
                          f"{_note}\n仓库：{_rk}\n托管人：{_host_login or _host_uid}\n"
                          f"申请人：{user.get('username') or user.get('id') or ''}")
    except Exception as _ne:  
        log.warning(f"request_repo_host: notify failed {_rk}: {_ne}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repo_host_requested", user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  detail={"repo_key": _rk, "host_user_id": _host_uid,
                          "host_user_login": _host_login})
    except Exception as _ae:  
        log.warning(f"request_repo_host: audit failed {_rk}: {_ae}")
    return {"status": "ok", "repo_key": _rk, "host_user_id": _host_uid,
            "host_user_login": _host_login,
            "message": f"已通知本仓托管人 {_host_login or _host_uid} 处理"}


def _resolve_repo_action_key(owner: str, repo_name: str, provider: str,
                             repo_key: str) -> str:
    from src.domains.mgmt.user.db import resolve_managed_repo_key, managed_repo_exists

    _owner = _strip_provider_prefix(owner or "")
    if not _owner or not repo_name:
        
        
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
        
        return HTTPException(status_code=409, detail={
            "code": 409, "error_code": _result.upper(),
            "result": _result, "message": _classified["message"]})
    return HTTPException(status_code=502, detail={
        "code": 502, "error_code": "WEBHOOK_ACTION_FAILED",
        "message": "本次操作未完成，请稍后重试；如仍失败请用仓库管理员账号重新托管"})


def _run_webhook_action(repo_key: str, action: str, user: dict) -> dict:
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
    except Exception as _te:  
        log.warning(f"repos webhook {action}: caller token lookup failed "
                    f"repo={repo_key}: {_te}")
    
    
    _resolver = ((lambda _rk, _t=_caller_token: candidates_with_caller_token(_rk, _t))
                 if _caller_token else None)
    try:
        built = rebuild_managed_webhook(
            repo_key, token_resolver=_resolver,
            operator=str(user.get("id") or "") or str(user.get("username") or ""))
    except Exception as e:  
        if str(get_host_status(repo_key) or "") == ADMIN_REQUIRED_STATUS:
            from src.domains.mgmt.user.webhook_alignment import (
                WEBHOOK_ADMIN_REQUIRED, WebhookAlignError,
            )
            raise _webhook_action_error(
                WebhookAlignError(WEBHOOK_ADMIN_REQUIRED,
                                  "repository admin authorization required"))
        _err = _webhook_action_error(e)
        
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
    _require_repair_hosting(user, _rk, "重建 webhook")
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
    _rk0 = _resolve_repo_action_key(owner, repo_name, provider, repo_key)
    _rehost_decision = _require_repair_hosting(user, _rk0, "重新托管", allow_claim=True)
    if _rehost_decision.get("allowed") and not any(
            a in ("rehost", "claim") for a in (_rehost_decision.get("allowed_actions") or [])):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "REHOST_FORBIDDEN",
            "message": "当前身份仅可修复托管，不能更换托管人",
            "required_action": "grant_repo_admin"})
    _old_host_user_id = str((_rehost_decision or {}).get("host_user_id") or "")
    _bound = _bind_repo_host_user_flow(
        owner, repo_name, None, provider, repo_key, user,
        authorization={"old_host_user_id": _old_host_user_id,
                       "reason_code": str(_rehost_decision.get("reason_code") or "")})
    _rk = str((_bound or {}).get("repo_key") or "")
    try:
        log_audit("repos_rehost_self", user_id=str(user.get("id") or ""),
                  operator_id=str(user.get("id") or ""),
                  detail={"repo_key": _rk,
                          "old_host_user_id": _old_host_user_id,
                          "new_host_user_id": str((_bound or {}).get("host_user_id") or ""),
                          "authorization": str((_rehost_decision or {}).get("reason_code") or "")})
    except Exception as _ra:
        log.warning(f"repos rehost audit failed repo={_rk}: {_ra}")
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(_rk)
    from src.domains.mgmt.user.webhook_alignment import rebuild_managed_webhook
    try:
        
        rebuild_managed_webhook(
            _rk, operator=str(user.get("id") or "") or str(user.get("username") or ""))
    except Exception as e:  
        
        if getattr(e, "error_code", "") == "WEBHOOK_SECRET_NOT_APPLICABLE":
            try:
                repair_host(_owner, _name, provider=_provider, user=user)
            except HTTPException:
                raise
            except Exception as _re:  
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
    
    
    _composed = _compose_host_status(state.get("complete"), str(get_host_status(_rk) or ""))
    return {
        "message": "已用当前账号重新托管",
        "repo_key": _rk,
        "host_user_id": str((_bound or {}).get("host_user_id") or ""),
        "is_hosted": bool(state.get("complete")),
        "credential_complete": bool(state.get("complete")),
        "missing": state.get("missing", []),
        
        "host_status": _composed,
        "admin_required": _composed == ADMIN_REQUIRED_STATUS,
    }


def _remove_old_bot_collaborator(repo_key: str, owner: str, repo_name: str,
                                  provider: str, user: dict, old_bot_username: str = ""):
    if not old_bot_username:
        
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
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    deploy_url = _validate_deploy_url(body.deploy_url)
    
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
    from src.kernel.session_manager import db, db_lock
    
    
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    from src.api.deps import check_repo_access
    repo_key = resolve_managed_repo_key(_strip_provider_prefix(owner), repo_name)
    with db_lock:
        c = db.cursor()
        c.execute("SELECT deploy_url FROM managed_repos WHERE repo_key=?", (repo_key,))
        row = c.fetchone()
    if row:
        check_repo_access(user, repo_key)
    return {"deploy_url": (row[0] if row else "") or ""}


def _ensure_vcs_maintainer(user: dict, provider: str, owner: str, repo_name: str,
                           scope: str, rate_msg: str) -> None:
    _probe = _probe_vcs_maintainer(user, provider, owner, repo_name)
    if _probe["state"] == _VCS_PASS:
        return
    _pname = _probe["provider_name"] or provider or ""
    if _probe.get("exc") is not None:
        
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
    _ensure_vcs_maintainer(user, repo_provider, owner, repo_name,
                           scope="解除托管",
                           rate_msg="权限校验被限流，请稍后重试（未解除任何托管）")


def _cleanup_repo_data(repo_key: str, owner: str, repo: str) -> dict:
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data, RepoCleanupError
    try:
        return cascade_cleanup_repo_data(repo_key, owner, repo, trigger="legacy")
    except RepoCleanupError:
        
        return {"tables": 0, "skill_dirs": 0, "workspace_dirs": 0,
                "dry_run": False, "trigger": "legacy"}


@router.get("/migrate-orgs", operation_id="repos_migrate_orgs",
            summary="List current user's Grape orgs for repo migration",
            description="Returns the Grape organizations the current user belongs to, used to populate the target-org dropdown on the migrate dialog (Issue #543).")
def list_migrate_orgs(user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock

    orgs = []
    personal_login = user.get("username") or ""

    try:
        with db_lock:
            c = db.cursor()
            
            c.execute(
                "SELECT o.id, o.name, o.slug, o.is_personal, o.owner_id, m.role "
                "FROM organization o "
                "JOIN org_member m ON m.org_id = o.id "
                "WHERE m.user_id = ? "
                "ORDER BY o.is_personal DESC, o.name ASC",
                (user["id"],))
            rows = c.fetchall()
        for r in rows:
            
            
            if r[3]:  
                continue
            orgs.append({
                "login": r[2] or "",  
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
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    from src.api.deps import check_repo_write_access

    repo_key = to_repo_key(body.repo_key)
    target_owner = (body.target_owner or "").strip()
    target_repo = (body.target_repo or "").strip()
    if not target_owner:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "目标组织不能为空"})

    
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

    
    check_repo_write_access(user, repo_key, "repo.settings.write")
    if int(row[1] or 0):
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "ORG_REPO_PROTECTED",
            "message": "组织自动仓库禁止迁移",
        })

    
    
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
    
    
    owner = _strip_provider_prefix(owner)

    
    
    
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
        
        _raise_unbind_precheck_failed(user, repo_key, _pk_err)

    
    if not _repo_exists:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未找到"})

    repo_provider, _pk_owner, _pk_repo = parse_repo_key(repo_key)
    if _pk_owner:
        owner = _pk_owner
    if _pk_repo:
        repo_name = _pk_repo

    
    
    
    _check_unmanage_vcs_permission(user, owner, repo_name, repo_provider)

    
    from src.domains.mgmt.user.db import get_global_bot_token_for, get_host_user_id
    owner_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=repo_provider)
    api_token = owner_token
    if not api_token:
        api_token = get_bot_token(repo_owner=owner, repo_name=repo_name)
    global_bot_token = get_global_bot_token_for(repo_provider)
    if not api_token:
        api_token = global_bot_token

    
    repo_bot_token = ""
    repo_bot_username = ""
    for _r in user_db.get_managed_repos(user["id"]):
        if _r["repo_key"] == repo_key:
            repo_bot_token = _r.get("bot_gitcode_token", "") or _r.get("bot_github_token", "") or ""
            repo_bot_username = _r.get("bot_username", "") or ""
            break
    try:
        
        repo_bot_token = user_db.get_repo_credential_value(repo_key, "bot") or repo_bot_token
    except Exception as _rc_e:
        log.warning(f"remove_managed_repo: read repo bot credential failed: {_rc_e}")

    
    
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

    
    
    try:
        
        from src.domains.mgmt.user.repo_manager import resolve_bot_username as _resolve_bot
        try:
            global_bot_username = _resolve_bot(repo_provider) or ""
        except Exception as _rb_e:
            log.warning(f"remove_managed_repo: resolve_bot_username({repo_provider}) failed: {_rb_e}")
            global_bot_username = ""
        
        _is_path_b = (not repo_bot_token and not global_bot_username and get_host_user_id(repo_key) > 0)
        
        _remove_f = None
        try:
            from src.domains.mgmt.user.repo_manager import get_collaborator_funcs
            _, _remove_f = get_collaborator_funcs(repo_provider)
        except Exception as _cf_e:
            log.warning(f"remove_managed_repo: collaborator funcs unavailable ({repo_provider}): {_cf_e}")
        if not _is_path_b:
            if owner_token and global_bot_username and _remove_f:
                try:
                    
                    _rm_ok = _remove_f(owner_token, owner, repo_name, global_bot_username)
                    if not _rm_ok:
                        log.warning(f"Remove global bot collaborator failed (perm?): {global_bot_username} @ {owner}/{repo_name}")
                except Exception as e:
                    log.warning(f"Remove global bot collaborator error: {e}")
            
            if owner_token and repo_bot_username and repo_bot_username != global_bot_username and _remove_f:
                try:
                    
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
    
    user_db.invalidate_user_repos(user["id"])
    
    
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data, RepoCleanupError
    try:
        _stats = cascade_cleanup_repo_data(repo_key, owner, repo_name,
                                           trigger="platform",
                                           operator_id=user.get("id", 0) or 0)
        log.info(f"repos/remove: cascade cleanup {repo_key} done: {_stats}")
    except RepoCleanupError as e:
        
        
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": f"关联数据清理失败（已回滚，无半清理），请重试: {e}"})
    log_audit("repos_unmanage", user_id=user["id"], operator_id=user["id"],
              detail={"repo_key": repo_key, "webhook_id": wh_id,
                      "credentials": ["bot", "webhook"], "result": "ok"})
    return {"message": "已移除仓库，并已清空全部相关数据"}


def _split_md_sections(text: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    cur_title = ""
    cur_lines: list[str] = []
    for line in (text or "").splitlines():
        if line.startswith("## "):
            if cur_title:
                sections.append((cur_title, "\n".join(cur_lines)))
            cur_title = line[3:].strip()
            cur_lines = [line]
        elif cur_title:
            cur_lines.append(line)
    if cur_title:
        sections.append((cur_title, "\n".join(cur_lines)))
    return sections


_SECTION_QUERY_CAP_DEFAULT = 8000
_SECTION_TRUNC_MARKER = "\n...(已截断，完整内容用不带 section 参数的全量读取获取)"


def _section_query_cap() -> int:
    """project-info section 查询截断上限（默认 8000 字符）。

    来源=五源登记：<undecided: 缺 project-info 响应体大小与 section 截断需求测量>；待决策占位，非最终策略值，env PROJECT_INFO_SECTION_QUERY_CAP 可覆盖。
    """
    try:
        return int(os.environ.get("PROJECT_INFO_SECTION_QUERY_CAP", str(_SECTION_QUERY_CAP_DEFAULT)))
    except (TypeError, ValueError):
        log.warning(
            f"repos: invalid PROJECT_INFO_SECTION_QUERY_CAP "
            f"{os.environ.get('PROJECT_INFO_SECTION_QUERY_CAP')!r}, "
            f"falling back to default {_SECTION_QUERY_CAP_DEFAULT}")
        return _SECTION_QUERY_CAP_DEFAULT


def _filter_project_info_section(files: dict, section: str) -> dict:
    key = (section or "").strip().lower()
    if not key:
        return dict(files or {})
    remaining = max(0, _section_query_cap())
    out: dict = {}
    for name, content in (files or {}).items():
        if not name.endswith(".md") or not isinstance(content, str):
            continue
        matched = [body for title, body in _split_md_sections(content)
                   if title.strip().lower() == key or key in title.strip().lower()]
        if not matched:
            continue
        joined = "\n\n".join(matched)
        if remaining <= 0:
            break
        if len(joined) > remaining:
            if remaining >= len(_SECTION_TRUNC_MARKER):
                out[name] = joined[:remaining - len(_SECTION_TRUNC_MARKER)] + _SECTION_TRUNC_MARKER
            else:
                out[name] = joined[:remaining]
            remaining = 0
            break
        out[name] = joined
        remaining -= len(joined)
    return out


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
    full: bool = True
    summary: bool = False
    truncated: bool = False
    summary_chars: int | None = None


@router.get("/{owner}/{repo}/project-info", operation_id="repos_project_info", summary="Get project knowledge", response_model=ProjectInfoResponse, response_model_exclude_none=True, description="Reads the authoritative project-knowledge baseline for a repository. `files` is a path->content dictionary (map<string,string>, authoritative); `files_index` is the ordered list projection of the same data (path/bytes/available/reason_code) for list-style consumers. Optional `section` query param returns only matching `## ` sections of markdown baseline files (case-insensitive exact-or-substring title match, concatenated across matches, total section content capped by PROJECT_INFO_SECTION_QUERY_CAP with truncation marker counted in the cap; default returns everything for backward compatibility). `meta` carries commit/branches/updated/degraded; when degraded=true it also carries `degraded_reason` (code/detail/stage) and `fallback` (source + executable command with `<owner>/<repo>/<branch>` placeholders, e.g. `grape git-repo tree --owner <owner> --repo <repo> --ref <branch> --depth single`) so callers get a machine-readable reason and a fallback way to fetch data. `meta.sections_available` flags section content availability (do not string-match the literal N/A). Dual: user (JWT/API key) and session token (tk_, repo scope must match).")
def get_repo_project_info(owner: str, repo: str,
                          section: str = Query("", description="可选章节名，仅返回匹配的 `## ` 章节；缺省返回全量（向后兼容）"),
                          full: bool = Query(True, description="缺省返回全文（向后兼容）；false 返回结构边界截断摘要"),
                          summary_chars: int = Query(DEFAULT_SUMMARY_CHARS, description="摘要路径字符上限（默认 8000，<=0 不截断）"),
                          user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.repo_key import split_owner_repo, to_repo_key
    from src.domains.runtime.public import (
        build_project_info_files_index,
        load_project_info,
        normalize_project_info_response,
    )
    
    
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    from src.api.deps import check_repo_access as _check_repo_read
    _check_repo_read(user, repo_key)
    if is_worker_session(user):
        
        from src.kernel.scene_policy import Scene as _Scene, decide as _decide_scene

        _d = _decide_scene(_Scene.PROJECT_INFO, user.get("repo_key") or "", repo_key)
        if not _d.ok:
            
            raise HTTPException(status_code=403, detail={
                "code": "scope_mismatch", "error_code": _d.code,
                "message": f"无权读取该项目知识（{_d.message}）"})
    
    from src.domains.mgmt.repo_hosting import ensure_repo_hosted
    ensure_repo_hosted(owner, repo)
    files, meta = load_project_info(repo_key)
    files, meta = normalize_project_info_response(files, meta)
    if (section or "").strip():
        files = _filter_project_info_section(files, section)
    truncated = False
    if not full:
        summary_files = {}
        for name, content in files.items():
            if name.endswith(".md") and isinstance(content, str):
                summarized = truncate_markdown(
                    content, summary_chars,
                    "\n...(已截断，完整内容用 full=true 获取)")
                if summarized != content:
                    truncated = True
                summary_files[name] = summarized
            else:
                summary_files[name] = content
        files = summary_files
    files_index = build_project_info_files_index(files, meta)
    return {"repo_key": repo_key, "files": files, "files_index": files_index, "meta": meta,
            "full": bool(full), "summary": not full, "truncated": truncated,
            "summary_chars": None if full else summary_chars}


class SceneRecommendConfigBody(BaseModel):
    fallback_scene: str = ""
    rules: list = []  
    
    use_fallback_as_default: bool = False


def _resolve_scene_recommend_repo_key(owner: str, repo: str, provider: str = "") -> str:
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
    from src.domains.mgmt.user.db import get_scene_recommend_config
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)
    _require_repo_access(user, repo_key)
    return get_scene_recommend_config(repo_key)


@router.put("/{owner}/{repo}/scene-recommend-config", operation_id="repos_scene_recommend_config_set", summary="Save scene recommend config", description="Saves the repository scene-recommend config. Self-checks on write: filters out rules whose scene_id is not in the current scene list; fallback_scene is required.")
@audited
def save_scene_recommend_config(owner: str, repo: str, body: SceneRecommendConfigBody,
                                provider: str = Query("", description="平台（同名仓跨平台隔离用，可空）"),
                                user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import set_scene_recommend_config
    repo_key = _resolve_scene_recommend_repo_key(owner, repo, provider=provider)

    
    if not body.fallback_scene or not body.fallback_scene.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "兜底场景不能为空"})

    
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
    from src.api.deps import check_repo_access, check_repo_write_access
    check_repo_access(user, repo_key)
    if write_capability:
        check_repo_write_access(user, repo_key, write_capability)


class IssueClosedAutocloseBody(BaseModel):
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
    scene_id: str = ""


@router.put("/{owner}/{repo}/default-scene", operation_id="repos_default_scene_set",
            summary="Set repo default scene",
            description=("Binds the repository default pipeline scene (managed_repos.dev_scene): new issues "
                         "without an explicit scene_id use it. scene_id must be a scene under this repo "
                         "(market apply creates one) or '' to clear. Read back after write; returns dev_scene."))
@audited
def set_default_scene(owner: str, repo: str, body: SetDefaultSceneBody,
                      user: dict = Depends(require_no_session_token)):
    """把仓库默认场景（managed_repos.dev_scene）设为指定场景副本。

    语义定死三条：
    1. 只接受本仓库内已存在的场景副本（scene_exists_in_repo），否则 404 并列可用 id；
       空串 = 清空（回落智能推荐），与 set_repo_scene 的幂等语义一致。
    2. 写后回读校验，返回真实 dev_scene（不信接口回执）。
    3. 只影响「新建 issue 的默认场景」，不改已存在 issue 的 scene_id 快照。
    「应用市场场景」（只创建副本）与「scenes/apply」（只写节点技能+引擎绑定）不写
    dev_scene，切换默认场景走本端点。
    """
    from src.domains.mgmt.user.db import set_repo_scene, get_repo_scene
    from src.domains.mgmt.pipeline_config import scene_exists_in_repo, get_scenes
    
    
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








_GITCODE_API_BASE = "https://gitcode.com/api/v5"
_GITHUB_API_BASE = "https://api.github.com"


def _transport_providers() -> frozenset:
    return frozenset(_repo_listable_providers())


def _provider_display(provider: str) -> str:
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(provider)
    return ((card.name if card and card.name else "") or provider or "").strip()


def _provider_from_path(path: str) -> str:
    for seg in str(path or "").split("/"):
        if not seg:
            continue
        low = seg.lower()
        for p in _transport_providers():
            if low.startswith(f"{p}:"):
                return p
    return ""


def _repo_provider(request: Request, user: dict = Depends(get_current_user_or_api_key)) -> str:
    from src.kernel.repo_key import parse_repo_key
    _path_provider = _provider_from_path(request.url.path)
    p = _path_provider \
        or parse_repo_key(user.get("repo_key") or "")[0] or "gitcode"
    if not _path_provider and has_capability(user, CRITERIA_REPO_WRITE):
        
        
        from src.kernel.criteria_repo import providers_for_bare_repo
        _bare = _bare_owner_repo_from_path(request.url.path)
        _cr_p_s = providers_for_bare_repo(_bare)
        if len(_cr_p_s) > 1:
            
            
            
            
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
    s = str(owner or "")
    low = s.lower()
    for p in _transport_providers():
        if low.startswith(f"{p}:"):
            return s[len(p) + 1:]
    return s


def _issue_implementation_repo_key(user: dict) -> str:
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


_GIT_CREDENTIAL_STAGE_BOT = "bot_token_lookup"
_GIT_CREDENTIAL_STAGE_USER = "user_token_lookup"
_GIT_CREDENTIAL_STAGE_UNEXPECTED = "credential_resolve"


def _takeover_session_status(task_id: str) -> str | None:
    from src.domains.runtime import public as _rt_public
    return _rt_public.takeover_session_status_any(task_id)


def _ensure_takeover_repo_scope(user: dict, repo_key: str) -> None:
    from src.kernel.repo_key import to_repo_key
    
    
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
        except Exception as _e:  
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

    
    log.warning("criteria_repo_git_write", extra={
        "event": "criteria_repo_git_write",
        "provider": provider,
        "repo_key": rk,
        "auth_type": user.get("auth_type", ""),
        "user_id": str(uid),
    })
    if with_source:
        
        return token, "criteria_user"
    return token


def _repo_platform_token(owner: str, repo: str, user: dict, provider: str = "gitcode",
                         with_source: bool = False):
    from src.api.auth_caps import REPO_SESSION, has_capability
    from src.kernel.repo_key import to_repo_key

    
    
    rk = to_repo_key(f"{owner}/{repo}", provider=provider)
    if not has_capability(user, REPO_SESSION):
        
        
        return _criteria_repo_platform_token(owner, repo, user, provider, rk, with_source)
    from src.domains.mgmt.user.repo_manager import repo_token_getters
    
    
    
    from src.kernel.user_ids import has_user_id
    
    
    
    _rk_rename_fallback = ""
    try:
        from src.kernel.repo_rename import canonical_repo_key as _canonical_repo_key

        _rk_rename_fallback = _canonical_repo_key(rk)
    except Exception as _cr_err:  
        log.debug(f"git_credential rename fallback skipped: {_cr_err}")
    if is_takeover_session(user):
        
        
        
        
        _ensure_takeover_repo_scope(user, rk)
    
    
    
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
    
    
    
    if _getters:
        
        _rk = (to_repo_key(f"{owner}/{repo}", provider=provider)
               if _getters.get("use_provider_key") else to_repo_key(f"{owner}/{repo}"))

        def _bot():
            try:
                import importlib
                _mod, _fn = _getters["bot"]
                _getter = getattr(importlib.import_module(_mod), _fn)
                _t = _getter(repo_key=_rk) or ""
                if not _t and _rk_rename_fallback:
                    
                    _t = _getter(repo_key=_rk_rename_fallback) or ""
                return _t, "", None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_BOT, e)

        def _user(**_kw):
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
        
        
        
        
        
        
        
        
        
        
        
        def _bot():
            try:
                from src.kernel.token_resolver import TokenResolver
                from src.domains.mgmt.vcs import create_provider
                _sel = TokenResolver(create_provider(provider)).resolve_exec_token(rk)
                if not (_sel.token or "") and _rk_rename_fallback:
                    
                    _sel = TokenResolver(create_provider(provider)).resolve_exec_token(
                        _rk_rename_fallback)
                return _sel.token, (_sel.stage or ""), None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_BOT, e)

        def _owner_user():
            try:
                from src.api.deps import get_user_token_for
                from src.domains.mgmt.user.db import get_host_user_id, get_host_vcs_username
                _huid = str(get_host_user_id(rk) or "").strip()
                if not _huid or _huid in ("0", "None"):
                    return "", "", None
                _huser = get_host_vcs_username(rk) or ""
                if not _huser:
                    
                    
                    from src.kernel.repo_key import parse_repo_key
                    _huser = (parse_repo_key(rk)[1:2] or [""])[0] or ""
                _t = get_user_token_for(_huser, user_id=_huid, provider=provider) or ""
                return _t, ("owner_user" if _t else ""), None
            except Exception as e:
                return _fail(_GIT_CREDENTIAL_STAGE_USER, e)

        def _session_user():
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
            if chat_first:
                return _session_user()
            tok, st, ex = _owner_user()
            if tok:
                return tok, st, ex
            tok2, st2, ex2 = _session_user()
            return tok2, st2, (ex2 or ex)

    def _raise_explicit_bot_unusable(stage: str):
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
            
            
            _raise_explicit_bot_unusable(stage)
        if not tok:
            alt, alt_stage, alt_exc = _user()
            tok = alt
            
            _tok_from = (alt_stage or "user") if alt else _tok_from
            if not tok and not stage:
                stage, exc = alt_stage, alt_exc
    if not tok and stage and exc is None:
        
        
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
            
            
            _src = _tok_from or "user"
            return tok, _src
        return tok
    
    
    if exc:
        raise HTTPException(status_code=502, detail={
            "code": 502,
            
            
            "error_code": "CREDENTIAL_RESOLVE_FAILED",
            "stage": stage or "",
            "message": f"{_provider_display(provider)} 仓库 token 解析失败（{type(exc).__name__}）",
        })
    if _scope.linked_repo:
        
        raise HTTPException(status_code=424, detail={
            "code": "CREDENTIAL_NOT_CONFIGURED",
            "message": (f"{_provider_display(provider)} 授权仓库未托管 git 凭据（{rk} "
                        "在任务授权范围内，但无 bot、归属者或会话用户凭据），请先在平台托管该仓库凭据"),
        })
    raise HTTPException(status_code=424, detail={
        "code": "CREDENTIAL_NOT_CONFIGURED",
        
        
        "error_code": "CREDENTIAL_NOT_CONFIGURED",
        "message": (f"{_provider_display(provider)} 该仓库未配置任何可用凭据（无 bot，也无归属者/会话用户凭据）"
                    if not _scope.cross_repo else
                    f"{_provider_display(provider)} 授权仓库未托管 git 凭据（{rk} 在任务授权范围内）"),
    })






_WORKFLOW_REQ_HEADER = "x-grape-requires-workflow-write"
_WORKFLOW_TRUTHY = ("1", "true", "yes", "on")


def _workflow_write_required(repo_key: str, request=None) -> str:
    try:
        from src.domains.mgmt.user.repo_manager import (
            repo_requires_workflow_write as _rrw,
        )
        if _rrw(repo_key):
            return "repo_switch"
    except Exception as _e:  
        log.debug(f"workflow requirement read failed {repo_key}: {_e}")
    try:
        raw = (request.headers.get(_WORKFLOW_REQ_HEADER) if request is not None else "") or ""
        if str(raw).strip().lower() in _WORKFLOW_TRUTHY:
            return "task_header"
    except Exception:  
        pass
    return ""


def _workflow_write_state(repo_key: str, provider: str, credential_source: str,
                          user_id: str = "") -> dict:
    try:
        from src.domains.mgmt.user.repo_manager import (
            workflows_capability_for_credential as _wf_cap,
        )
        state = _wf_cap(repo_key, provider, credential_source, user_id=user_id) or {}
    except Exception as _e:  
        log.debug(f"workflow capability read failed {repo_key}: {_e}")
        state = {}
    return {
        "capability": state.get("capability"),
        "source": state.get("source") or (credential_source or "unknown"),
        "capability_key": state.get("capability_key") or WORKFLOW_CAPABILITY_KEY,
    }


def _workflow_gate_on(provider: str) -> bool:
    try:
        from src.domains.runtime.public import platform_gates_workflow_write
        return bool(platform_gates_workflow_write(provider))
    except Exception as _e:  
        log.debug(f"workflow gate read failed {provider}: {_e}")
        return False


def _workflow_gate_exchange(repo_key: str, provider: str, credential_source: str,
                            request=None, user_id: str = "") -> "tuple[str, dict, dict]":
    if not _workflow_gate_on(provider):
        return "", {"capability": None, "source": "not_gated",
                    "capability_key": WORKFLOW_CAPABILITY_KEY}, {}
    requirement = _workflow_write_required(repo_key, request)
    state = _workflow_write_state(repo_key, provider, credential_source, user_id=user_id)
    return requirement, state, _workflow_exchange_fields(state, requirement)


def _workflow_exchange_fields(state: dict, requirement: str) -> dict:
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
    
    
    if is_takeover_session(user):
        from src.kernel.repo_key import to_repo_key as _rk_tko
        _rk_t = _rk_tko(f"{p}:{_strip_provider_prefix(owner)}/{repo}")
        _ensure_takeover_repo_scope(user, _rk_t)
        
        try:
            from src.domains.runtime import public as _rt_finish
            _task_id = str(user.get("session_key") or "").replace("takeover:", "")
            if _rt_finish.takeover_finish_requested_any(_task_id):
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "takeover_finish_pending_read_only",
                    "message": "接管已申请 finish，等待用户确认；确认前不再下发 git 凭据"})
        except HTTPException:
            raise
        except Exception as e:  
            log.warning("git_credential finish check failed: %s", e)
        _proxy_base = str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip()
        if not _proxy_base:
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "GIT_PROXY_NOT_CONFIGURED",
                "message": "接管 token 只能走 Git 代理；未配置 GRAPE_GIT_PROXY_BASE，"
                           "已拒绝下发 bot PAT。请联系运维在主控进程配置 GRAPE_GIT_PROXY_BASE 后重试"})
        from src.domains.runtime import public as _rt_proxy
        
        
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
            
            
            "one_shot": False,
            "ttl_enforced": True,
            
            **_wf_extra_tko,
        }

    
    
    
    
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
                           "已拒绝签发无法在鉴权层失效的券。请联系运维在主控进程配置 "
                           "GRAPE_GIT_PROXY_BASE，或改用非一次性直取模式"})

    from src.domains.mgmt import git_credential_cache
    from src.domains.mgmt import repo_bot_status as _rbs
    
    from src.domains.mgmt.user.db import repo_has_bot_credential
    from src.kernel.repo_key import to_repo_key as _rk_ctor
    _rk_c = _rk_ctor(f"{p}:{_strip_provider_prefix(owner)}/{repo}")
    _has_bot = bool(repo_has_bot_credential(_rk_c))
    _cache_key = git_credential_cache.cache_key(p, _rk_c, user)
    
    
    _criteria_user = has_capability(user, CRITERIA_REPO_WRITE)
    if user.get("agent_type") != "chat" and _has_bot and _rbs.is_invalid(_rk_c) and not _criteria_user:
        log.warning("git_credential_bot_token_invalid", extra={
            "event": "git_credential_bot_token_invalid", "provider": p, "repo_key": _rk_c})
        
        
        git_credential_cache.invalidate(_cache_key, provider=p, repo_key=_rk_c,
                                        auth_type=user.get("auth_type", ""),
                                        agent_type=user.get("agent_type", ""),
                                        reason="bot_token_invalid")
        record_auth_failure_safe("cli_session", 401)
        raise HTTPException(status_code=401, detail=_rbs.rebind_detail(
            "仓库 Bot Token 已失效，不再返回失效凭据；请重新绑定 Bot Token 后重试",
            provider=p, has_bot_token=_has_bot))
    
    
    
    _wf_req, _wf_state, _wf_extra = "", {}, {}
    if _workflow_gate_on(p):
        _wf_cred_source = _repo_platform_token(
            owner, repo, user, p, with_source=True)[1]
        _wf_req, _wf_state, _wf_extra = _workflow_gate_exchange(
            _rk_c, p, _wf_cred_source, request,
            user_id=str((user or {}).get("id") or ""))
    if _wf_req and _wf_state.get("capability") is not True:
        
        log.warning("git_credential_workflow_scope_required", extra={
            "event": "git_credential_workflow_scope_required", "provider": p,
            "repo_key": _rk_c, "requirement": _wf_req,
            "capability_source": _wf_state.get("source") or "unknown"})
        raise HTTPException(status_code=424, detail=_workflow_scope_required_detail(
            _provider_display(p),
            capability_source=_wf_state.get("source") or "unknown",
            requirement=_wf_req))

    def _resolve() -> dict:
        token, _tok_source = _repo_platform_token(owner, repo, user, p, with_source=True)
        
        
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
        
        
        from src.kernel.repo_key import to_repo_key as _to_repo_key
        from src.domains.runtime import public as _runtime_public

        CloneEndpointError = _runtime_public.CloneEndpointError
        clone_params = _runtime_public.clone_params

        _repo_key_obj = _to_repo_key(f"{p}:{_o}/{repo}")
        
        
        
        
        try:
            from src.kernel.repo_rename import canonical_repo_key as _canon_clone_key

            _repo_key_obj = _canon_clone_key(_repo_key_obj) or _repo_key_obj
        except Exception as _cc_err:  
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
            
            
            try:
                _u2, _s2 = _runtime_public.username_for_token(p, token, _repo_key_obj)
                if _u2:
                    _uname, _usrc = _u2, (_s2 or "token_login")
            except Exception as _uerr:  
                
                
                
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
            
            
            "expires_in": _CREDENTIAL_TTL,
            "has_bot_token": _has_bot,
            
            "bot_token_status": _bt_status,
            
            "criteria_repo": _tok_source == "criteria_user",
            
            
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

    
    
    
    
    
    from src.domains.mgmt.git_credential_grant import issue_git_credential as _issue_gc
    from src.domains.runtime import public as _rt_clone

    try:
        _grant = _issue_gc(
            session_key=_session_key, repo_key=_rk_c,
            agent_type=str(user.get("agent_type") or "worker"),
            user_id=user.get("id") or 0, ttl=_CREDENTIAL_TTL)
        _grant_url = _rt_clone.proxy_clone_url(_rk_c, _proxy_base)
    except Exception as e:  
        log.warning(f"git_credential one_shot issue failed repo={_rk_c}: {type(e).__name__}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "GIT_CREDENTIAL_ISSUE_FAILED",
            "message": f"一次性券签发失败（{type(e).__name__}）；已拒绝退回长期凭据"})
    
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
