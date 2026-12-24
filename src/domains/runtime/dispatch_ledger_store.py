"""Shared runtime dispatch-ledger storage helpers."""
from __future__ import annotations


def runtime_db_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def ensure_table(ddl: str) -> None:
    db, lock = runtime_db_pair()
    with lock:
        c = db.cursor()
        c.execute(ddl)
        db.commit()


def event_status(db, seq: int) -> str:
    if seq <= 0:
        return ""
    try:
        c = db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (int(seq),))
        row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception:  # noqa: BLE001
        return ""