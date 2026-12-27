from __future__ import annotations

from collections.abc import Callable

from src.kernel.config import log

VALIDATION_UNSET = ""
VALIDATION_PENDING = "pending"
VALIDATION_VALIDATING = "validating"
VALIDATION_VALID = "valid"
VALIDATION_INVALID = "invalid"
VALIDATION_UNKNOWN = "unknown"

ALL_STATUSES = (VALIDATION_UNSET, VALIDATION_PENDING, VALIDATION_VALIDATING,
                VALIDATION_VALID, VALIDATION_INVALID)
ALL_DISPLAY_STATUSES = (VALIDATION_UNKNOWN, VALIDATION_PENDING, VALIDATION_VALIDATING,
                        VALIDATION_VALID, VALIDATION_INVALID)
BLOCKING_STATUSES = (VALIDATION_PENDING, VALIDATION_VALIDATING, VALIDATION_INVALID)
VALIDATABLE_STATUSES = (VALIDATION_PENDING, VALIDATION_VALIDATING, VALIDATION_UNSET)

EFFECTIVE_BLOCKED_PENDING = "blocked_pending_validation"
EFFECTIVE_BLOCKED_INVALID = "blocked_invalid_credential"
REASON_PENDING = "CREDENTIAL_VALIDATION_PENDING"
REASON_INVALID = "CREDENTIAL_INVALID"

_CLEANUP_HANDLERS: dict[str, Callable[..., dict | None]] = {}


def register_cleanup_handler(platform: str, fn) -> None:
    plat = str(platform or "").strip().lower()
    if not plat:
        return
    if fn is None:
        _CLEANUP_HANDLERS.pop(plat, None)
        return
    _CLEANUP_HANDLERS[plat] = fn


def cleanup_handler(platform: str):
    return _CLEANUP_HANDLERS.get(str(platform or "").strip().lower())


def normalize_status(raw) -> str:
    val = str(raw or "").strip().lower()
    return val if val in ALL_STATUSES else VALIDATION_UNSET


def display_status(raw) -> str:
    return normalize_status(raw) or VALIDATION_UNKNOWN


def block_state(status) -> tuple[str, str]:
    st = normalize_status(status)
    if st in (VALIDATION_PENDING, VALIDATION_VALIDATING):
        return EFFECTIVE_BLOCKED_PENDING, REASON_PENDING
    if st == VALIDATION_INVALID:
        return EFFECTIVE_BLOCKED_INVALID, REASON_INVALID
    return "", ""


def is_blocked_effective(effective_state) -> bool:
    return str(effective_state or "") in (EFFECTIVE_BLOCKED_PENDING,
                                          EFFECTIVE_BLOCKED_INVALID)


def read_states(provider_ids) -> dict[str, dict]:
    ids = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not ids:
        return {}
    from src.kernel.db_registry import cursor_for

    from datetime import datetime, timezone

    ph = ",".join("?" * len(ids))
    now = datetime.now(timezone.utc).isoformat()
    with cursor_for("mgmt") as c:
        c.execute(
            "SELECT p.id, p.validation_status, p.validation_error, p.validated_at, "
            "  (SELECT COUNT(1) FROM grape_t_sandbox_worker_jobs j "
            "    WHERE j.provider_id=p.id AND j.job_type='validate_cred' "
            "      AND j.status='running' AND j.lease_until<>'' AND j.lease_until > ?) "
            "    AS running_jobs "
            "FROM grape_t_sandbox_provider_config p WHERE p.id IN (" + ph + ")",
            (now,) + tuple(ids))
        rows = c.fetchall() or []
    out: dict[str, dict] = {}
    for pid, raw_status, raw_error, validated_at, running in rows:
        st = normalize_status(raw_status)
        running_n = int(running or 0)
        shown = VALIDATION_VALIDATING if (st == VALIDATION_PENDING and running_n > 0) else st
        effective, reason = block_state(shown)
        out[str(pid)] = {
            "validation_status": shown,
            "validation_display": display_status(shown),
            "validation_error": str(raw_error or ""),
            "validated_at": str(validated_at or ""),
            "validation_job_active": running_n > 0,
            "effective_state": effective,
            "reason": reason,
        }
    return out


