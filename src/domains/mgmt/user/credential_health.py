from __future__ import annotations

import time

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS
from src.kernel.repo_key import parse_repo_key

HEALTH_VALID = "valid"
HEALTH_EXPIRED = "expired"
HEALTH_DENIED = "denied"
HEALTH_EXPIRING = "expiring_soon"
HEALTH_UNKNOWN = "unknown"

_HTTP_TO_HEALTH = {401: HEALTH_EXPIRED, 403: HEALTH_DENIED}

_HOST_STATUS = {HEALTH_EXPIRED: "credential_expired", HEALTH_DENIED: "credential_denied"}

_BOT_STATUS_ALIAS = {"invalid": HEALTH_EXPIRED}

BOT_STATUS_INACTIVE = frozenset({HEALTH_EXPIRED, HEALTH_DENIED, "invalid"})

_FALLBACK_ERRORS = (ImportError, AttributeError, ValueError, TypeError, RuntimeError)


def _public():
    from src.domains.mgmt import public as _p

    return _p


def _userdb():
    from src.domains.mgmt.user import db as _db

    return _db


def _record_health_metric(provider: str, health: str) -> None:
    try:
        from src.kernel.credential_health_metrics import record as _record

        _record(provider, health)
    except _FALLBACK_ERRORS as e:
        log.debug(f"credential_health: metric record skipped ({provider}/{health}): {e}")


def normalize_bot_status(raw) -> str:
    _v = str(raw or "").strip().lower()
    return _BOT_STATUS_ALIAS.get(_v, _v)


_REASON = {
    HEALTH_EXPIRED: "上游拒绝该凭据（401，令牌过期或被吊销）",
    HEALTH_DENIED: "该凭据无权写入此仓库（403，缺少仓库写权限）",
}


def health_from_http_status(status) -> str:
    try:
        return _HTTP_TO_HEALTH.get(int(status or 0), "")
    except (TypeError, ValueError):
        return ""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _target(repo_key: str):
    try:
        row = _public().repo_credential_target_any(repo_key)
    except DB_ERRORS + _FALLBACK_ERRORS as e:
        log.debug(f"credential_health: target lookup failed ({repo_key}): {e}")
        return None
    if not row:
        return None
    return str(row[0] or ""), str(row[1] or "")


def _host_credential_in_use(host_uid: str) -> bool:
    if str(host_uid or "") in ("", "0"):
        return False
    return True


def record_credential_failure(user_id, provider: str, kind: str, http_status,
                              reason: str = "") -> "dict | None":
    health = health_from_http_status(http_status)
    uid = str(user_id or "").strip()
    if not health or not uid:
        return None
    provider = str(provider or "")
    checked_at = _now()
    reason_text = (reason or _REASON.get(health, ""))[:255]
    _public().set_credential_health_any(uid, provider, kind or "pat",
                                        health, reason_text, checked_at)
    _record_health_metric(provider, health)
    log.info(f"credential_health: credential {provider}/{kind or 'pat'} user={uid} -> {health}")
    return {"push_credential_health": health, "reason": reason_text,
            "checked_at": checked_at}


def record_repo_use_failure(repo_key: str, http_status, reason: str = "") -> "dict | None":
    health = health_from_http_status(http_status)
    if not health or not repo_key:
        return None
    target = _target(repo_key)
    if not target:
        return None
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""
    checked_at = _now()
    reason_text = (reason or _REASON.get(health, ""))[:255]

    host_path = _host_credential_in_use(host_uid)
    if host_path:
        _public().set_credential_health_any(host_uid, provider, "pat", health, reason_text, checked_at)
    elif bot_status or _repo_has_bot_credential(repo_key):
        _public().set_repo_bot_token_status_any(repo_key, health)
    else:
        return None

    _project_host_status(repo_key, host_uid if host_path else "", provider,
                         _HOST_STATUS[health], reason_text)
    log.info(f"credential_health: {repo_key} push credential -> {health}")
    _record_health_metric(provider, health)
    return push_credential_health_for_repo(repo_key)


def _project_host_status(repo_key: str, host_uid: str, provider: str, status: str,
                         error: str = "") -> None:
    try:
        db = _userdb()
        _takeover = ("", "credential_expired", "credential_denied")
        if host_uid:
            if status:
                db.set_host_status_for_host_credential(
                    host_uid, provider, status, "rebind", error, only_from=_takeover)
            else:
                db.set_host_status_for_host_credential(
                    host_uid, provider, "", only_from=("credential_expired", "credential_denied"))
            return
        if not db.managed_repo_exists(repo_key):
            return
        if db.get_host_status(repo_key) not in _takeover:
            return
        if status:
            db.set_host_status(repo_key, status, "rebind", error)
        else:
            db.set_host_status(repo_key, "")
    except DB_ERRORS + _FALLBACK_ERRORS as e:
        log.warning(f"credential_health: project host_status failed ({repo_key}): {e}")


def _repo_has_bot_credential(repo_key: str) -> bool:
    try:
        return bool(_userdb().repo_has_bot_credential(repo_key))
    except DB_ERRORS + _FALLBACK_ERRORS:
        return False


