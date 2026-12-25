import logging

log = logging.getLogger(__name__)

from src.kernel.task_states import SLOT_OCCUPYING_TASK_STATUSES

SLOT_OCCUPYING_STATUSES = SLOT_OCCUPYING_TASK_STATUSES


def worker_active_count(cursor, credential_id: int) -> int:
    cid = int(credential_id or 0)
    if cid <= 0:
        return 0
    _slot_ph = ",".join("?" for _ in SLOT_OCCUPYING_STATUSES)
    cursor.execute(
        "SELECT COUNT(*) FROM agent_tasks WHERE status IN (" + _slot_ph + ") "
        "AND runtime_id IN (SELECT id FROM agent_runtimes WHERE credential_id=?)",
        tuple(SLOT_OCCUPYING_STATUSES) + (cid,))
    r = cursor.fetchone()
    return int(r[0] or 0) if r else 0


def _worker_active_counts(cursor, credential_ids) -> dict:
    cids = sorted({int(c) for c in (credential_ids or []) if c and int(c) > 0})
    if not cids:
        return {}
    ph = ",".join("?" for _ in cids)
    _slot_ph = ",".join("?" for _ in SLOT_OCCUPYING_STATUSES)
    cursor.execute(
        "SELECT ar.credential_id, COUNT(*) FROM agent_tasks t "
        "JOIN agent_runtimes ar ON t.runtime_id=ar.id "
        f"WHERE ar.credential_id IN ({ph}) AND t.status IN ({_slot_ph}) "
        "GROUP BY ar.credential_id",
        tuple(cids) + tuple(SLOT_OCCUPYING_STATUSES))
    return {int(r[0]): int(r[1] or 0) for r in (cursor.fetchall() or [])}


def worker_verdict(cursor, credential_id: int, *, count_when_unlimited: bool = False) -> dict | None:
    cid = int(credential_id or 0)
    if cid <= 0:
        return None
    try:
        cursor.execute(
            "SELECT COALESCE(max_concurrent, 0) FROM runtime_credentials WHERE id=?",
            (cid,))
        row = cursor.fetchone()
    except Exception as e:
        log.warning(f"worker_verdict: max_concurrent read failed cred={cid}: {e}")
        return None
    if row is None:
        return None
    mc = int(row[0] or 0)
    if mc <= 0 and not count_when_unlimited:
        return {"active": None, "max_concurrent": 0, "blocked": False}
    try:
        active = worker_active_count(cursor, cid)
    except Exception as e:
        log.warning(f"worker_verdict: active count failed cred={cid}: {e}")
        return {"active": None, "max_concurrent": mc, "query_failed": True,
                "blocked": bool(mc > 0)}
    blocked = bool(mc > 0 and active >= mc)
    if blocked:
        log.info(f"worker saturated: cred={cid} active={active} max={mc} (Issue #6734)")
    return {"active": active, "max_concurrent": mc, "blocked": blocked}


def worker_verdicts(cursor, credential_ids) -> dict:
    cids = sorted({int(c) for c in (credential_ids or []) if c and int(c) > 0})
    if not cids:
        return {}
    ph = ",".join("?" for _ in cids)
    try:
        cursor.execute(
            "SELECT id, COALESCE(max_concurrent, 0) FROM runtime_credentials "
            f"WHERE id IN ({ph})", tuple(cids))
        mc_map = {int(r[0]): int(r[1] or 0) for r in (cursor.fetchall() or [])}
    except Exception as e:
        log.warning(f"worker_verdicts: max_concurrent batch read failed: {e}")
        return {}
    if not mc_map:
        return {}
    try:
        active_map = _worker_active_counts(cursor, list(mc_map))
    except Exception as e:
        log.warning(f"worker_verdicts: active batch count failed: {e}")
        return {cid: {"active": None, "max_concurrent": mc, "query_failed": True,
                      "blocked": bool(mc > 0)}
                for cid, mc in mc_map.items()}
    return {cid: {"active": active_map.get(cid, 0), "max_concurrent": mc,
                  "blocked": bool(mc > 0 and active_map.get(cid, 0) >= mc)}
            for cid, mc in mc_map.items()}
