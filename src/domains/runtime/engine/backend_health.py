from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.log_dedupe import WindowDeduper
from src.kernel.owner_db import owner_db
from src.domains.runtime.engine.backend_capability import (
    BLOCKING_STATUSES,
    STATUS_AVAILABLE,
    STATUS_DEGRADED,
    STATUS_UNKNOWN,
    STATUS_UNAVAILABLE,
    canonical_engine_type,
    is_cli_missing_reason,
)
from src.domains.runtime.engine.health_scorer import (
    MAX_CONSECUTIVE_FAILURES as _HEALTH_MAX_CONSECUTIVE_FAILURES)

CIRCUIT_COOLDOWN_SECONDS = max(1, int(os.environ.get("RUNTIME_BACKEND_CIRCUIT_SECONDS", "300")))
CIRCUIT_COOLDOWN_MAX_SECONDS = max(
    CIRCUIT_COOLDOWN_SECONDS, int(os.environ.get("RUNTIME_BACKEND_CIRCUIT_MAX_SECONDS", "3600")))
DEGRADED_COOLDOWN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_BACKEND_DEGRADED_SECONDS", "120")))
DEGRADED_COOLDOWN_MAX_SECONDS = max(
    DEGRADED_COOLDOWN_SECONDS,
    int(os.environ.get("RUNTIME_BACKEND_DEGRADED_MAX_SECONDS", "600")))
CAPACITY_COOLDOWN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_BACKEND_CAPACITY_SECONDS", "600")))
CAPACITY_COOLDOWN_MAX_SECONDS = max(
    CAPACITY_COOLDOWN_SECONDS,
    int(os.environ.get("RUNTIME_BACKEND_CAPACITY_MAX_SECONDS", "3600")))
CAPACITY_REASON_PREFIX = "capacity:"
TERMINAL_UNAVAILABLE_REOPEN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_BACKEND_TERMINAL_SECONDS", "3600")))
TERMINAL_REASON_CLASS = "cli_missing"
NO_SESSION_REASON_PREFIX = "no_session:"
NO_SESSION_COOLDOWN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_NO_SESSION_COOLDOWN_SECONDS", "120")))
NO_SESSION_COOLDOWN_MAX_SECONDS = max(
    NO_SESSION_COOLDOWN_SECONDS,
    int(os.environ.get("RUNTIME_NO_SESSION_COOLDOWN_MAX_SECONDS", "600")))
NO_SESSION_EVICT_THRESHOLD = int(_HEALTH_MAX_CONSECUTIVE_FAILURES)

PROBE_WARN_DEDUPE_SECONDS = max(
    1.0, float(os.environ.get("PROBE_WARN_DEDUPE_SECONDS", "1800")))
_PROBE_WARN_DEDUPER = WindowDeduper(PROBE_WARN_DEDUPE_SECONDS)
_PROBE_REASON_LOCK = threading.Lock()
_PROBE_REASON_COUNTS: dict[str, int] = {}
_PROBE_REASON_SUPPRESSED = 0

_EIO_TOKEN_RE = re.compile(r"(^|[^a-z0-9])eio([^a-z0-9]|$)")


def _host_id() -> str:
    try:
        return (socket.gethostname() or "").strip() or "unknown"
    except Exception:
        return "unknown"


def _mask_credential(credential_uid: str) -> str:
    uid = str(credential_uid or "").strip()
    if not uid:
        return ""
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:8]
    return f"{uid[:8]}:{digest}"


