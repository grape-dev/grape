import logging
import threading
import time

from fastapi import HTTPException

from src.api.deps import get_user_token_for
from src.api.oauth_token import _is_token_error, raise_reauth_required, with_oauth_token
from src.domains.mgmt.user import repo_ownership as _own
from src.domains.mgmt.user.repo_ownership import (
    _VCS_DENY,
    _VCS_PASS,
    _VCS_UNKNOWN,
    _lookup_org_ids_for_repo,
    _org_owner_info,
    _parse_repo_key_for_probe,
    log,
)


_UPSTREAM_ADMIN_CACHE: dict[tuple, tuple[float, dict]] = {}
_UPSTREAM_ADMIN_CACHE_LOCK = threading.Lock()
_UPSTREAM_ADMIN_INFLIGHT: dict[tuple, threading.Event] = {}
# 上游管理员权限探测缓存与 single-flight 保护：固定命名常量（项目设计记录 rationale 见 docs/issue-8322/spec.md「数值出处」）。
UPSTREAM_ADMIN_CACHE_TTL_SECONDS = 60.0
UPSTREAM_ADMIN_CACHE_MAX_ENTRIES = 512
UPSTREAM_ADMIN_SINGLEFLIGHT_WAIT_SECONDS = 5.0


def _upstream_cache_ttl() -> float:
    return UPSTREAM_ADMIN_CACHE_TTL_SECONDS


def _upstream_cache_max() -> int:
    return UPSTREAM_ADMIN_CACHE_MAX_ENTRIES


def _upstream_cache_enabled() -> bool:
    return _upstream_cache_ttl() > 0 and _upstream_cache_max() > 0


def _upstream_singleflight_wait() -> float | None:
    return UPSTREAM_ADMIN_SINGLEFLIGHT_WAIT_SECONDS


def _prune_upstream_admin_cache_locked(now: float, ttl: float,
                                       max_entries: int | None = None) -> None:
    if ttl > 0:
        stale = [k for k, hit in _UPSTREAM_ADMIN_CACHE.items()
                 if (now - hit[0]) >= ttl]
        for k in stale:
            _UPSTREAM_ADMIN_CACHE.pop(k, None)
    _cap = _upstream_cache_max() if max_entries is None else max(0, int(max_entries))
    if _cap <= 0:
        _UPSTREAM_ADMIN_CACHE.clear()
        return
    overflow = len(_UPSTREAM_ADMIN_CACHE) - _cap
    if overflow > 0:
        oldest = sorted(_UPSTREAM_ADMIN_CACHE.items(),
                        key=lambda kv: kv[1][0])[:overflow]
        for k, _ in oldest:
            _UPSTREAM_ADMIN_CACHE.pop(k, None)


def clear_upstream_repo_admin_cache() -> None:
    with _UPSTREAM_ADMIN_CACHE_LOCK:
        _UPSTREAM_ADMIN_CACHE.clear()


def _cache_get(cache_key, ttl: float) -> dict | None:
    with _UPSTREAM_ADMIN_CACHE_LOCK:
        now = time.monotonic()
        _prune_upstream_admin_cache_locked(now, ttl)
        hit = _UPSTREAM_ADMIN_CACHE.get(cache_key)
        if hit and (now - hit[0]) < ttl:
            return dict(hit[1])
    return None


def _cache_put(cache_key, ttl: float, result: dict) -> None:
    with _UPSTREAM_ADMIN_CACHE_LOCK:
        now = time.monotonic()
        _prune_upstream_admin_cache_locked(now, ttl)
        _UPSTREAM_ADMIN_CACHE[cache_key] = (
            now, {k: v for k, v in result.items() if k != "exc"})


