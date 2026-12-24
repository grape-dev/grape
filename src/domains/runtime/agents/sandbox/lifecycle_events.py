from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.env_values import env_int

TABLE = "grape_t_sandbox_lifecycle_events"

EVENT_TYPES = ("created", "evicted", "oom_killed", "host_shutdown")

EVICTION_EVENT_TYPES = ("evicted", "oom_killed", "host_shutdown")

_STATE_TO_EVENT = {
    "creating": "created",
    "created": "created",
    "running": "created",
    "evicted": "evicted",
    "oom_killed": "oom_killed",
    "oomkilled": "oom_killed",
    "host_shutdown": "host_shutdown",
}


_LIFECYCLE_DETAIL_MAX = env_int("GRAPE_LIFECYCLE_DETAIL_MAX", 1000, minimum=1)
_LIFECYCLE_READ_DEFAULT = env_int("GRAPE_LIFECYCLE_READ_DEFAULT", 100, minimum=1)
_LIFECYCLE_READ_MAX = env_int("GRAPE_LIFECYCLE_READ_MAX", 1000, minimum=1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_event_type(value) -> str:
    v = str(value or "").strip().lower().replace("-", "_")
    if v in EVENT_TYPES:
        return v
    return _STATE_TO_EVENT.get(v, "")


def _row_to_dict(row) -> dict:
    return {
        "id": row[0],
        "sandbox_id": row[1],
        "provider_uid": row[2] or "",
        "event_type": row[3],
        "task_id": row[4] or "",
        "event_seq": row[5] or "",
        "detail": row[6] or "",
        "created_at": row[7] or "",
    }


def lifecycle_event_exists(*, sandbox_id: str, event_type: str) -> bool:
    from src.kernel.owner_db import db_pair

    db, _ = db_pair("runtime")
    sid = str(sandbox_id or "").strip()
    etype = normalize_event_type(event_type)
    if not sid or not etype:
        return False
    row = db.cursor().execute(
        f"SELECT 1 FROM {TABLE} WHERE sandbox_id=? AND event_type=? LIMIT 1",
        (sid, etype)).fetchone()
    return bool(row)


def record_sandbox_lifecycle_event(*, sandbox_id: str, event_type: str,
                                   provider_uid="", task_id: str = "",
                                   event_seq="", detail: str = "",
                                   created_at: str = "",
                                   dedupe: bool = True) -> dict:
    sid = str(sandbox_id or "").strip()
    etype = normalize_event_type(event_type)
    if not sid or not etype:
        return {}
    _pid = "" if provider_uid in (None, "") else str(provider_uid)
    _tid = str(task_id or "")
    _seq = "" if event_seq in (None, "") else str(event_seq)
    _detail = str(detail or "")[:_LIFECYCLE_DETAIL_MAX]
    _at = str(created_at or "") or _now_iso()

    from src.kernel.owner_db import db_pair
    from src.kernel.sandbox_uid import new_row_uid

    db, db_lock = db_pair("runtime")
    with db_lock:
        c = db.cursor()
        if dedupe:
            row = c.execute(
                f"SELECT id FROM {TABLE} WHERE sandbox_id=? AND event_type=? LIMIT 1",
                (sid, etype)).fetchone()
            if row:
                return {"sandbox_id": sid, "event_type": etype,
                        "task_id": _tid, "event_seq": _seq, "created_at": _at,
                        "deduped": True}
        rid = new_row_uid()
        try:
            c.execute(
                f"INSERT INTO {TABLE} "
                "(id, sandbox_id, provider_uid, event_type, task_id, event_seq, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, sid, _pid, etype, _tid, _seq, _detail, _at))
            db.commit()
        except Exception as exc:
            from src.kernel.session_manager import _is_constraint_error
            if not _is_constraint_error(exc):
                raise
            return {"sandbox_id": sid, "event_type": etype,
                    "task_id": _tid, "event_seq": _seq, "created_at": _at,
                    "deduped": True}
    return {"id": rid, "sandbox_id": sid, "provider_uid": _pid,
            "event_type": etype, "task_id": _tid, "event_seq": _seq,
            "detail": _detail, "created_at": _at}


def query_sandbox_lifecycle_events(*, sandbox_id: str = "", task_id: str = "",
                                   event_type: str = "", limit: int | None = None) -> list[dict]:
    conds = []
    params: list = []
    if sandbox_id:
        conds.append("sandbox_id=?")
        params.append(str(sandbox_id))
    if task_id:
        conds.append("task_id=?")
        params.append(str(task_id))
    if event_type:
        conds.append("event_type=?")
        params.append(normalize_event_type(event_type) or str(event_type))
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    try:
        _limit = max(1, min(int(limit or _LIFECYCLE_READ_DEFAULT), _LIFECYCLE_READ_MAX))
    except (TypeError, ValueError):
        _limit = _LIFECYCLE_READ_DEFAULT
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")
    with db_lock:
        cur = db.cursor()
        cur.execute(
            f"SELECT id, sandbox_id, provider_uid, event_type, task_id, event_seq, "
            f"detail, created_at FROM {TABLE}{where} "
            "ORDER BY created_at DESC LIMIT ?",
            tuple(params + [_limit]))
        rows = []
        while True:
            _r = cur.fetchone()
            if _r is None:
                break
            rows.append(_r)
    return [_row_to_dict(r) for r in rows]


def sandbox_eviction_evidence(*, task_id: str = "", sandbox_id: str = "") -> dict | None:
    if not sandbox_id and not task_id:
        return None
    rows = query_sandbox_lifecycle_events(
        sandbox_id=sandbox_id, task_id="" if sandbox_id else task_id)
    for row in rows:
        if row.get("event_type") in EVICTION_EVENT_TYPES:
            return row
    return None
