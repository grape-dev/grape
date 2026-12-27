from __future__ import annotations

import time
import uuid

from src.domains.runtime.dispatch_ledger_store import (
    ensure_table as _ensure_shared_table,
    event_status as _event_status,
    runtime_db_pair as _rt_pair,
)
from src.kernel.config import log

TABLE = "grape_t_pr_note_dispatch"

DEFAULT_WINDOW_SECONDS = 600
_RETRYABLE_STATUSES = ("failed", "cancelled", "timeout")


def _ensure_table() -> None:
    from src.domains.runtime.migrations.pr_note_dispatch_dedupe import DDL
    _ensure_shared_table(DDL)


def _pr_ident(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _matching_row(db, repo_key: str, pr_number: str, head_sha: str,
                  note_id: str, agent: str, window: float, now: float):
    c = db.cursor()
    c.execute(
        f"SELECT id, note_id, event_seq, created_at FROM {TABLE} "
        "WHERE repo_key=? AND pr_number=? AND head_sha=? AND agent_type=? "
        "AND created_at>=? ORDER BY created_at DESC",
        (repo_key, pr_number, head_sha, agent, now - window))
    while True:
        row = c.fetchone()
        if not row:
            return None
        _row_note = str(row[1] or "")
        if not note_id or not _row_note or _row_note == note_id:
            return {"id": str(row[0]), "note_id": _row_note,
                    "event_seq": int(row[2] or 0), "created_at": float(row[3] or 0)}


def claim_pr_note_dispatch(repo_key: str, pr_number, head_sha: str, note_id: str,
                           agent: str, event_seq: int,
                           window_seconds: float | None = None) -> tuple[str, dict]:
    pr_num = _pr_ident(pr_number)
    head = str(head_sha or "").strip()
    agent_s = str(agent or "").strip().lower()
    if not repo_key or not pr_num or not head or not agent_s:
        return "no_key", {}
    try:
        seq = int(event_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    if seq <= 0:
        return "no_key", {}
    _ensure_table()
    window = float(window_seconds if window_seconds and window_seconds > 0
                   else DEFAULT_WINDOW_SECONDS)
    note = str(note_id or "").strip()
    now = time.time()
    db, lock = _rt_pair()
    try:
        with lock:
            hit = _matching_row(db, repo_key, pr_num, head, note, agent_s, window, now)
            if hit is not None:
                status = _event_status(db, hit["event_seq"])
                if status not in _RETRYABLE_STATUSES:
                    return "duplicate", {
                        "seq": hit["event_seq"], "note_id": hit["note_id"],
                        "id": hit["id"], "status": status}
                c = db.cursor()
                c.execute(f"DELETE FROM {TABLE} WHERE id=?", (hit["id"],))
            c = db.cursor()
            try:
                c.execute(
                    f"INSERT INTO {TABLE} "
                    "(id, repo_key, pr_number, head_sha, note_id, agent_type, "
                    "event_seq, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, repo_key, pr_num, head, note, agent_s, seq, now))
                db.commit()
            except Exception:
                db.rollback()
                db2, lock2 = _rt_pair()
                with lock2:
                    hit2 = _matching_row(db2, repo_key, pr_num, head, note, agent_s,
                                         window, now)
                if hit2 is not None:
                    return "duplicate", {"seq": hit2["event_seq"],
                                         "note_id": hit2["note_id"], "id": hit2["id"],
                                         "status": _event_status(db2, hit2["event_seq"])}
                raise
            return "claimed", {}
    except Exception as e:
        log.warning(f"pr note dispatch dedupe failed (allow): repo={repo_key} "
                    f"pr=#{pr_num} head={head or '-'} note={note or '-'} agent={agent_s}: {e}")
        return "degraded", {}


def purge_stale_pr_note_dispatch(window_seconds: float | None = None) -> int:
    window = float(window_seconds if window_seconds and window_seconds > 0
                   else DEFAULT_WINDOW_SECONDS)
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(f"DELETE FROM {TABLE} WHERE created_at<?", (time.time() - window,))
            n = c.rowcount
            db.commit()
        return int(n or 0)
    except Exception as e:
        log.warning(f"pr note dispatch dedupe purge failed: {e}")
        return 0
