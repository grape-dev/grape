from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.kernel.config import log
from src.kernel.repo_key import to_repo_key

VCS_STATUS_OK = "ok"
VCS_STATUS_MISSING = "vcs_missing"

PERMANENT_BACKOFF_SECONDS = (300, 900, 3600)

REPO_ABSENCE_STATUSES = frozenset({404, 410})

CREDENTIAL_REPO = "repo"
CREDENTIAL_CALLER = "caller"

PROBE_TIMEOUT_SECONDS = 5

STATE_CACHE_TTL_SECONDS = 30.0

NOTE_MIN_INTERVAL_SECONDS = 30.0

PROBE_LEASE_SECONDS = 60.0

_STATE_CACHE: dict[str, tuple[float, dict]] = {}
_LAST_NOTE_AT: dict[str, datetime] = {}
_PROBE_LEASES: dict[str, float] = {}
_CACHE_LOCK = threading.Lock()

_CALLER_LOG_DEDUPER = None
_CALLER_LOG_LOCK = threading.Lock()


def _caller_log_deduper():
    global _CALLER_LOG_DEDUPER
    if _CALLER_LOG_DEDUPER is None:
        with _CALLER_LOG_LOCK:
            if _CALLER_LOG_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                try:
                    _win = max(1.0, float(os.environ.get(
                        "GRAPE_UPSTREAM_LOG_WINDOW_SECONDS", "") or 60.0))
                except (TypeError, ValueError):
                    _win = 60.0
                _CALLER_LOG_DEDUPER = WindowDeduper(_win)
    return _CALLER_LOG_DEDUPER


def clear_cache() -> None:
    global _CALLER_LOG_DEDUPER
    with _CACHE_LOCK:
        _STATE_CACHE.clear()
        _LAST_NOTE_AT.clear()
        _PROBE_LEASES.clear()
    with _CALLER_LOG_LOCK:
        _CALLER_LOG_DEDUPER = None


def is_permanent_status(status: Any) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code != 429


def is_repo_absence_status(status: Any) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code in REPO_ABSENCE_STATUSES


def backoff_seconds(fail_count: int) -> int:
    try:
        n = int(fail_count)
    except (TypeError, ValueError):
        n = 1
    if n < 1:
        n = 1
    idx = min(n - 1, len(PERMANENT_BACKOFF_SECONDS) - 1)
    return PERMANENT_BACKOFF_SECONDS[idx]


def _now(now: Optional[datetime] = None) -> datetime:
    return now or datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(raw: Any) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)



def _mgmt_lib():
    try:
        from src.kernel.domain_read import mgmt_lib
        lib = mgmt_lib(foreign_only=False)
        if lib is not None:
            return lib
    except Exception:  # noqa: BLE001 - lib 只是加速通道，不可用即回落
        pass
    try:
        from src.domains import mgmt as _mgmt_pkg  # noqa: F401
        from src.domains.mgmt import public as _mgmt_public
        return _mgmt_public
    except Exception:  # noqa: BLE001
        return None


def _read_state_db(repo_key: str) -> Optional[dict]:
    lib = _mgmt_lib()
    if lib is None:
        return None
    try:
        row = lib.get_repo_vcs_health(repo_key)
        return dict(row or {})
    except Exception as exc:  # noqa: BLE001
        log.debug(f"issue_poll_breaker: read state failed {repo_key}: {exc}")
        return None


def _write_state_db(repo_key: str, fields: dict) -> bool:
    if not fields:
        return True
    lib = _mgmt_lib()
    if lib is None:
        return False

    def _apply() -> int:
        return int(lib.set_repo_vcs_health(repo_key, dict(fields)) or 0)

    try:
        from src.kernel import cross_write
        if cross_write.submit_if_lib(lib, "mgmt", "repo_vcs_health_update",
                                     f"repo-vcs-health:{repo_key}",
                                     {"repo_key": repo_key, "fields": dict(fields)},
                                     _apply, log=log):
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"issue_poll_breaker: cross write failed, fallback to lib ({repo_key}): {exc}")
    try:
        _apply()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"issue_poll_breaker: persist state failed {repo_key}: {exc}")
        return False


def state(repo_key: str, *, fresh: bool = False) -> dict:
    rk = to_repo_key(repo_key)
    if not rk:
        return {}
    _now_mono = time.monotonic()
    if not fresh:
        with _CACHE_LOCK:
            entry = _STATE_CACHE.get(rk)
        if entry and _now_mono - entry[0] < STATE_CACHE_TTL_SECONDS:
            return dict(entry[1])
    row = _read_state_db(rk)
    if row is None:
        return {}
    with _CACHE_LOCK:
        _STATE_CACHE[rk] = (_now_mono, dict(row))
    return dict(row)