def _token_fingerprint(user: dict) -> str:
    import hashlib
    raw = str((user or {}).get("token") or (user or {}).get("api_key") or "")
    if not raw:
        raw = f"{(user or {}).get('auth_type') or ''}:{(user or {}).get('username') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _probe_upstream_repo_admin_uncached(user: dict, provider: str, owner: str, repo: str) -> dict:
    from src.domains.mgmt.user.repo_manager import _PermissionProbeError, vcs_user_login
    from src.domains.mgmt.vcs import create_provider

    uid = str((user or {}).get("id") or "")
    provider = (provider or "").strip().lower()

    def _attempt(token: str) -> dict:
        res = {"state": _VCS_UNKNOWN, "role": "", "access_level": 0,
               "reason": "", "exc": None}
        try:
            login = vcs_user_login(provider, token)
        except _PermissionProbeError as _exc:
            res["reason"] = str(getattr(_exc, "reason", "rate_limited") or "rate_limited")
            return res
        except HTTPException as exc:
            code = int(getattr(exc, "status_code", 0) or 0)
            res["reason"] = ("no_credential" if code in (401, 403)
                             else ("rate_limited" if code == 429 else "upstream_error"))
            res["exc"] = exc
            return res
        except Exception as exc:
            if _is_token_error(exc):
                raise
            if _is_rate_limited(exc):
                res["reason"] = "rate_limited"
                return res
            res["reason"] = "upstream_error"
            log.debug(f"upstream repo admin probe: login failed ({provider}): {exc}")
            return res
        if not login:
            res["reason"] = "no_identity"
            return res
        try:
            adapter = create_provider(provider)
            raw = adapter.is_upstream_repo_admin(token, owner, repo, login)
        except Exception as exc:
            code = int(getattr(exc, "status_code", 0) or 0)
            if _is_rate_limited(exc) or code == 429:
                res["reason"] = "rate_limited"
                return res
            if code in (401, 403, 404):
                res["state"] = _VCS_DENY
                res["reason"] = "upstream_denied"
                return res
            if _is_token_error(exc):
                raise
            res["reason"] = "upstream_error"
            log.debug(f"upstream repo admin probe: adapter failed ({provider}): {exc}")
            return res
        raw = raw if isinstance(raw, dict) else {}
        state = str(raw.get("state") or "").lower()
        role = str(raw.get("role") or "")
        try:
            level = int(raw.get("access_level") or 0)
        except (TypeError, ValueError):
            level = 0
        if state in ("allowed", "pass", "ok"):
            res["state"] = _VCS_PASS
        elif state in ("denied", "deny") or (state == "" and raw.get("allowed") is not None):
            res["state"] = _VCS_PASS if raw.get("allowed") else _VCS_DENY
        elif state == "unknown":
            res["state"] = _VCS_UNKNOWN
        res["role"] = role
        res["access_level"] = level
        res["reason"] = str(raw.get("reason") or ("admin" if res["state"] == _VCS_PASS
                                                 else "not_repo_admin"))
        if raw.get("upstream_status") is not None:
            res["upstream_status"] = int(raw.get("upstream_status") or 0)
        return res

    out = {"state": _VCS_UNKNOWN, "role": "", "access_level": 0,
           "reason": "no_credential", "exc": None}
    try:
        _r = with_oauth_token(user, provider, _attempt)
    except _PermissionProbeError as _exc:
        out["reason"] = str(getattr(_exc, "reason", "rate_limited") or "rate_limited")
        _r = None
    except HTTPException as exc:
        out["exc"] = exc
        code = int(getattr(exc, "status_code", 0) or 0)
        out["reason"] = ("rate_limited" if code == 429
                         else ("no_credential" if code in (401, 403) else "upstream_error"))
        _r = None
    except Exception as exc:
        if _is_token_error(exc):
            raise
        log.debug(f"upstream repo admin probe: oauth unavailable ({provider}): {exc}")
        _r = None
    else:
        if _r and _r.get("state") != _VCS_UNKNOWN:
            result = dict(_r)
            result.pop("exc", None)
            return result

    try:
        pat = get_user_token_for(str((user or {}).get("username") or ""),
                                 user_id=uid, provider=provider)
    except Exception as exc:
        log.debug(f"upstream repo admin probe: pat unavailable ({provider}): {exc}")
        pat = ""
    if not pat and out["reason"] in ("rate_limited", "upstream_unavailable"):
        return out
    if pat:
        try:
            _r = _attempt(str(pat))
        except Exception as exc:
            if _is_token_error(exc):
                try:
                    raise_reauth_required(provider)
                except HTTPException as exc2:
                    out.update({"state": _VCS_UNKNOWN, "exc": exc2,
                                "reason": "no_credential"})
                    return out
            _r = None
        if _r is not None:
            out.update({k: v for k, v in _r.items()})
            out.pop("exc", None)
    return out