def record_repo_use_success(repo_key: str) -> "dict | None":
    if not repo_key:
        return None
    target = _target(repo_key)
    if not target:
        return None
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""
    checked_at = _now()
    changed = False
    pub = _public()

    host_path = _host_credential_in_use(host_uid)
    if host_path:
        row = pub.get_credential_health_any(host_uid, provider, "pat")
        current = str((row or [""])[0] or "").strip().lower()
        if current in (HEALTH_EXPIRED, HEALTH_DENIED, ""):
            pub.set_credential_health_any(host_uid, provider, "pat",
                                          HEALTH_VALID, "", checked_at)
            changed = True
    elif normalize_bot_status(bot_status) in (HEALTH_EXPIRED, HEALTH_DENIED, ""):
        pub.set_repo_bot_token_status_any(repo_key, "")
        changed = True

    _project_host_status(repo_key, host_uid if host_path else "", provider, "")
    if changed:
        log.info(f"credential_health: {repo_key} push credential self-healed")
    return push_credential_health_for_repo(repo_key)


def _expiry_hint(expires_at: str) -> str:
    try:
        from src.domains.mgmt.user.credential_expiry import (
            STATE_SOON, CredentialExpiry,
        )
        snap = CredentialExpiry.parse(expires_at)
        return HEALTH_EXPIRING if snap.state == STATE_SOON else ""
    except _FALLBACK_ERRORS:
        return ""


def _host_pat_snapshot(host_uid: str, provider: str, cache: "dict | None" = None) -> dict:
    key = (host_uid, provider)
    if cache is not None and key in cache:
        return cache[key]
    snap = {"health": "", "checked_at": "", "expires_at": ""}
    try:
        row = _public().get_credential_health_any(host_uid, provider, "pat")
        if row:
            snap["health"] = str(row[0] or "").strip().lower()
            snap["checked_at"] = str(row[2] or "")
    except DB_ERRORS + _FALLBACK_ERRORS as e:
        log.warning(f"credential_health: read host health failed ({host_uid}/{provider}): {e}")
    try:
        cfg = _userdb().get_credential(host_uid, provider, "pat", read_only=True) or {}
        snap["expires_at"] = str(cfg.get("expires_at") or "")
    except DB_ERRORS + _FALLBACK_ERRORS as e:
        log.debug(f"credential_health: read host expires_at failed ({host_uid}/{provider}): {e}")
    if cache is not None:
        cache[key] = snap
    return snap


_EXPIRY_MAP_KEY = "__expiry_map__"
_TARGETS_MAP_KEY = "__targets_map__"


def _prefetch_targets_map(repo_keys, cache: dict) -> None:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return
    try:
        cache[_TARGETS_MAP_KEY] = _public().repo_credential_targets_map(keys)
    except DB_ERRORS + _FALLBACK_ERRORS as e:
        log.debug(f"credential_health: targets prefetch skipped: {e}")


def push_credential_health_for_repo(repo_key: str, cache: "dict | None" = None) -> dict:
    out = {"push_credential_health": "", "expires_at": "",
           "checked_at": "", "push_credential_source": ""}
    if not repo_key:
        return out
    tmap = (cache or {}).get(_TARGETS_MAP_KEY)
    if tmap is not None:
        target = tmap.get(repo_key) if isinstance(tmap, dict) else None
    else:
        target = _target(repo_key)
    if not target:
        return out
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""

    if _host_credential_in_use(host_uid):
        out["push_credential_source"] = "host_pat"
        snap = _host_pat_snapshot(host_uid, provider, cache)
        health = snap["health"]
        expires_at = snap["expires_at"]
        if health in (HEALTH_VALID, HEALTH_EXPIRED, HEALTH_DENIED):
            out["push_credential_health"] = health
        else:
            out["push_credential_health"] = _expiry_hint(expires_at) or HEALTH_UNKNOWN
        out["expires_at"] = expires_at
        out["checked_at"] = snap["checked_at"]
        _record_health_metric(provider, out["push_credential_health"])
        return out

    out["push_credential_source"] = "repo_bot"
    status = normalize_bot_status(bot_status)
    if status in (HEALTH_EXPIRED, HEALTH_DENIED, HEALTH_VALID):
        out["push_credential_health"] = status
    else:
        expiry_map = (cache or {}).get(_EXPIRY_MAP_KEY)
        if expiry_map is not None:
            expires_at = expiry_map.get(repo_key, "")
        else:
            try:
                from src.domains.insight.public import repo_credential_value
                expires_at = str(repo_credential_value(repo_key, "expires_at") or "")
            except DB_ERRORS + _FALLBACK_ERRORS as e:
                log.debug(f"credential_health: read expires_at failed ({repo_key}): {e}")
                expires_at = ""
        out["expires_at"] = expires_at
        out["push_credential_health"] = _expiry_hint(expires_at) or HEALTH_UNKNOWN
    return out


def _prefetch_expiry_map(repo_keys, cache: dict) -> None:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return
    try:
        from src.domains.insight.public import repo_credential_values_map
        cache[_EXPIRY_MAP_KEY] = repo_credential_values_map(keys, "expires_at")
    except DB_ERRORS + _FALLBACK_ERRORS as e:
        log.debug(f"credential_health: expiry prefetch skipped: {e}")


def push_credential_health_bulk(repo_keys) -> dict:
    out: dict = {}
    cache: dict = {}
    _prefetch_targets_map(repo_keys, cache)
    _prefetch_expiry_map(repo_keys, cache)
    for rk in (repo_keys or []):
        if not rk:
            continue
        try:
            out[rk] = push_credential_health_for_repo(rk, cache)
        except DB_ERRORS + _FALLBACK_ERRORS as e:
            log.warning(f"credential_health: bulk projection failed ({rk}): {e}")
            out[rk] = {"push_credential_health": "", "expires_at": "",
                       "checked_at": "", "push_credential_source": ""}
    return out