def _update_state(repo_key: str, fields: dict) -> dict:
    rk = to_repo_key(repo_key)
    cur = state(rk, fresh=True)
    merged = dict(cur)
    merged.update({k: v for k, v in fields.items()})
    ok = _write_state_db(rk, fields)
    with _CACHE_LOCK:
        _STATE_CACHE[rk] = (time.monotonic(), dict(merged))
    if not ok:
        log.debug(f"issue_poll_breaker: state not persisted, process-local only ({rk})")
    return merged



def probe_repo(repo_key: str, *, client=None) -> str:
    rk = to_repo_key(repo_key)
    if not rk:
        return "unknown"
    try:
        if client is None:
            from src.domains.runtime.pipeline.event_pipeline import (
                _build_issue_read_client, _resolve_issue_read_token)
            token = _resolve_issue_read_token(rk)
            if not token:
                return "unknown"
            client = _build_issue_read_client(rk, token)
        info = client.get_repo_info(timeout=PROBE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"issue_poll_breaker: probe failed {rk}: {exc}")
        return "unknown"
    if not isinstance(info, dict):
        return "unknown"
    err = str(info.get("error") or "").strip()
    status = info.get("status_code")
    if str(status) == "404":
        return "missing"
    if err:
        return "unknown"
    return "exists"


def _probe_due(st: dict, now: datetime) -> bool:
    if st.get("vcs_status") == VCS_STATUS_MISSING:
        due_at = _parse_iso(st.get("vcs_next_probe_at"))
        return due_at is None or now >= due_at
    last_probe = _parse_iso(st.get("vcs_probe_at"))
    if last_probe is None:
        return True
    return (now - last_probe).total_seconds() >= backoff_seconds(st.get("vcs_fail_count") or 1)



def blocked(repo_key: str, *, now: Optional[datetime] = None) -> tuple[bool, dict]:
    st = state(repo_key)
    if not st or st.get("vcs_status") != VCS_STATUS_MISSING:
        return False, st
    due_at = _parse_iso(st.get("vcs_next_probe_at"))
    if due_at is None:
        return False, st
    if _now(now) >= due_at:
        return False, st
    return True, st


def allow_read(repo_key: str, *, now: Optional[datetime] = None) -> tuple[bool, dict]:
    st = state(repo_key)
    if not st or st.get("vcs_status") != VCS_STATUS_MISSING:
        return True, st
    due_at = _parse_iso(st.get("vcs_next_probe_at"))
    if due_at is None:
        return True, st
    _now_dt = _now(now)
    if _now_dt < due_at:
        return False, st
    rk = to_repo_key(repo_key)
    lease_until = _now_dt + timedelta(seconds=PROBE_LEASE_SECONDS)
    with _CACHE_LOCK:
        existing = _PROBE_LEASES.get(rk)
        if existing is not None and time.monotonic() < existing:
            return False, st
        _PROBE_LEASES[rk] = time.monotonic() + PROBE_LEASE_SECONDS
    try:
        _update_state(rk, {"vcs_next_probe_at": _iso(lease_until)})
    except Exception as exc:  # noqa: BLE001 - 占位写失败只退回进程内单飞
        log.debug(f"issue_poll_breaker: probe lease not persisted {rk}: {exc}")
    log.info(f"issue_poll_breaker: repo {rk} released for one probe attempt "
             f"(previous next_probe_at={_iso(due_at)})")
    st = dict(st)
    st.update({"vcs_next_probe_at": _iso(lease_until)})
    return True, st


def _throttle_note(rk: str, now_dt: datetime) -> bool:
    with _CACHE_LOCK:
        _last = _LAST_NOTE_AT.get(rk)
        if _last is not None and (now_dt - _last).total_seconds() < NOTE_MIN_INTERVAL_SECONDS:
            return True
        _LAST_NOTE_AT[rk] = now_dt
        return False


def note_caller_error(repo_key: str, status_code: Any, *,
                      operation: str = "", now: Optional[datetime] = None) -> dict:
    rk = to_repo_key(repo_key)
    if not rk or not is_permanent_status(status_code):
        return state(rk)
    _msg = (f"issue_poll_breaker: caller-scoped permanent failure {rk} "
            f"(status={status_code} on {operation or 'read'}); "
            f"repo ledger untouched (credential/request error, not repo absence)")
    _dec = _caller_log_deduper().note(f"{rk}:{status_code}:{operation or 'read'}")
    if _dec.emit_full:
        log.info(_msg + (f" (deduped folded={_dec.folded})" if _dec.folded else ""))
    else:
        log.debug(_msg + f" (windowed folded={_dec.folded})")
    return state(rk)