def provider_state(provider_id: str) -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {}
    return read_states([pid]).get(pid) or {}


def _fingerprint_of(*values) -> str:
    import hashlib

    raw = "\x1f".join(str(v or "") for v in values)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def config_fingerprint(provider_id: str, cursor=None) -> str:
    pid = str(provider_id or "").strip()
    if not pid:
        return ""
    from src.kernel.db_registry import cursor_for

    sql = ("SELECT platform, endpoint, api_key_enc, extra_config, runtime_credential_id "
           "FROM grape_t_sandbox_provider_config WHERE id=?")
    try:
        if cursor is not None:
            cursor.execute(sql, (pid,))
            row = cursor.fetchone()
        else:
            with cursor_for("mgmt") as c:
                c.execute(sql, (pid,))
                row = c.fetchone()
    except Exception as e:
        log.warning(f"validate_cred: config fingerprint read failed provider={pid}: {e}")
        return ""
    return _fingerprint_of(*(row or ())) if row else ""


def validate_cred_payload(provider_id: str, credential_id: int = 0, cursor=None) -> dict:
    pid = str(provider_id or "").strip()
    return {"provider_id": pid, "credential_id": int(credential_id or 0),
            "config_fingerprint": config_fingerprint(pid, cursor=cursor)}


def invalidate_stale_jobs(provider_id: str, fingerprint: str) -> int:
    import json as _json
    from datetime import datetime, timezone

    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    if not pid:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    n = 0
    with cursor_for("mgmt", write=True) as c:
        c.execute("SELECT id, payload_json, status FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='validate_cred' "
                  "AND status IN ('queued','running')", (pid,))
        for jid, raw, status in (c.fetchall() or []):
            try:
                payload = _json.loads(raw or "{}")
            except Exception:
                payload = {}
            old_fp = str((payload or {}).get("config_fingerprint") or "")
            if old_fp and old_fp == str(fingerprint or ""):
                continue
            c.execute(
                "UPDATE grape_t_sandbox_worker_jobs SET status='cancelled', claimed_by='', "
                "claim_credential_id=0, lease_until='', finished_at=?, updated_at=?, "
                "error=? WHERE id=? AND status=?",
                (now, now,
                 "config changed while job was in flight; re-queued with new fingerprint",
                 jid, status))
            n += int(c.rowcount or 0)
    if n:
        log.info(f"[validate_cred] cancelled {n} stale job(s) provider={pid} "
                 f"fingerprint={str(fingerprint or '')[:12]}")
    return n


def reusable_validation_job(provider_id: str, fingerprint: str) -> str:
    import json as _json
    from datetime import datetime, timezone

    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    fp = str(fingerprint or "")
    if not pid or not fp:
        return ""
    now = datetime.now(timezone.utc).isoformat()
    with cursor_for("mgmt") as c:
        c.execute("SELECT id, payload_json, status, lease_until "
                  "FROM grape_t_sandbox_worker_jobs WHERE provider_id=? "
                  "AND job_type='validate_cred' AND status IN ('queued','running') "
                  "ORDER BY created_at DESC", (pid,))
        for jid, raw, status, lease in (c.fetchall() or []):
            if str(status) == "running" and (not lease or str(lease) <= now):
                continue
            try:
                payload = _json.loads(raw or "{}")
            except Exception:
                payload = {}
            if str((payload or {}).get("config_fingerprint") or "") == fp:
                return str(jid)
    return ""