def _unknown_probe_result(reason: str) -> dict:
    return {"state": _VCS_UNKNOWN, "role": "", "access_level": 0,
            "reason": reason, "exc": None}


def _probe_upstream_repo_admin(user: dict, provider: str, owner: str, repo: str) -> dict:
    uid = str((user or {}).get("id") or "")
    provider = (provider or "").strip().lower()
    cache_key = (uid, provider, (owner or "").lower(), (repo or "").lower(),
                 _token_fingerprint(user))
    ttl = _upstream_cache_ttl()
    if not _upstream_cache_enabled() or not (uid and provider and owner and repo):
        return _probe_upstream_repo_admin_uncached(user, provider, owner, repo)
    hit = _cache_get(cache_key, ttl)
    if hit is not None:
        return hit
    _owner = False
    _ev = None
    with _UPSTREAM_ADMIN_CACHE_LOCK:
        _ev = _UPSTREAM_ADMIN_INFLIGHT.get(cache_key)
        if _ev is None:
            _ev = threading.Event()
            _UPSTREAM_ADMIN_INFLIGHT[cache_key] = _ev
            _owner = True
    if not _owner:
        _wait = _upstream_singleflight_wait()
        _signaled = _ev.wait(_wait)
        hit = _cache_get(cache_key, ttl)
        if hit is not None:
            return hit
        if not _signaled:
            log.warning(f"upstream repo admin probe single-flight timeout "
                        f"({provider}): return unknown")
        return _unknown_probe_result(
            "singleflight_timeout" if not _signaled else "upstream_unknown")
    try:
        result = _probe_upstream_repo_admin_uncached(user, provider, owner, repo)
        if result.get("state") in (_VCS_PASS, _VCS_DENY):
            _cache_put(cache_key, ttl, result)
        return result
    finally:
        if _owner:
            with _UPSTREAM_ADMIN_CACHE_LOCK:
                _UPSTREAM_ADMIN_INFLIGHT.pop(cache_key, None)
            _ev.set()


def _is_rate_limited(exc) -> bool:
    from src.domains.mgmt.user.repo_manager import _PermissionProbeError
    if isinstance(exc, _PermissionProbeError):
        return str(getattr(exc, "reason", "rate_limited") or "rate_limited") == "rate_limited"
    from src.domains.mgmt.vcs.base import structured_http_status
    return structured_http_status(exc) == 429


def _can_repair_result(allowed: bool, actions: list[str], reason_code: str, *,
                       retryable: bool = False, required_action: str = "",
                       **extra) -> dict:
    out = {"allowed": bool(allowed),
           "allowed_actions": list(actions or []),
           "reason_code": str(reason_code or ""),
           "retryable": bool(retryable),
           "required_action": str(required_action or "")}
    out.update(extra)
    return out


def _ownership_context(user: dict, repo_key: str) -> dict:
    uid = str((user or {}).get("id") or "")
    rec = _own._recorded_ownership(user, repo_key)
    row = rec.get("row") or {}
    host_uid = str(row.get("host_user_id") or "")
    if host_uid in ("", "0", "None"):
        host_uid = ""
    org_ids = []
    row_org = str(row.get("org_id") or "").strip()
    if row_org:
        org_ids.append(row_org)
    for oid in rec.get("cands") or []:
        if oid and oid not in org_ids:
            org_ids.append(str(oid))
    personal_owner = False
    org_admin = bool(rec.get("is_org_admin"))
    effective_host = host_uid
    org_lookup_failed = False
    for oid in org_ids:
        try:
            info = _org_owner_info(oid)
        except Exception as exc:
            org_lookup_failed = True
            log.warning(f"hosting permission: org owner lookup failed "
                        f"({repo_key}/{oid}): {exc}")
            continue
        if info.get("is_personal"):
            if info.get("owner_id") and str(info["owner_id"]) == uid:
                personal_owner = True
            if not effective_host and info.get("owner_id"):
                effective_host = str(info["owner_id"])
    owner_known = bool(host_uid or personal_owner or effective_host)
    return {
        "uid": uid, "rec": rec, "row": row, "host_uid": host_uid,
        "org_ids": org_ids, "row_org": row_org, "personal_owner": personal_owner,
        "org_admin": org_admin, "effective_host_user_id": effective_host,
        "owner_known": owner_known,
        "lookup_failed": bool(rec.get("lookup_failed")) or org_lookup_failed,
        "cands": list(rec.get("cands") or []),
    }