def note_permanent_failure(repo_key: str, status_code: Any, *,
                           operation: str = "", now: Optional[datetime] = None,
                           credential: str = CREDENTIAL_REPO) -> dict:
    rk = to_repo_key(repo_key)
    if not rk or not is_permanent_status(status_code):
        return state(rk)
    if credential != CREDENTIAL_REPO or not is_repo_absence_status(status_code):
        return note_caller_error(rk, status_code, operation=operation, now=now)
    _now_dt = _now(now)
    if _throttle_note(rk, _now_dt):
        return state(rk)
    st = state(rk, fresh=True)
    fail_count = int(st.get("vcs_fail_count") or 0) + 1
    fields: dict[str, Any] = {
        "vcs_last_error_code": str(status_code),
        "vcs_last_error_at": _iso(_now_dt),
        "vcs_fail_count": fail_count,
    }
    if _probe_due(st, _now_dt):
        result = probe_repo(rk)
        fields["vcs_probe_result"] = result
        fields["vcs_probe_at"] = _iso(_now_dt)
        if result == "missing":
            fields["vcs_status"] = VCS_STATUS_MISSING
            fields["vcs_missing_since"] = st.get("vcs_missing_since") or _iso(_now_dt)
            fields["vcs_next_probe_at"] = _iso(
                _now_dt + timedelta(seconds=backoff_seconds(fail_count)))
            log.warning(
                f"issue_poll_breaker: repo {rk} marked {VCS_STATUS_MISSING} "
                f"(upstream {status_code} on {operation or 'issue read'}, "
                f"probe=missing, fail_count={fail_count}, "
                f"next_probe={fields['vcs_next_probe_at']}); per-issue VCS reads "
                f"are short-circuited until then")
        elif result == "exists":
            fields["vcs_status"] = VCS_STATUS_OK
            fields["vcs_missing_since"] = ""
            fields["vcs_next_probe_at"] = ""
        else:
            if st.get("vcs_status") == VCS_STATUS_MISSING:
                fields["vcs_status"] = VCS_STATUS_MISSING
                fields["vcs_missing_since"] = st.get("vcs_missing_since") or _iso(_now_dt)
                fields["vcs_next_probe_at"] = _iso(
                    _now_dt + timedelta(seconds=backoff_seconds(fail_count)))
                log.info(f"issue_poll_breaker: repo {rk} probe=unknown during "
                         f"{VCS_STATUS_MISSING}, fuse kept, next_probe="
                         f"{fields['vcs_next_probe_at']}")
            else:
                fields["vcs_status"] = VCS_STATUS_OK
                fields["vcs_next_probe_at"] = ""
    return _update_state(rk, fields)


def _state_is_dirty(st: dict) -> bool:
    return bool(st.get("vcs_status") == VCS_STATUS_MISSING
                or int(st.get("vcs_fail_count") or 0)
                or st.get("vcs_last_error_code")
                or st.get("vcs_next_probe_at"))


def note_recovery(repo_key: str, *, operation: str = "",
                  now: Optional[datetime] = None) -> bool:
    rk = to_repo_key(repo_key)
    if not rk:
        return False
    st = state(rk)
    if not st or not _state_is_dirty(st):
        return False
    st = state(rk, fresh=True)
    if not st or not _state_is_dirty(st):
        return False
    was_missing = st.get("vcs_status") == VCS_STATUS_MISSING
    _update_state(rk, {
        "vcs_status": VCS_STATUS_OK,
        "vcs_missing_since": "",
        "vcs_last_error_code": "",
        "vcs_next_probe_at": "",
        "vcs_fail_count": 0,
    })
    with _CACHE_LOCK:
        _PROBE_LEASES.pop(rk, None)
    if was_missing:
        log.info(f"issue_poll_breaker: repo {rk} recovered (operation={operation or 'read'}), "
                 f"{VCS_STATUS_MISSING} cleared; subscription reads resumed")
    return was_missing


def drop_cache(repo_key: str) -> None:
    rk = to_repo_key(repo_key)
    if not rk:
        return
    with _CACHE_LOCK:
        _STATE_CACHE.pop(rk, None)
        _LAST_NOTE_AT.pop(rk, None)
        _PROBE_LEASES.pop(rk, None)


def reset(repo_key: str, *, reason: str = "ops_reset",
          now: Optional[datetime] = None) -> dict:
    rk = to_repo_key(repo_key)
    if not rk:
        return {}
    with _CACHE_LOCK:
        _LAST_NOTE_AT.pop(rk, None)
        _PROBE_LEASES.pop(rk, None)
    _update_state(rk, {
        "vcs_status": VCS_STATUS_OK,
        "vcs_missing_since": "",
        "vcs_last_error_code": "",
        "vcs_last_error_at": "",
        "vcs_probe_result": "",
        "vcs_probe_at": "",
        "vcs_next_probe_at": "",
        "vcs_fail_count": 0,
    })
    log.info(f"issue_poll_breaker: repo {rk} breaker reset (reason={reason})")
    return state(rk, fresh=True)