def note_job_terminal_failure(c, provider_id: str, *, error: str = "",
                              now: str = "", attempts: int = 0,
                              fingerprint: str = "") -> bool:
    pid = str(provider_id or "").strip()
    if not pid:
        return False
    from datetime import datetime, timezone

    if fingerprint:
        _current_fp = config_fingerprint(pid, cursor=c)
        if _current_fp and str(fingerprint) != _current_fp:
            log.warning(f"[validate_cred] stale terminal failure ignored provider={pid} "
                        f"(config changed, job fingerprint mismatch)")
            return False

    _now = str(now or datetime.now(timezone.utc).isoformat())
    _why = f"validate_cred job dead_letter after {int(attempts or 0)} attempts" \
        if attempts else "validate_cred job terminal failure"
    note = f"{_why}: {str(error or '')}"[:512]
    c.execute(
        "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
        "validation_error=?, validated_at='', updated_at=? "
        "WHERE id=? AND COALESCE(validation_status,'') NOT IN (?, ?)",
        (VALIDATION_INVALID, note, _now, pid, VALIDATION_VALID, VALIDATION_INVALID))
    return int(getattr(c, "rowcount", 0) or 0) > 0


def reset_pending(provider_id: str, error: str = "") -> bool:
    from datetime import datetime, timezone
    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    if not pid:
        return False
    now = datetime.now(timezone.utc).isoformat()
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
            "validation_error=?, validated_at='', updated_at=? "
            "WHERE id=? AND COALESCE(validation_status,'')<>?",
            (VALIDATION_PENDING, str(error or "")[:512], now, pid, VALIDATION_PENDING))
        changed = int(c.rowcount or 0) > 0
    return changed


def mark_credential_ref_invalid(provider_id: str, error: str = "",
                                source: str = "") -> bool:
    from datetime import datetime, timezone
    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    if not pid:
        return False
    now = datetime.now(timezone.utc).isoformat()
    err = str(error or "")[:512]
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
            "validation_error=?, validated_at='', updated_at=? "
            "WHERE id=? AND COALESCE(validation_status,'')<>?",
            (VALIDATION_INVALID, err, now, pid, VALIDATION_INVALID))
        changed = int(c.rowcount or 0) > 0
    if changed:
        log.warning(f"validate_cred: credential ref invalid provider={pid} "
                    f"(source={source or 'revalidate'}): {err}")
    return changed


def _record_validation_metric(platform, *, ok: bool, reason: str = "",
                              error: str = "") -> None:
    try:
        from src.kernel.sandbox_worker_metrics import record_provider_check

        record_provider_check(platform, ok=ok, reason=reason, error=error)
    except Exception as e:
        log.debug(f"credential validation metric skipped: {type(e).__name__}: {e}")


def _run_cleanup(platform: str, credential_id: int, *, reclaim: bool) -> dict | None:
    handler = cleanup_handler(platform)
    cid = int(credential_id or 0)
    if handler is None or cid <= 0:
        return None
    try:
        return handler(cid, reclaim=reclaim)
    except Exception as e:
        log.warning(f"validate_cred: cleanup handler failed platform={platform!r} "
                    f"credential={cid}: {e}")
        return None


def _cleanup_pending(platform: str, credential_id: int) -> bool:
    return _run_cleanup(platform, credential_id, reclaim=False) is not None


