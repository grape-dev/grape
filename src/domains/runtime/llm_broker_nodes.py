
from __future__ import annotations

import hashlib
import secrets
import time

from src.kernel.config import env_int, log

TABLE = "grape_t_llm_broker_nodes"

MIGRATION_VERSION = "202612250006"

HEARTBEAT_INTERVAL_S = env_int(
    "GRAPE_LLM_BROKER_NODE_HEARTBEAT_S", 30, minimum=5, maximum=3600)
NODE_OFFLINE_AFTER_S = env_int(
    "GRAPE_LLM_BROKER_NODE_OFFLINE_S", HEARTBEAT_INTERVAL_S * 3,
    minimum=15, maximum=86400)

DDL = (
    "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
    "node_id TEXT PRIMARY KEY, "
    "secret_sha256 TEXT NOT NULL UNIQUE, "
    "group_label TEXT NOT NULL DEFAULT '', "
    "fp_sha256 TEXT NOT NULL DEFAULT '', "
    "pending_fp_sha256 TEXT NOT NULL DEFAULT '', "
    "fp_exempt INTEGER NOT NULL DEFAULT 0, "
    "enabled INTEGER NOT NULL DEFAULT 1, "
    "note TEXT NOT NULL DEFAULT '', "
    "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
    "revoked_at TEXT NOT NULL DEFAULT '', "
    "last_seen_at TEXT NOT NULL DEFAULT ''"
    ")"
)

def _pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def compute_fingerprint(machine_id: str = "") -> str:
    mid = machine_id
    if not mid:
        try:
            with open("/etc/machine-id", "rb") as f:
                mid = f.read().decode("utf-8", "replace").strip()
        except Exception:
            return ""
    return hashlib.sha256(mid.encode()).hexdigest() if mid else ""


def _utc_now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def is_node_online(last_seen_at: str, now: "float | None" = None) -> bool:
    raw = str(last_seen_at or "").strip()
    if not raw:
        return False
    cut = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.gmtime((time.time() if now is None else now) - NODE_OFFLINE_AFTER_S))
    return raw[:19] >= cut


def ensure_table(conn=None) -> bool:
    if conn is not None:
        conn.cursor().execute(DDL)
        conn.commit()
        return True
    conn, lock = _pair()
    with lock:
        conn.cursor().execute(DDL)
        conn.commit()
    return True


def ensure_pending_fp_column(conn=None) -> bool:
    from src.api import db_setup as ds

    if conn is None:
        conn, lock = _pair()
        with lock:
            c = conn.cursor()
            return ds._ensure_column(c, TABLE, "pending_fp_sha256",
                                     "TEXT NOT NULL DEFAULT ''", strict=True)
    c = conn.cursor()
    return ds._ensure_column(c, TABLE, "pending_fp_sha256",
                             "TEXT NOT NULL DEFAULT ''", strict=True)


def _check_table(c) -> None:
    c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛："
                           f"{TABLE} 缺表（不盖章，下次启动重试）")


def ensure_table_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        conn.cursor().execute(DDL)
        conn.commit()


def verify_table_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        _check_table(conn.cursor())


def create_node(node_id: str, group_label: str = "", fp_sha256: str = "",
                fp_exempt: bool = False, note: str = "") -> "tuple[str, str]":
    if not node_id:
        raise ValueError("create_node requires node_id")
    secret = secrets.token_urlsafe(32)
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT 1 FROM {TABLE} WHERE node_id=?", (node_id,))
        if c.fetchone():
            raise ValueError(f"node {node_id} already exists (rotate instead)")
        c.execute(
            f"INSERT INTO {TABLE} (node_id, secret_sha256, group_label, fp_sha256, "
            f"fp_exempt, enabled, note) VALUES (?, ?, ?, ?, ?, 1, ?)",
            (node_id, hash_secret(secret), group_label or "",
             fp_sha256 or "", 1 if fp_exempt else 0, note or ""))
        conn.commit()
    _fp_state = ("bound" if fp_sha256 else
                 ("exempt" if fp_exempt else "pending"))
    log.info(f"llm-broker node created id={node_id} fp={_fp_state}")
    return node_id, secret


def rotate_node(node_id: str, actor: str = "") -> "tuple[str, str] | None":
    secret = secrets.token_urlsafe(32)
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT 1 FROM {TABLE} WHERE node_id=?", (node_id,))
        if not c.fetchone():
            return None
        c.execute(f"UPDATE {TABLE} SET secret_sha256=? WHERE node_id=?",
                  (hash_secret(secret), node_id))
        conn.commit()
    log.info(f"llm-broker node rotated id={node_id} actor={actor or '?'}")
    return node_id, secret


