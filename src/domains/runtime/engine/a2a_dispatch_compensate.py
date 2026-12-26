from __future__ import annotations

import json
from datetime import datetime, timezone

from src.kernel.config import log

COMPENSATION_KEY = "_a2a_dispatch_compensation"
MAX_COMPENSATION_ATTEMPTS = 1

_A2A_COMPENSATION_ANCHOR = "_grape_runtime_a2a_dispatch_compensation_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception:
        pass
    return _counter


_a2a_compensation_total = None
try:
    _a2a_compensation_total = _obs_counter(
        _A2A_COMPENSATION_ANCHOR,
        "grape_runtime_a2a_dispatch_compensation_total",
        "a2a dispatch compensation outcomes (issue #6003): claimed/applied",
        ["outcome"])
except Exception as _e:
    _a2a_compensation_total = None
    log.warning(f"a2a dispatch compensation counter unavailable: "
                f"{type(_e).__name__}: {_e}")


def _metrics_compensation_inc(outcome: str) -> None:
    if _a2a_compensation_total is not None:
        try:
            _a2a_compensation_total.labels(outcome=outcome).inc()
        except Exception:
            pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_event(seq: int):
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (int(seq),)).fetchone()


def _update_marker(seq: int, patch: dict) -> dict:
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return {}
        try:
            payload = json.loads(row[0] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        marker = payload.get(COMPENSATION_KEY)
        if not isinstance(marker, dict):
            marker = {}
        marker.update(patch)
        payload[COMPENSATION_KEY] = marker
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), int(seq)))
        db.commit()
        return dict(marker)


def claim_dispatch_compensation(seq: int, idempotency_key: str = "") -> dict | None:
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return None
    if _seq <= 0:
        return None
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (_seq,)).fetchone()
        if not row:
            return None
        status = str(row[0] or "")
        if status in ("completed", "failed", "cancelled"):
            return None
        try:
            payload = json.loads(row[1] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if isinstance(payload.get(COMPENSATION_KEY), dict):
            return None
        marker = {
            "attempts": 1,
            "max_attempts": MAX_COMPENSATION_ATTEMPTS,
            "idempotency_key": str(idempotency_key or ""),
            "phase": "dispatch",
            "claimed_at": _now_iso(),
            "outcome": "pending",
        }
        payload[COMPENSATION_KEY] = marker
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), _seq))
        db.commit()
        _metrics_compensation_inc("claimed")
        log.info(f"A2A #6003: claimed dispatch compensation seq={_seq} "
                 f"idem={marker['idempotency_key'] or '-'}")
        return dict(marker)


def _merge_superseded_error(errors_raw, seq: int) -> str:
    from src.kernel.task_states import SUPERSEDED_ERROR_CODE
    try:
        parsed = json.loads(errors_raw) if errors_raw else []
    except (TypeError, ValueError):
        parsed = [str(errors_raw)] if errors_raw else []
    if not isinstance(parsed, list):
        parsed = [parsed]
    entry = {
        "error_code": SUPERSEDED_ERROR_CODE,
        "note": ("派发失败快照已由同事件兜底补偿接管；该行不再计为业务失败，"
                 "事件继续由兜底引擎执行"),
        "event_seq": int(seq),
    }
    if not any(isinstance(e, dict) and e.get("error_code") == SUPERSEDED_ERROR_CODE
               for e in parsed):
        parsed.append(entry)
    return json.dumps(parsed, ensure_ascii=False)


def reconcile_failed_snapshot(seq: int, outcome: str = "") -> int:
    if str(outcome or "").strip().lower() != "dispatched":
        return 0
    try:
        from src.kernel.owner_db import owner_db, owner_lock
        from src.kernel.task_states import SUPERSEDED_TASK_STATUS
        db = owner_db("runtime")
        lock = owner_lock("runtime")
        now = _now_iso()
        with lock:
            c = db.cursor()
            rows = c.execute(
                "SELECT id, errors FROM agent_tasks "
                "WHERE event_seq=? AND status='failed' "
                "AND COALESCE(result_text,'')=''",
                (int(seq),)).fetchall()
            for task_id, errors_raw in rows or []:
                c.execute(
                    "UPDATE agent_tasks SET status=?, exit_code=-1, completed_at=?, "
                    "result_text=?, errors=? WHERE id=? AND status='failed'",
                    (SUPERSEDED_TASK_STATUS, now,
                     "派发失败快照已由兜底补偿接管，事件继续执行",
                     _merge_superseded_error(errors_raw, seq), task_id))
            db.commit()
        if rows:
            log.info(f"A2A #6475: reconciled {len(rows)} failed snapshot(s) "
                     f"superseded by compensation seq={seq}")
        return len(rows or [])
    except Exception as e:
        log.warning(f"A2A #6475: reconcile failed snapshot failed seq={seq}: {e}")
        return 0