def apply_result(provider_id: str, *, ok: bool, error: str = "",
                 source: str = "worker", actor: str = "",
                 reclaim: bool = False, fingerprint: str = "") -> dict:
    from datetime import datetime, timezone
    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    target = VALIDATION_VALID if ok else VALIDATION_INVALID
    if not pid:
        _record_validation_metric("", ok=False, reason="other")
        return {"provider_id": "", "status": "", "applied": False,
                "error": "provider_id required"}
    now = datetime.now(timezone.utc).isoformat()
    _err = "" if ok else str(error or "")[:512]
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "SELECT validation_status, enabled, runtime_credential_id, platform, "
            "endpoint, api_key_enc, extra_config "
            "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        row = c.fetchone()
        if not row:
            _record_validation_metric("", ok=False, reason="not_found")
            return {"provider_id": pid, "status": "", "applied": False,
                    "error": "provider not found"}
        current_fp = _fingerprint_of(row[3], row[4], row[5], row[6], row[2])
        if fingerprint and str(fingerprint) != current_fp:
            log.warning(f"validate_cred: stale result ignored provider={pid} "
                        f"(config changed, source={source})")
            _record_validation_metric(row[3], ok=False, reason="config_changed")
            return {"provider_id": pid, "status": normalize_status(row[0]),
                    "applied": False, "stale": True, "reason": "config_changed",
                    "credential_id": int(row[2] or 0)}
        current = normalize_status(row[0])
        if current == target:
            _cred = int(row[2] or 0)
            _plat = str(row[3] or "")
            _retained = bool((not ok) and _cleanup_pending(_plat, _cred)
                             and not reclaim)
            _record_validation_metric(_plat, ok=ok, reason="idempotent")
            return {"provider_id": pid, "status": target, "applied": False,
                    "idempotent": True,
                    "credential_id": _cred,
                    "relay_cleanup": None,
                    "relay_key_retained": _retained,
                    "enabled_untouched": True,
                    "error": _err}
        if current == VALIDATION_VALID and target == VALIDATION_INVALID:
            log.warning(f"validate_cred: stale invalid ignored provider={pid} "
                        f"(current=valid, source={source})")
            _record_validation_metric(row[3], ok=False, reason="stale_result")
            return {"provider_id": pid, "status": VALIDATION_VALID,
                    "applied": False, "stale": True,
                    "credential_id": int(row[2] or 0)}
        c.execute(
            "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
            "validation_error=?, validated_at=?, updated_at=? "
            "WHERE id=? AND COALESCE(validation_status,'')<>?",
            (target, _err, now, now, pid, target))
        applied = int(c.rowcount or 0) > 0

    credential_id = int(row[2] or 0)
    platform = str(row[3] or "")
    _record_validation_metric(platform, ok=ok, error=_err)
    relay_cleanup = None
    relay_key_retained = False
    if not ok and _cleanup_pending(platform, credential_id):
        if reclaim:
            relay_cleanup = _run_cleanup(platform, credential_id, reclaim=True)
            if relay_cleanup is not None:
                log.warning(
                    f"validate_cred: invalid credential provider={pid} "
                    f"credential={credential_id} platform={platform or '-'} "
                    f"cleanup="
                    f"{relay_cleanup.get('status') if isinstance(relay_cleanup, dict) else relay_cleanup}")
            else:
                log.warning(
                    f"validate_cred: invalid credential provider={pid} "
                    f"credential={credential_id} platform={platform or '-'} "
                    f"cleanup=unavailable")
        else:
            relay_key_retained = True
            log.warning(
                f"validate_cred: invalid credential provider={pid} "
                f"credential={credential_id} platform={platform or '-'} "
                f"cleanup=retained (explicit revoke/reissue will reclaim)")

    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit(
            "sandbox_credential_validated" if ok else "sandbox_credential_validation_failed",
            operator_id=str(actor or source)[:64],
            detail={"provider_id": pid, "credential_id": credential_id,
                    "validation_status": target, "source": str(source or "")[:32],
                    "error": _err[:200],
                    "relay_key_retained": relay_key_retained,
                    "relay_cleanup": (relay_cleanup.get("status")
                                      if isinstance(relay_cleanup, dict) else "")})
    except Exception as e:
        log.warning(f"validate_cred audit failed provider={pid}: {e}")

    log.info(f"[credential-validation] provider={pid} status={target} "
             f"source={source or '-'} applied={applied}")
    return {"provider_id": pid, "status": target, "applied": applied,
            "credential_id": credential_id, "relay_cleanup": relay_cleanup,
            "relay_key_retained": relay_key_retained,
            "enabled_untouched": True,
            "error": _err}
