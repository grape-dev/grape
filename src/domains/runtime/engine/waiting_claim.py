from __future__ import annotations

import contextlib
import os
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.domains.runtime.engine.queue_timeline import (
    PHASE_CLAIMED_NO_SESSION,
    PHASE_SERIAL_SESSION,
    PHASE_WAITING_CLAIM,
    DEFAULT_NO_SESSION_TIMEOUT_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS as DEFAULT_TIMEOUT_SECONDS,
    classify_waiting_phase,
    queue_baseline_epoch,
)

DEFAULT_MIN_AGE_SECONDS = 120

DEFAULT_SWEEP_LIMIT = 200

DEFAULT_IDLE_THRESHOLD_SECONDS = 900

TRIAGE_LIMIT_DEFAULT = 100
TRIAGE_LIMIT_MAX = 500

REPO_KEYS_CAP = 200

SIGNAL_MARKER = "waiting_claim_signal_at="
SERIAL_MARKER = "waiting_serialized_session="

UNMARKED_ROWS_COND = (
    "INSTR(COALESCE(errors,''), '" + SIGNAL_MARKER + "') = 0"
    " AND INSTR(COALESCE(errors,''), '" + SERIAL_MARKER + "') = 0"
)
_MAX_ERRORS_TEXT = 8000


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except Exception:
        return default
    return value if value > 0 else default


def sweep_enabled() -> bool:
    return _env_flag("WAITING_CLAIM_SWEEP", True)


def sweep_limit() -> int:
    return _env_int("WAITING_CLAIM_SWEEP_LIMIT", DEFAULT_SWEEP_LIMIT)


def fail_enabled() -> bool:
    return _env_flag("WAITING_CLAIM_FAIL_ENABLED", False)


def thresholds() -> tuple[int, int, int]:
    return (
        _env_int("WAITING_CLAIM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        _env_int("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS",
                 DEFAULT_NO_SESSION_TIMEOUT_SECONDS),
        _env_int("WAITING_CLAIM_MIN_AGE_SECONDS", DEFAULT_MIN_AGE_SECONDS),
    )