def set_enabled(node_id: str, enabled: bool, actor: str = "") -> bool:
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"UPDATE {TABLE} SET enabled=?, revoked_at=CASE WHEN ?=0 THEN "
            f"datetime('now') ELSE '' END WHERE node_id=?",
            (1 if enabled else 0, 1 if enabled else 0, node_id))
        n = c.rowcount
        conn.commit()
    if n:
        log.info(f"llm-broker node {'enabled' if enabled else 'revoked'} "
                 f"id={node_id} actor={actor or '?'}")
    return bool(n)


def bind_fingerprint(node_id: str, fp_sha256: str, actor: str = "") -> bool:
    if not fp_sha256:
        raise ValueError("bind_fingerprint requires fp_sha256")
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET fp_sha256=?, fp_exempt=0, "
                  f"pending_fp_sha256='' WHERE node_id=?", (fp_sha256, node_id))
        n = c.rowcount
        conn.commit()
    if n:
        log.info(f"llm-broker node fingerprint bound id={node_id} actor={actor or '?'}")
    return bool(n)


def mark_fp_exempt(node_id: str, actor: str = "") -> bool:
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET fp_exempt=1, fp_sha256='', "
                  f"pending_fp_sha256='' WHERE node_id=?", (node_id,))
        n = c.rowcount
        conn.commit()
    return bool(n)


_AUTH_FAIL = {"node": "unknown_or_disabled", "fingerprint": "fingerprint_mismatch",
              "fingerprint_pending": "fingerprint_pending"}


_NODE_COLUMNS = ("node_id", "group_label", "fp_sha256", "pending_fp_sha256",
                 "fp_exempt", "enabled", "note", "created_at", "revoked_at",
                 "last_seen_at")


def list_nodes() -> "list[dict]":
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"SELECT {', '.join(_NODE_COLUMNS)} FROM {TABLE} ORDER BY node_id")
        return [dict(zip(_NODE_COLUMNS, r)) for r in c.fetchall()]


def has_enabled_node() -> bool:
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT 1 FROM {TABLE} WHERE enabled=1 LIMIT 1")
        return bool(c.fetchone())


def is_node_ready(row: dict) -> bool:
    return bool(row.get("enabled")
                and (row.get("fp_exempt") or row.get("fp_sha256"))
                and is_node_online(row.get("last_seen_at")))


def node_readiness_counts() -> dict:
    rows = list_nodes()
    total = len(rows)
    ready = sum(1 for r in rows if is_node_ready(r))
    pending = sum(1 for r in rows
                  if r.get("enabled") and not r.get("fp_exempt")
                  and not r.get("fp_sha256"))
    return {"total": total, "ready": ready, "pending": pending}


def has_ready_node() -> bool:
    return node_readiness_counts()["ready"] > 0


def require_node_auth(node_id: str, secret: str, fp: str = "") -> "tuple[bool, str]":
    if not node_id or not secret:
        return False, _AUTH_FAIL["node"]
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"SELECT secret_sha256, fp_sha256, fp_exempt, enabled FROM {TABLE} "
            f"WHERE node_id=?", (node_id,))
        row = c.fetchone()
        if not row or not row[3]:
            return False, _AUTH_FAIL["node"]
        import hmac as _hmac
        if not _hmac.compare_digest(str(row[0]), hash_secret(secret)):
            return False, _AUTH_FAIL["node"]
        bound_fp, exempt = str(row[1] or ""), bool(row[2])
        _seen = _utc_now_str()
        if exempt:
            c.execute(f"UPDATE {TABLE} SET last_seen_at=? WHERE node_id=?",
                      (_seen, node_id))
            conn.commit()
            return True, ""
        if not fp:
            return False, _AUTH_FAIL["fingerprint"]
        if bound_fp:
            if not _hmac.compare_digest(bound_fp, fp):
                return False, _AUTH_FAIL["fingerprint"]
            c.execute(f"UPDATE {TABLE} SET last_seen_at=? WHERE node_id=?",
                      (_seen, node_id))
            conn.commit()
            return True, ""
        c.execute(
            f"UPDATE {TABLE} SET pending_fp_sha256=?, last_seen_at=? "
            f"WHERE node_id=? AND fp_sha256=''", (fp, _seen, node_id))
        conn.commit()
        log.info(f"llm-broker node pending fingerprint captured id={node_id} "
                 f"(awaiting admin confirm)")
        return False, _AUTH_FAIL["fingerprint_pending"]
