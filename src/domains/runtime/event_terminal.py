from src.kernel.time_utils import utc_now_iso


TERMINAL_EVENT_STATUSES = ("completed", "failed", "cancelled", "timeout", "skipped")

COMPLETED_AT_FILL = ("completed_at=CASE WHEN completed_at IS NULL "
                     "OR completed_at='' THEN ? ELSE completed_at END")


def finalize_events_terminal(cursor, *, status: str, from_statuses,
                             now: str = "",
                             repo_key: str = "", issue_id: str) -> int:
    if status not in TERMINAL_EVENT_STATUSES:
        raise ValueError(f"non-terminal event status: {status}")
    _from = tuple(from_statuses)
    if not _from:
        raise ValueError("finalize_events_terminal requires non-empty from_statuses")
    if not (repo_key and issue_id):
        raise ValueError("finalize_events_terminal requires repo_key+issue_id")
    _status_ph = ",".join("?" for _ in _from)
    cursor.execute(
        f"UPDATE events SET status=?, {COMPLETED_AT_FILL} "
        f"WHERE repo_key=? AND issue_id=? AND status IN ({_status_ph})",
        (status, now or utc_now_iso(), repo_key, issue_id, *_from))
    return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
