from __future__ import annotations

import hashlib
import os
import time
import uuid
from typing import Any

from src.kernel.config import log

TABLE = "grape_t_obs_broker_ctrl"

MIGRATION_VERSION = "202612160011"

AUDIT_FAILURES = 0

_COLUMNS = ("task_id", "node_id", "result", "ticket_fp", "key_fp", "remote_ip", "http_status")


def _migration_conn():
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)


def ensure_table(conn: Any = None) -> bool:
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import (
        _OBS_BROKER_CTRL_DDL,
        _OBS_BROKER_CTRL_TASK_INDEX,
        _OBS_BROKER_CTRL_TS_INDEX,
    )

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    created = False
    if not ds._table_present(c, TABLE):
        c.execute(_OBS_BROKER_CTRL_DDL)
        created = True
    c.execute(_OBS_BROKER_CTRL_TS_INDEX)
    c.execute(_OBS_BROKER_CTRL_TASK_INDEX)
    target.commit()
    return created


def verify_table(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE} 在位")


def _now_iso() -> str:
    import datetime as _dt

    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _row_id() -> str:
    return uuid.uuid4().hex


def fingerprint_key(real_key: str) -> str:
    if not real_key:
        return ""
    return hashlib.sha256(real_key.encode()).hexdigest()[:8]


def fingerprint_ticket(ticket: str) -> str:
    if not ticket:
        return ""
    return hashlib.sha256(ticket.encode()).hexdigest()[:16]


def record(task_id: str, result: str, node_id: str = "", ticket_fp: str = "",
           key_fp: str = "", remote_ip: str = "", http_status: int = 0,
           conn: Any = None) -> None:
    global AUDIT_FAILURES
    try:
        if conn is None:
            from src.kernel.owner_db import db_pair

            target, lock = db_pair("insight")
        else:
            target, lock = conn, None
        sql = (
            "INSERT INTO " + TABLE + " (id, ts, task_id, node_id, result, ticket_fp, key_fp, remote_ip, http_status) "
            "VALUES (?,?,?,?,?,?,?,?,?)"
        )
        values = (_row_id(), _now_iso(), task_id, node_id, result, ticket_fp, key_fp,
                  remote_ip, int(http_status or 0))
        if lock is not None:
            with lock:
                c = target.cursor()
                c.execute(sql, values)
                target.commit()
        else:
            c = target.cursor()
            c.execute(sql, values)
            target.commit()
    except Exception:
        AUDIT_FAILURES += 1
        raise



def node_alert_counts() -> dict:
    from src.kernel.owner_db import db_pair
    conn, lock = db_pair("insight")
    with lock:
        c = conn.cursor()
        c.execute(
            f"SELECT node_id, result, COUNT(*) FROM {TABLE} "
            f"WHERE node_id <> '' AND (result IN ('denied', 'pending') "
            f"OR http_status IN (401, 403)) GROUP BY node_id, result")
        rows = c.fetchall()
    out: dict = {}
    for node_id, result, cnt in rows:
        entry = out.setdefault(str(node_id), {"total": 0, "by_result": {}})
        n = int(cnt or 0)
        entry["total"] += n
        entry["by_result"][str(result)] = entry["by_result"].get(str(result), 0) + n
    return out

def safe_record(**kwargs) -> bool:
    global AUDIT_FAILURES
    try:
        record(**kwargs)
        return True
    except Exception as e:
        log.error(f"llm-broker ctrl audit write failed (total={AUDIT_FAILURES}): {e}")
        return False

KEEP_DAYS = int(os.environ.get("GRAPE_LLM_BROKER_CTRL_AUDIT_KEEP_DAYS", "90") or 90)


def purge_old_rows(keep_days: int = KEEP_DAYS, batch: int = 5000) -> int:
    from src.kernel.owner_db import db_pair
    conn, lock = db_pair("insight")
    cut = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - keep_days * 86400))
    deleted = 0
    c = conn.cursor()
    while True:
        with lock:
            c.execute(
                f"SELECT id FROM {TABLE} WHERE ts < ? AND ts != '' ORDER BY ts, id LIMIT ?",
                (cut, int(batch)))
            rows = c.fetchall()
            if not rows:
                break
            c.executemany(
                f"DELETE FROM {TABLE} WHERE id = ?",
                [(r[0],) for r in rows])
            conn.commit()
        deleted += len(rows)
    if deleted:
        log.info(f"llm-broker ctrl audit purged rows={deleted} keep_days={keep_days}")
    return deleted


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "llm-broker-ctrl-audit-table",
    "kind": "safe",
    "domains": ("insight",),
    "fn": ensure_table,
    "post_check": verify_table,
}