def _runtime_locator(c, runtime_id: int) -> dict:
    out = {"host_name": "", "instance_name": "", "credential": ""}
    host = ""
    cid = 0
    try:
        row = c.execute(
            "SELECT host_name, credential_id FROM agent_runtimes WHERE id=?",
            (runtime_id,)).fetchone()
        if row:
            host = row[0] or ""
            cid = row[1] or 0
    except Exception:
        pass
    out["host_name"] = host or _host_id()
    cred_uid = ""
    try:
        row = c.execute(
            "SELECT credential_uid FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
        cred_uid = (row[0] if row else "") or ""
    except Exception:
        pass
    out["credential"] = _mask_credential(cred_uid)
    try:
        row = c.execute(
            "SELECT device_name, instance_key FROM grape_t_worker_instances "
            "WHERE credential_uid=? "
            "ORDER BY last_seen_at DESC LIMIT 1", (cred_uid,)).fetchone()
        if row:
            out["instance_name"] = (row[0] or "").strip() or (row[1] or "")
    except Exception:
        pass
    return out


def audit_lifecycle(c, runtime_id: int, runtime_name: str, kind: str, detail: dict) -> None:
    _audit(c, runtime_id, runtime_name, kind, detail)


def classify_probe_failure_reason(reason: str) -> str:
    text = str(reason or "").strip().lower()
    if not text:
        return "other"
    if is_cli_missing_reason(text):
        return TERMINAL_REASON_CLASS
    if ("no space left" in text or "enospc" in text
            or "errno 28" in text or "没有空间" in text):
        return "enospc"
    if ("disk quota" in text or "edquot" in text or "errno 122" in text):
        return "edquot"
    if ("disk i/o error" in text or "input/output error" in text
            or "errno 5 " in text or "errno 5:" in text
            or _EIO_TOKEN_RE.search(text)):
        return "disk_io_error"
    return "other"


def probe_failure_metrics_snapshot() -> dict:
    with _PROBE_REASON_LOCK:
        counts = dict(_PROBE_REASON_COUNTS)
        suppressed = int(_PROBE_REASON_SUPPRESSED)
    counts["suppressed"] = suppressed
    return {"probe_failure_reason_counts": json.dumps(counts, ensure_ascii=False, sort_keys=True)}


def _record_probe_observation(reason_class: str, host: str = "") -> None:
    try:
        from src.domains.insight.observability import record_engine_probe_failure
        record_engine_probe_failure(reason=reason_class, host=host)
    except Exception:
        pass
    with _PROBE_REASON_LOCK:
        _PROBE_REASON_COUNTS[reason_class] = _PROBE_REASON_COUNTS.get(reason_class, 0) + 1


def _emit_probe_warning(level: str, event: str, runtime_id: int, engine: str,
                        reason: str, tail: str, locator: dict | None = None,
                        counted: bool = False, host: str = "") -> bool:
    global _PROBE_REASON_SUPPRESSED
    reason_class = classify_probe_failure_reason(reason)
    _loc = locator or {}
    _host = (str(host or "").strip() or str(_loc.get("host_name", "") or "").strip()
             or _host_id())
    key = f"{_host}|{engine or '-'}|{reason_class}"
    if not counted:
        _record_probe_observation(reason_class, _host)
    decision = _PROBE_WARN_DEDUPER.note(key)
    if not decision.emit_full:
        with _PROBE_REASON_LOCK:
            _PROBE_REASON_SUPPRESSED += 1
        log.info(
            f"{event}_SUPPRESSED: runtime_id={runtime_id} engine={engine} "
            f"reason_class={reason_class} folded={decision.folded} "
            f"metric=grape_engine_probe_failure_total{{reason={reason_class}}}")
        return False
    if decision.folded:
        log.warning(
            f"{event}_FOLDED: {decision.folded} duplicate probe failure(s) suppressed "
            f"in prior window (engine={engine} reason_class={reason_class})")
    getattr(log, level)(
        f"{event}: runtime_id={runtime_id} engine={engine} {tail} "
        f"host_name={_loc.get('host_name', '') or _host} "
        f"instance_name={_loc.get('instance_name', '')} "
        f"credential={_loc.get('credential', '')} "
        f"reason_class={reason_class} "
        f"metric=grape_engine_probe_failure_total{{reason={reason_class}}}")
    return True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ts(value: str) -> float | None:
    from src.domains.runtime.engine.health import parse_dt
    return parse_dt(value)


def _audit(c, runtime_id: int, runtime_name: str, kind: str, detail: dict) -> None:
    try:
        c.execute(
            "INSERT INTO grape_t_engine_lifecycle_audit "
            "(runtime_id, runtime_name, kind, scene_row_id, node_tag, detail, created_at) "
            "VALUES (?,?,?,0,'',?,?)",
            (runtime_id, runtime_name or "", kind,
             json.dumps(detail, ensure_ascii=False), _now_iso()))
    except Exception as e:
        log.debug(f"backend lifecycle audit insert failed (runtime={runtime_id}, kind={kind}): {e}")


def _runtime_row(c, runtime_id: int):
    try:
        return c.execute(
            "SELECT name, backend_status, backend_reason, backend_checked_at, "
            "circuit_open_until, circuit_fail_count, circuit_half_open, healthy, host_name "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception:
        try:
            row = c.execute(
                "SELECT name, backend_status, backend_reason, backend_checked_at, "
                "circuit_open_until, circuit_fail_count, circuit_half_open, healthy "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
            return tuple(row) + ("",) if row else None
        except Exception:
            return None


def _cooldown_seconds(fail_count: int) -> int:
    n = max(1, int(fail_count or 1))
    return min(CIRCUIT_COOLDOWN_SECONDS * (2 ** (n - 1)), CIRCUIT_COOLDOWN_MAX_SECONDS)


def _degraded_cooldown_seconds(strikes: int) -> int:
    n = max(1, int(strikes or 1))
    return min(DEGRADED_COOLDOWN_SECONDS * (2 ** (n - 1)), DEGRADED_COOLDOWN_MAX_SECONDS)


def is_capacity_reason(reason: str) -> bool:
    return str(reason or "").strip().lower().startswith(CAPACITY_REASON_PREFIX)


def is_no_session_reason(reason: str) -> bool:
    return str(reason or "").strip().lower().startswith(NO_SESSION_REASON_PREFIX)


def _no_session_cooldown_seconds(fail_count: int) -> int:
    n = max(1, int(fail_count or 1))
    return min(NO_SESSION_COOLDOWN_SECONDS * (2 ** (n - 1)), NO_SESSION_COOLDOWN_MAX_SECONDS)


def _capacity_cooldown_seconds(fail_count: int) -> int:
    n = max(1, int(fail_count or 1))
    return min(CAPACITY_COOLDOWN_SECONDS * (2 ** (n - 1)), CAPACITY_COOLDOWN_MAX_SECONDS)


def observe_capability(c, runtime_id: int, status: str, reason: str = "",
                       checked_at: str = "") -> dict:
    status = (status or "").strip().lower()
    if status not in (STATUS_AVAILABLE, STATUS_DEGRADED, STATUS_UNAVAILABLE, STATUS_UNKNOWN):
        return {}
    row = _runtime_row(c, runtime_id)
    if not row:
        return {}
    name, prev_status, prev_reason, _prev_checked, until, fail_count, half, healthy, host_name = row
    checked_at = checked_at or _now_iso()
    prev_status = (prev_status or "").strip().lower()
    try:
        if status == STATUS_AVAILABLE:
            c.execute(
                "UPDATE agent_runtimes SET backend_status=?, backend_reason='', "
                "backend_checked_at=?, circuit_open_until='', circuit_fail_count=0, "
                "circuit_half_open=0 WHERE id=?",
                (STATUS_AVAILABLE, checked_at, runtime_id))
            if prev_status in BLOCKING_STATUSES:
                log.info(f"ENGINE_BACKEND_RECOVERED: runtime_id={runtime_id} engine={name} "
                         f"prev_status={prev_status} (probe ok, circuit cleared)")
                _audit(c, runtime_id, name, "backend_recovered",
                       {"prev_status": prev_status})
        elif status == STATUS_UNAVAILABLE:
            _reason_class = classify_probe_failure_reason(reason)
            _terminal = _reason_class == TERMINAL_REASON_CLASS
            _obs_host = str(host_name or "").strip() or _host_id()
            _record_probe_observation(_reason_class, _obs_host)
            _prev_reason_class = classify_probe_failure_reason(prev_reason)
            _entering_terminal = _terminal and (
                prev_status not in BLOCKING_STATUSES
                or _prev_reason_class != TERMINAL_REASON_CLASS)
            _now = datetime.now(timezone.utc)
            _until_ts = _ts(until) if until else None
            need_open = ((prev_status not in BLOCKING_STATUSES) or (not until)
                         or (_until_ts is not None and _until_ts <= _now.timestamp())
                         or _entering_terminal)
            if need_open:
                _window = (TERMINAL_UNAVAILABLE_REOPEN_SECONDS if _terminal
                           else CIRCUIT_COOLDOWN_SECONDS)
                _until = (_now + timedelta(seconds=_window)).isoformat()
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=?, healthy=0, circuit_open_until=?, "
                    "circuit_half_open=0 WHERE id=?",
                    (status, reason, checked_at, _until, runtime_id))
                if (not _terminal) or _entering_terminal:
                    _locator = _runtime_locator(c, runtime_id)
                    _emit_probe_warning(
                        "warning", "ENGINE_BACKEND_UNAVAILABLE", runtime_id, name, reason,
                        f"status={status} reason={str(reason)[:240]} terminal={_terminal} "
                        f"window={_window}s "
                        f"circuit_open_until={_until} (excluded from claiming)",
                        locator=_locator, counted=True, host=host_name)
                    _audit(c, runtime_id, name,
                           "backend_unavailable_terminal" if _terminal else "backend_unavailable",
                           {"status": status, "reason": str(reason)[:500],
                            "terminal": _terminal, "window_seconds": _window,
                            "circuit_open_until": _until, **_locator})
            else:
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=?, healthy=0 WHERE id=?",
                    (status, reason, checked_at, runtime_id))
        elif status == STATUS_DEGRADED:
            _reason_class = classify_probe_failure_reason(reason)
            _obs_host = str(host_name or "").strip() or _host_id()
            _record_probe_observation(_reason_class, _obs_host)
            _now = datetime.now(timezone.utc)
            _until_ts = _ts(until) if until else None
            _active = _until_ts is not None and _until_ts > _now.timestamp()
            if not _active:
                _strikes = int(fail_count or 0) + 1
                _cooldown = _degraded_cooldown_seconds(_strikes)
                _until = (_now + timedelta(seconds=_cooldown)).isoformat()
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=?, circuit_open_until=?, circuit_fail_count=?, "
                    "circuit_half_open=0 WHERE id=?",
                    (status, reason, checked_at, _until, _strikes, runtime_id))
                _locator = _runtime_locator(c, runtime_id)
                _emit_probe_warning(
                    "warning", "ENGINE_BACKEND_DEGRADED", runtime_id, name, reason,
                    f"reason={str(reason)[:240]} strikes={_strikes} cooldown={_cooldown}s "
                    f"circuit_open_until={_until} (excluded from claiming until cooldown ends)",
                    locator=_locator, counted=True, host=host_name)
                _audit(c, runtime_id, name, "backend_degraded",
                       {"reason": str(reason)[:500], "strikes": _strikes,
                        "reason_class": _reason_class,
                        "cooldown_seconds": _cooldown, "circuit_open_until": _until,
                        **_locator})
            else:
                _write_status = prev_status if prev_status in BLOCKING_STATUSES else status
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=? WHERE id=?",
                    (_write_status, reason, checked_at, runtime_id))
        else:
            c.execute(
                "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                "backend_checked_at=? WHERE id=?",
                (STATUS_UNKNOWN, reason, checked_at, runtime_id))
    except Exception as e:
        log.warning(f"observe_capability failed (runtime={runtime_id}, status={status}): {e}")
        return {}
    return {"runtime_id": runtime_id, "status": status, "prev_status": prev_status,
            "healthy": healthy, "circuit_open_until": until}