def idle_threshold_seconds() -> int:
    return _env_int("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS",
                    DEFAULT_IDLE_THRESHOLD_SECONDS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_diag(errors_text: str, note: str) -> str:
    from src.domains.runtime.engine.queue_starve import append_diag
    return append_diag(errors_text, note)


@contextlib.contextmanager
def _default_cursor_factory():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _commit_cursor_scope(cursor, commit=None) -> None:
    from src.domains.runtime.engine.queue_starve import _commit_cursor_scope as _commit
    _commit(cursor, commit)


def _has_column(cursor, table: str, column: str) -> bool:
    try:
        cursor.execute(f"SELECT {column} FROM {table} WHERE 1=0")
        return True
    except Exception:
        return False


def serial_holder(cursor, task_id: str) -> str | None:
    from src.domains.runtime.engine.service import _session_serial_holder
    return _session_serial_holder(cursor, task_id)


def _mark_serial(cursor, task_id: str, holder: str, commit=None) -> bool:
    _now = _now_iso()
    try:
        row = cursor.execute(
            "SELECT errors FROM agent_tasks WHERE id=? AND status IN ('queued','dispatched')",
            (task_id,)).fetchone()
    except Exception as e:
        log.warning(f"waiting_claim: serial-mark read failed for {task_id}: {e}")
        return False
    if not row:
        return False
    errors = row[0] or ""
    _note = (f"{SERIAL_MARKER}{holder}（同会话已有 dispatched/running 兄弟占槽，"
             f"排队/等待合法，兄弟终态后重新计时；Issue #4471/#3635）")
    new = _append_diag(errors, _note)
    try:
        cursor.execute(
            "UPDATE agent_tasks SET errors=? WHERE id=? AND status IN ('queued','dispatched')",
            (new[:_MAX_ERRORS_TEXT], task_id))
        if cursor.rowcount <= 0:
            return False
        _refresh_serial_baseline(cursor, task_id, _now, commit=None)
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:
        log.warning(f"waiting_claim: serial mark failed for {task_id}: {e}")
        return False


def _refresh_serial_baseline(cursor, task_id: str, now_iso: str, commit=None) -> bool:
    try:
        cursor.execute(
            "UPDATE agent_tasks SET serial_wait_since=? WHERE id=? AND status='queued'",
            (now_iso, task_id))
        if cursor.rowcount <= 0:
            return False
        if commit is not None:
            _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:
        log.debug(f"waiting_claim: serial baseline refresh skipped for {task_id}: {e}")
        return False


def _record_metric(phase: str, agent_type: str, repo_key: str) -> None:
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_waiting_claim(phase, agent_type, repo_key)
    except Exception as e:
        log.debug(f"waiting_claim: metric record skipped: {e}")


def signal_text(*, phase: str, waited_seconds: int, timeout_seconds: int,
                runtime_id: int, task_id: str) -> str:
    if phase == PHASE_CLAIMED_NO_SESSION:
        human = (f"任务已认领但 {waited_seconds}s 仍未建立执行会话"
                 f"（阈值 {timeout_seconds}s，引擎 id={runtime_id}）")
    else:
        human = (f"任务派发后 {waited_seconds}s 仍未被任何引擎认领"
                 f"（阈值 {timeout_seconds}s，绑定引擎 id={runtime_id or '-'}）")
    return (f"{human}：排队/认领段存在超时盲区，已产出等待信号"
            f"（phase={phase} waited_seconds={waited_seconds} "
            f"timeout_seconds={timeout_seconds} runtime_id={runtime_id} task={task_id}，"
            f"Issue #4471）")


def _converge_waiting_task(cursor, *, task_id: str, text: str, diag: str,
                          commit=None) -> bool:
    _now = _now_iso()
    try:
        row = cursor.execute("SELECT errors, event_seq FROM agent_tasks WHERE id=?",
                             (task_id,)).fetchone()
    except Exception:
        row = None
    errors = (row[0] or "") if row else ""
    event_seq = row[1] if row else 0
    new_errors = _append_diag(errors, diag)
    try:
        cursor.execute(
            "UPDATE agent_tasks SET status='failed', result_text=?, errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status IN ('queued','dispatched')",
            (text, new_errors[:_MAX_ERRORS_TEXT], _now, task_id))
        if cursor.rowcount <= 0:
            return False
        if event_seq:
            try:
                from src.domains.runtime.engine.service import _cascade_event_terminal
                _cascade_event_terminal(
                    cursor, event_seq, "failed", exit_code=1,
                    task_status="failed", task_result_text=text, task_id=task_id)
            except Exception as _ce:
                log.warning(f"waiting_claim: cascade event {event_seq} for {task_id} "
                            f"failed: {_ce}")
        _commit_cursor_scope(cursor, commit)
        log.warning(f"waiting_claim: task {task_id} -> failed: {text}")
        return True
    except Exception as e:
        log.warning(f"waiting_claim: converge task {task_id} failed: {e}")
        return False


def probe_waiting_claim(cursor, *, task_id: str, status: str, created_at: str,
                        serial_wait_since: str = "", started_at: str = "",
                        runtime_session_id: str = "",
                        runtime_id: int = 0, now: float | None = None,
                        timeout_seconds: int | None = None,
                        no_session_timeout_seconds: int | None = None) -> dict:
    _t, _ns, _ = thresholds()
    _t = _t if timeout_seconds is None else int(timeout_seconds)
    _ns = _ns if no_session_timeout_seconds is None else int(no_session_timeout_seconds)
    _now = time.time() if now is None else float(now)
    baseline = queue_baseline_epoch(created_at, serial_wait_since)
    waited = None if baseline is None else int(round(max(0.0, _now - baseline)))
    holder = serial_holder(cursor, task_id)
    if holder is None:
        return {
            "task_id": task_id,
            "phase": None,
            "waited_seconds": waited,
            "serial_holder": None,
            "breached": False,
            "threshold_seconds": None,
        }
    phase, breached = classify_waiting_phase(
        status=status, task_started_at=started_at,
        runtime_session_id=runtime_session_id, waited_seconds=waited,
        wait_timeout_seconds=_t, no_session_timeout_seconds=_ns,
        serialized=bool(holder))
    return {
        "task_id": task_id,
        "phase": phase,
        "waited_seconds": waited,
        "serial_holder": holder,
        "breached": breached,
        "threshold_seconds": (_ns if phase == PHASE_CLAIMED_NO_SESSION else _t),
    }


def sweep_waiting_claim_once(*, cursor_factory=None, commit=None,
                             task_ids: list[str] | None = None,
                             now: float | None = None,
                             timeout_seconds: int | None = None,
                             no_session_timeout_seconds: int | None = None,
                             min_age_seconds: int | None = None,
                             fail_enabled_override: bool | None = None) -> int:
    if not sweep_enabled():
        return 0
    _t, _ns, _min_age = thresholds()
    _t = _t if timeout_seconds is None else int(timeout_seconds)
    _ns = _ns if no_session_timeout_seconds is None else int(no_session_timeout_seconds)
    _min_age = _min_age if min_age_seconds is None else int(min_age_seconds)
    _do_fail = fail_enabled() if fail_enabled_override is None else bool(fail_enabled_override)
    _now = time.time() if now is None else float(now)
    factory = cursor_factory or _default_cursor_factory
    ids = [str(i) for i in (task_ids or []) if str(i or "").strip()]
    signals = 0
    try:
        with factory() as c:
            cols = _has_column(c, "agent_tasks", "serial_wait_since")
            serial_sel = "serial_wait_since" if cols else "''"
            sql = ("SELECT id, status, created_at, " + serial_sel + ", started_at, "
                   "runtime_session_id, agent_type, repo_key, "
                   "runtime_id, event_seq, errors FROM agent_tasks "
                   "WHERE status IN ('queued','dispatched') "
                   "AND (started_at IS NULL OR started_at='') "
                   "AND (" + UNMARKED_ROWS_COND + ") ")
            params: tuple = ()
            if ids:
                sql += f" AND id IN ({','.join('?' * len(ids))})"
                params = tuple(ids)
            sql += " ORDER BY created_at LIMIT " + str(sweep_limit())
            try:
                rows = c.execute(sql, params).fetchall()
            except Exception as e:
                log.warning(f"waiting_claim: scan failed: {e}")
                return 0
            for (tid, status, created_at, serial_wait_since, started_at,
                 runtime_session_id, agent_type, repo_key,
                 runtime_id, event_seq, errors) in (rows or []):
                baseline = queue_baseline_epoch(created_at, serial_wait_since)
                if baseline is None:
                    continue
                waited = int(round(max(0.0, _now - baseline)))
                if waited < _min_age:
                    continue
                holder = serial_holder(c, tid)
                if holder is None:
                    continue
                phase, breached = classify_waiting_phase(
                    status=status, task_started_at=started_at,
                    runtime_session_id=runtime_session_id, waited_seconds=waited,
                    wait_timeout_seconds=_t, no_session_timeout_seconds=_ns,
                    serialized=bool(holder))
                if phase == PHASE_SERIAL_SESSION:
                    _mark_serial(c, tid, holder, commit=commit)
                    continue
                if not breached or phase not in (PHASE_WAITING_CLAIM, PHASE_CLAIMED_NO_SESSION):
                    continue
                _thr = _ns if phase == PHASE_CLAIMED_NO_SESSION else _t
                text = signal_text(phase=phase, waited_seconds=waited,
                                   timeout_seconds=_thr,
                                   runtime_id=int(runtime_id or 0), task_id=tid)
                _note = (f"{SIGNAL_MARKER}{phase} at={_now_iso()} "
                         f"waited_seconds={waited} timeout_seconds={_thr} "
                         f"runtime_id={int(runtime_id or 0)}（Issue #4471 {phase}）")
                log.warning(f"waiting_claim: repo_key={repo_key or '-'} "
                            f"agent_type={agent_type or '-'} task={tid} {_note}")
                if _do_fail:
                    if _converge_waiting_task(c, task_id=tid, text=text,
                                              diag=_note, commit=commit):
                        _record_metric(phase, agent_type or "", repo_key or "")
                        signals += 1
                    continue
                new_errors = _append_diag(errors or "", _note)
                try:
                    c.execute(
                        "UPDATE agent_tasks SET errors=? WHERE id=? "
                        "AND status IN ('queued','dispatched')",
                        (new_errors[:_MAX_ERRORS_TEXT], tid))
                    if c.rowcount <= 0:
                        continue
                    _commit_cursor_scope(c, commit)
                    _record_metric(phase, agent_type or "", repo_key or "")
                    signals += 1
                except Exception as e:
                    log.warning(f"waiting_claim: signal marker write failed for {tid}: {e}")
    except Exception as e:
        log.warning(f"waiting_claim: sweep failed: {e}")
    return signals