def record_compensation_outcome(seq: int, outcome: str, *,
                                status: str = "", error: str = "") -> dict:
    patch = {
        "outcome": str(outcome or ""),
        "finished_at": _now_iso(),
    }
    if status:
        patch["dispatch_status"] = str(status)
    if error:
        patch["error"] = str(error)[:500]
    _updated = _update_marker(seq, patch)
    if str(outcome or "").strip() == "dispatched":
        _metrics_compensation_inc("applied")
        reconcile_failed_snapshot(seq, outcome)
    return _updated


def compensation_marker(seq: int) -> dict:
    try:
        row = _load_event(int(seq or 0))
    except Exception:
        return {}
    if not row:
        return {}
    try:
        payload = json.loads(row[1] or "{}")
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    marker = payload.get(COMPENSATION_KEY)
    return dict(marker) if isinstance(marker, dict) else {}


def manual_redispatch_hint(seq: int) -> str:
    return (f"POST /api/events/{int(seq or 0)}/redispatch "
            f"(operation_id=events_redispatch)")


_CANCEL_STATUSES = ("cancelled", "canceled", "task_cancelled", "task_canceled")
_CANCEL_MARKERS = ("task_cancelled", "task_canceled", "dispatch is cancelled",
                   "dispatch is canceled", "dispatch_cancelled")

CANCEL_DIAG_KEY = "_a2a_dispatch_cancelled"


def is_dispatch_cancelled(*texts) -> bool:
    for text in texts:
        value = str(text or "").strip().lower()
        if not value:
            continue
        if value in _CANCEL_STATUSES:
            return True
        if any(marker in value for marker in _CANCEL_MARKERS):
            return True
    return False


def record_dispatch_cancelled(seq: int, reason: str, *, target_agent: str = "",
                              code: str = "a2a_dispatch_cancelled") -> dict:
    _seq = int(seq or 0)
    if _seq <= 0:
        return {}
    hint = manual_redispatch_hint(_seq)
    message = str(reason or "dispatch cancelled downstream")
    result = f"[{code}] {message}；下游取消，可重试，建议命令: {hint}"
    record = {
        "outcome": "cancelled",
        "retryable": True,
        "reason": message[:500],
        "target_agent": str(target_agent or ""),
        "compensation": "retryable",
        "suggested_command": hint,
        "recorded_at": _now_iso(),
    }
    try:
        from src.domains.runtime.event_store import update_event_complete, merge_event_payload
        update_event_complete(_seq, "cancelled", exit_code=1, result=result[:1000])
        merge_event_payload(_seq, {
            CANCEL_DIAG_KEY: record,
            "_fail_diag": {
                "code": code,
                "phase": "dispatch",
                "target_stage": str(target_agent or ""),
                "retryable": True,
                "suggested_command": hint,
            },
        })
        log.info(f"A2A #6407: dispatch cancelled seq={_seq} "
                 f"target={target_agent or '-'} retryable=true")
    except Exception as exc:
        log.warning(f"A2A #6407: record dispatch cancelled failed seq={_seq}: {exc}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(_seq, "cancelled")
        except Exception as exc:
            log.warning(f"A2A #6407: fallback update_event_status failed "
                        f"seq={_seq}: {exc}")
    try:
        from src.kernel.handoff_metrics import observe_dispatch_cancel
        observe_dispatch_cancel("cancelled")
    except Exception as exc:
        log.warning(f"A2A #6407: observe_dispatch_cancel failed seq={_seq}: {exc}")
    return record