def _open_circuit_in_tx(c, runtime_id: int, reason: str = "") -> dict:
    row = _runtime_row(c, runtime_id)
    if not row:
        return {}
    name, _prev_status, _prev_reason, _prev_checked, _until, fail_count, _half, _healthy, _host_name = row
    fail_count = int(fail_count or 0) + 1
    if is_capacity_reason(reason):
        cooldown = _capacity_cooldown_seconds(fail_count)
    elif is_no_session_reason(reason):
        cooldown = _no_session_cooldown_seconds(fail_count)
    else:
        cooldown = _cooldown_seconds(fail_count)
    until = (datetime.now(timezone.utc) + timedelta(seconds=cooldown)).isoformat()
    checked_at = _now_iso()
    c.execute(
        "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, backend_checked_at=?, "
        "healthy=0, circuit_open_until=?, circuit_fail_count=?, circuit_half_open=0 WHERE id=?",
        (STATUS_UNAVAILABLE, reason, checked_at, until, fail_count, runtime_id))
    _kind = "no_session_blacklist" if is_no_session_reason(reason) else "backend_circuit_open"
    log.warning(
        f"ENGINE_{_kind.upper()}: runtime_id={runtime_id} engine={name} "
        f"reason={str(reason)[:240]} fail_count={fail_count} cooldown={cooldown}s "
        f"circuit_open_until={until}")
    _audit(c, runtime_id, name, _kind,
           {"reason": str(reason)[:500], "fail_count": fail_count,
            "cooldown_seconds": cooldown, "circuit_open_until": until})
    return {"runtime_id": runtime_id, "fail_count": fail_count,
            "cooldown_seconds": cooldown, "circuit_open_until": until}


