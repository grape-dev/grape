from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.session_manager import db


def agent_task_columns() -> set:
    try:
        return {str(r[1]) for r in
                db.cursor().execute("PRAGMA table_info('agent_tasks')").fetchall()}
    except Exception:
        try:
            from src.domains.runtime.engine.service import _table_columns
            return _table_columns("agent_tasks")
        except Exception:
            return set()


def queued_baseline_set_fragment() -> tuple[str, tuple]:
    if "serial_wait_since" not in agent_task_columns():
        return "", ()
    return ", serial_wait_since=?", (datetime.now(timezone.utc).isoformat(),)


def queued_baseline_clear_fragment() -> tuple[str, tuple]:
    if "serial_wait_since" not in agent_task_columns():
        return "", ()
    return ", serial_wait_since=NULL", ()