def can_repair_hosting(user: dict, repo_key: str, *, api_token: str | None = None) -> dict:
    uid = str((user or {}).get("id") or "")
    if not uid:
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN",
                                  required_action="login")
    from src.api.auth_caps import USER_SCOPE, has_capability
    auth_type = str((user or {}).get("auth_type") or "").lower()
    if auth_type in ("session_token", "session", "tk", "takeover", "tko") \
            and not has_capability(user, USER_SCOPE):
        return _can_repair_result(False, [], "CAPABILITY_REQUIRED",
                                  required_action="use_user_credential")
    if api_token is None:
        try:
            provider = _parse_repo_key_for_probe(repo_key)[0]
            api_token = get_user_token_for(str((user or {}).get("username") or ""),
                                           user_id=uid, provider=provider) or ""
        except Exception as exc:
            log.warning(f"hosting permission: credential lookup failed "
                        f"({repo_key}): {type(exc).__name__}: {exc}")
            return _can_repair_result(False, [], "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                                      retryable=True, required_action="retry")
    if not api_token:
        return _can_repair_result(False, [], "TOKEN_NOT_BOUND",
                                  required_action="bind_platform_token")
    try:
        ctx = _ownership_context(user, repo_key)
    except Exception as exc:
        log.warning(f"can_repair_hosting: ownership lookup failed ({repo_key}): {exc}")
        return _can_repair_result(False, [], "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                                  retryable=True, required_action="retry")
    if ctx["lookup_failed"]:
        return _can_repair_result(False, [], "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                                  retryable=True, required_action="retry")
    _host_uid = ctx["host_uid"]
    if _host_uid and _host_uid == uid:
        return _can_repair_result(True, ["repair", "rehost"], "HOST_SELF",
                                  required_action="", host_user_id=_host_uid)
    if ctx["personal_owner"] and not ctx["lookup_failed"]:
        return _can_repair_result(True, ["repair", "rehost"], "PERSONAL_ORG_OWNER",
                                  host_user_id=_host_uid)
    if _host_uid and _host_uid != uid and not ctx["org_admin"]:
        return _can_repair_result(False, [], "REPO_HOSTED_BY_OTHER",
                                  required_action="", host_user_id=_host_uid)
    provider, owner, repo = _parse_repo_key_for_probe(repo_key)
    probe = _probe_upstream_repo_admin(user, provider, owner, repo)
    state = probe.get("state")
    if state == _VCS_PASS:
        if ctx["org_admin"]:
            return _can_repair_result(True, ["repair", "rehost"],
                                      "ORG_ADMIN_AND_UPSTREAM_ADMIN",
                                      vcs_role=probe.get("role") or "",
                                      host_user_id=_host_uid)
        if not ctx["org_ids"] and not _host_uid and not ctx["cands"]:
            return _can_repair_result(False, [], "REPO_UNOWNED_REQUIRES_CLAIM",
                                      required_action="claim",
                                      vcs_role=probe.get("role") or "",
                                      host_user_id=_host_uid)
        if _host_uid and _host_uid != uid:
            return _can_repair_result(False, [], "REPO_HOSTED_BY_OTHER",
                                      required_action="", host_user_id=_host_uid)
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN")
    if state == _VCS_DENY:
        if probe.get("reason") == "credential_rejected" \
                or int(probe.get("upstream_status") or 0) == 401:
            return _can_repair_result(False, [], "UPSTREAM_CREDENTIAL_INVALID",
                                      required_action="rebind_credential",
                                      host_user_id=_host_uid)
        if ctx["org_admin"]:
            return _can_repair_result(False, [], "REPO_ADMIN_REQUIRED",
                                      required_action="grant_repo_admin",
                                      host_user_id=_host_uid)
        if _host_uid and _host_uid != uid:
            return _can_repair_result(False, [], "REPO_HOSTED_BY_OTHER",
                                      required_action="", host_user_id=_host_uid)
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN")
    _orphan = not ctx["org_ids"] and not _host_uid and not ctx["cands"]
    _probe_reason = str(probe.get("reason") or "")
    if _orphan and _probe_reason not in ("rate_limited", "upstream_unavailable",
                                         "upstream_error"):
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN")
    if probe.get("exc") is not None:
        code = int(getattr(probe["exc"], "status_code", 0) or 0)
        if code == 401:
            return _can_repair_result(False, [], "UPSTREAM_CREDENTIAL_INVALID",
                                      required_action="rebind_credential")
        if code == 429:
            return _can_repair_result(False, [], "UPSTREAM_RATE_LIMITED",
                                      retryable=True, required_action="retry")
    if probe.get("reason") == "rate_limited" \
            or int(probe.get("upstream_status") or 0) == 429:
        return _can_repair_result(False, [], "UPSTREAM_RATE_LIMITED",
                                  retryable=True, required_action="retry")
    if probe.get("reason") in ("no_credential", "credential_rejected"):
        return _can_repair_result(False, [], "UPSTREAM_CREDENTIAL_INVALID",
                                  required_action="rebind_credential")
    return _can_repair_result(False, [], "UPSTREAM_UNAVAILABLE",
                              retryable=True, required_action="retry")


def can_claim_orphan_hosting(user: dict, repo_key: str, *,
                             api_token: str | None = None) -> dict:
    uid = str((user or {}).get("id") or "")
    if not uid:
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN")
    if api_token is None:
        try:
            provider = _parse_repo_key_for_probe(repo_key)[0]
            api_token = get_user_token_for(str((user or {}).get("username") or ""),
                                           user_id=uid, provider=provider) or ""
        except Exception as exc:
            log.warning(f"hosting permission: credential lookup failed "
                        f"({repo_key}): {type(exc).__name__}: {exc}")
            return _can_repair_result(False, [], "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                                      retryable=True, required_action="retry")
    if not api_token:
        return _can_repair_result(False, [], "TOKEN_NOT_BOUND",
                                  required_action="bind_platform_token")
    try:
        ctx = _ownership_context(user, repo_key)
    except Exception as exc:
        log.warning(f"can_claim_orphan_hosting: ownership failed ({repo_key}): {exc}")
        return _can_repair_result(False, [], "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                                  retryable=True)
    if ctx["lookup_failed"]:
        return _can_repair_result(False, [], "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                                  retryable=True)
    if ctx["org_ids"] or ctx["host_uid"] or ctx["cands"]:
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN")
    provider, owner, repo = _parse_repo_key_for_probe(repo_key)
    probe = _probe_upstream_repo_admin(user, provider, owner, repo)
    if probe.get("state") == _VCS_PASS:
        return _can_repair_result(True, ["claim", "rehost"], "ORPHAN_UPSTREAM_ADMIN",
                                  vcs_role=probe.get("role") or "")
    if probe.get("state") == _VCS_DENY:
        if probe.get("reason") == "credential_rejected" \
                or int(probe.get("upstream_status") or 0) == 401:
            return _can_repair_result(False, [], "UPSTREAM_CREDENTIAL_INVALID",
                                      required_action="rebind_credential")
        return _can_repair_result(False, [], "REPO_CLAIM_FORBIDDEN")
    if probe.get("reason") == "rate_limited" \
            or int(probe.get("upstream_status") or 0) == 429:
        return _can_repair_result(False, [], "UPSTREAM_RATE_LIMITED", retryable=True)
    return _can_repair_result(False, [], "UPSTREAM_UNAVAILABLE", retryable=True)