def note_no_session_blacklist(cursor, runtime_id: int, detail: str = "") -> dict:
    if not runtime_id or int(runtime_id) <= 0:
        return {}
    return _open_circuit_in_tx(cursor, int(runtime_id),
                               f"{NO_SESSION_REASON_PREFIX}{str(detail or '')[:240]}")


def should_evict_no_session(fail_count) -> bool:
    try:
        return int(fail_count or 0) >= NO_SESSION_EVICT_THRESHOLD
    except (TypeError, ValueError):
        return False


def reap_expired_no_session_blacklist(cursor, now: float | None = None) -> int:
    _now = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    try:
        cursor.execute(
            "SELECT id, circuit_open_until FROM agent_runtimes "
            "WHERE backend_reason LIKE ? AND COALESCE(circuit_open_until,'')!=''",
            (NO_SESSION_REASON_PREFIX + "%",))
        rows = cursor.fetchall() or []
    except Exception as e:
        log.debug(f"reap_expired_no_session_blacklist scan failed: {e}")
        return 0
    cleared = 0
    for rid, until in rows:
        until_ts = _ts(until)
        if until_ts is None or until_ts > _now:
            continue
        try:
            cursor.execute(
                "UPDATE agent_runtimes SET backend_status=?, backend_reason='', "
                "healthy=1, circuit_open_until='', circuit_fail_count=0, "
                "circuit_half_open=0 WHERE id=? AND backend_reason LIKE ?",
                (STATUS_AVAILABLE, rid, NO_SESSION_REASON_PREFIX + "%"))
            cleared += 1
            log.info(f"ENGINE_NO_SESSION_BLACKLIST_EXPIRED: runtime_id={rid} "
                     f"(blacklist window elapsed, healthy restored)")
        except Exception as e:
            log.debug(f"reap_expired_no_session_blacklist update rid={rid} failed: {e}")
    return cleared


def _db():
    return owner_db("runtime")


def _lock():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        return db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db_lock
    return db_lock


def note_backend_failure(runtime_id: int, reason: str = "") -> dict:
    with _lock():
        d = _db()
        c = d.cursor()
        try:
            out = _open_circuit_in_tx(c, runtime_id, reason)
            d.commit()
            return out
        except Exception as e:
            log.warning(f"note_backend_failure failed (runtime={runtime_id}): {e}")
            try:
                d.rollback()
            except Exception:
                pass
            return {}


def claim_eligible(status: str, until: str, half, now: float | None = None) -> bool:
    _now = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    _status = (status or "").strip().lower()
    if _status not in BLOCKING_STATUSES:
        return True
    if not until:
        return False
    until_ts = _ts(until)
    if until_ts is not None and until_ts > _now:
        return False
    return int(half or 0) == 0


def claim_allowed(runtime_id: int, now: float | None = None, cursor=None) -> bool:
    _now = datetime.now(timezone.utc).timestamp() if now is None else now
    try:
        if cursor is not None:
            row = _runtime_row(cursor, runtime_id)
        else:
            with _lock():
                row = _runtime_row(_db().cursor(), runtime_id)
    except Exception:
        return True
    if not row:
        return True
    _name, status, _reason, _checked, until, _fail_count, half, _healthy, _host_name = row
    if not claim_eligible(status, until, half, _now):
        return False
    try:
        from src.domains.runtime.engine import session_guard as _sg
        return _sg.session_claim_allowed(runtime_id, now=_now, cursor=cursor)
    except Exception:
        return True


def note_claim_started(c, runtime_id: int) -> None:
    row = _runtime_row(c, runtime_id)
    if not row:
        return
    name, status, reason, _checked, until, _fail_count, half, _healthy, _host_name = row
    status = (status or "").strip().lower()
    if status not in BLOCKING_STATUSES or not until:
        return
    until_ts = _ts(until)
    now_ts = datetime.now(timezone.utc).timestamp()
    if until_ts is not None and until_ts <= now_ts and int(half or 0) == 0:
        c.execute("UPDATE agent_runtimes SET circuit_half_open=1 WHERE id=?", (runtime_id,))
        log.info(f"ENGINE_BACKEND_HALF_OPEN: runtime_id={runtime_id} engine={name} "
                 f"reason={str(reason or '')[:200]}")
    try:
        from src.domains.runtime.engine import session_guard as _sg
        _sg.note_session_probe_started(c, runtime_id)
    except Exception as _se:
        log.debug(f"session half-open mark failed (runtime={runtime_id}): {_se}")


def note_claim_outcome(c, runtime_id: int, backend_failed: bool = False,
                       executed: bool = True) -> None:
    if backend_failed:
        _open_circuit_in_tx(c, runtime_id, "backend unavailable during task execution")
        return
    row = _runtime_row(c, runtime_id)
    if not row:
        return
    name, status, _reason, _checked, until, fail_count, _half, _healthy, _host_name = row
    status = (status or "").strip().lower()
    if not executed:
        if status in BLOCKING_STATUSES or until:
            _cooldown = _degraded_cooldown_seconds(int(fail_count or 1))
            _until = (datetime.now(timezone.utc)
                      + timedelta(seconds=_cooldown)).isoformat()
            c.execute(
                "UPDATE agent_runtimes SET circuit_half_open=0, circuit_open_until=? "
                "WHERE id=?", (_until, runtime_id))
            log.info(f"ENGINE_BACKEND_HOLD: runtime_id={runtime_id} engine={name} "
                     f"status={status or '-'} (no execution evidence, circuit kept)")
        return
    if status not in BLOCKING_STATUSES and not until:
        return
    c.execute(
        "UPDATE agent_runtimes SET backend_status=?, backend_reason='', healthy=1, "
        "circuit_open_until='', circuit_fail_count=0, circuit_half_open=0 WHERE id=?",
        (STATUS_AVAILABLE, runtime_id))
    log.info(f"ENGINE_BACKEND_RECOVERED: runtime_id={runtime_id} engine={name} "
             f"prev_status={status or '-'} (task executed successfully, circuit cleared)")
    _audit(c, runtime_id, name, "backend_recovered",
           {"prev_status": status, "trigger": "task_success"})


def note_task_success(runtime_id: int) -> None:
    if not runtime_id:
        return
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            note_claim_outcome(c, runtime_id, backend_failed=False)
            d.commit()
    except Exception as e:
        log.debug(f"note_task_success failed (runtime={runtime_id}): {e}")



_CROSS_ENGINE_SEEN: OrderedDict[str, float] = OrderedDict()
_CROSS_ENGINE_LOCK = threading.Lock()
_CROSS_ENGINE_TOTAL = 0
_CROSS_ENGINE_SUPPRESSED = 0
_CROSS_ENGINE_MAX_KEYS = 4096


def note_cross_engine(task_id: str, runtime_id: int, engine_name: str,
                      pointer_engine: str) -> bool:
    global _CROSS_ENGINE_TOTAL, _CROSS_ENGINE_SUPPRESSED
    et = canonical_engine_type(engine_name) or (engine_name or "").strip().lower()
    pt = canonical_engine_type(pointer_engine) or (pointer_engine or "").strip().lower()
    if not et or not pt or et == pt:
        return False
    with _CROSS_ENGINE_LOCK:
        if task_id in _CROSS_ENGINE_SEEN:
            _CROSS_ENGINE_SUPPRESSED += 1
            return False
        _CROSS_ENGINE_SEEN[task_id] = datetime.now(timezone.utc).timestamp()
        while len(_CROSS_ENGINE_SEEN) > _CROSS_ENGINE_MAX_KEYS:
            _CROSS_ENGINE_SEEN.popitem(last=False)
        _CROSS_ENGINE_TOTAL += 1
        total = _CROSS_ENGINE_TOTAL
    log.warning(
        f"CROSS_ENGINE_EXECUTION: task_id={task_id} runtime_id={runtime_id} "
        f"engine={et} pointer_engine={pt} runtime={engine_name or '-'} "
        f"pointer={pointer_engine or '-'} "
        f"metric=grape_cross_engine_execution_total value={total}")
    return True


def cross_engine_warning_count() -> int:
    with _CROSS_ENGINE_LOCK:
        return _CROSS_ENGINE_TOTAL


def reset_cross_engine_for_tests() -> None:
    global _CROSS_ENGINE_TOTAL, _CROSS_ENGINE_SUPPRESSED
    with _CROSS_ENGINE_LOCK:
        _CROSS_ENGINE_SEEN.clear()
        _CROSS_ENGINE_TOTAL = 0
        _CROSS_ENGINE_SUPPRESSED = 0


def reset_probe_warn_dedupe_for_tests() -> None:
    global _PROBE_REASON_SUPPRESSED
    _PROBE_WARN_DEDUPER.reset()
    with _PROBE_REASON_LOCK:
        _PROBE_REASON_COUNTS.clear()
        _PROBE_REASON_SUPPRESSED = 0