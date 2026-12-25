
from __future__ import annotations

import hashlib
import os
import secrets
import time

from src.kernel.config import log

TABLE = "grape_t_llm_broker_tokens"

MIGRATION_VERSION = "202612210002"

TOKEN_TTL_S = int(os.environ.get("GRAPE_LLM_BROKER_TOKEN_TTL_S", "3900") or 3900)

DDL = (
    "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
    "token_hash TEXT PRIMARY KEY, "
    "task_id TEXT NOT NULL, "
    "backend TEXT NOT NULL, "
    "exp INTEGER NOT NULL, "
    "created_at TEXT NOT NULL DEFAULT (datetime('now'))"
    ")"
)

def _pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_token() -> str:
    from src.domains.runtime.agents.sandbox.token import _RANDOM_TOKEN_PREFIX
    return _RANDOM_TOKEN_PREFIX + secrets.token_urlsafe(47)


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


def issue_token(task_id: str, backend: str) -> str:
    if not task_id:
        raise ValueError("issue_token requires task_id")
    backend = backend or "worker"
    token = _new_token()
    exp = int(time.time()) + TOKEN_TTL_S
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"INSERT INTO {TABLE} (token_hash, task_id, backend, exp) "
            f"VALUES (?, ?, ?, ?)",
            (hash_token(token), task_id, backend, exp))
        conn.commit()
    return token


class TokenError(LookupError):
    pass


class TokenInvalidError(TokenError):
    pass


class TokenExpiredError(TokenError):
    pass


class TokenStoreError(TokenError):
    pass


def lookup_token(token: str) -> "tuple[str, str]":
    if not token:
        raise TokenInvalidError("empty token")
    th = hash_token(token)
    try:
        conn, lock = _pair()
        with lock:
            c = conn.cursor()
            c.execute(
                f"SELECT task_id, backend, exp FROM {TABLE} WHERE token_hash=?",
                (th,))
            row = c.fetchone()
    except Exception as e:
        raise TokenStoreError(f"token lookup failed: {e}") from e
    if not row:
        raise TokenInvalidError("unknown token")
    task_id, backend, exp = row[0], row[1], int(row[2])
    if time.time() > exp:
        raise TokenExpiredError("token expired")
    return task_id, backend


def revoke_token(token: str) -> None:
    if not token:
        return
    conn, lock = _pair()
    with lock:
        conn.cursor().execute(
            f"DELETE FROM {TABLE} WHERE token_hash=?", (hash_token(token),))
        conn.commit()


def revoke_task(task_id: str) -> int:
    if not task_id:
        return 0
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"DELETE FROM {TABLE} WHERE task_id=?", (task_id,))
        n = c.rowcount
        conn.commit()
    if n:
        log.info(f"llm-broker tokens revoked for task={task_id} rows={n}")
    return n


KEEP_HOURS = int(os.environ.get("GRAPE_LLM_BROKER_TOKENS_KEEP_HOURS", "24") or 24)
_PURGE_BATCH = 5000


def purge_expired(keep_hours: int = KEEP_HOURS, batch: int = _PURGE_BATCH) -> int:
    conn, lock = _pair()
    cut = int(time.time()) - keep_hours * 3600
    deleted = 0
    while True:
        with lock:
            c = conn.cursor()
            c.execute(
                f"SELECT token_hash FROM {TABLE} WHERE exp < ? ORDER BY exp LIMIT ?",
                (cut, int(batch)))
            rows = c.fetchall()
            if rows:
                c.executemany(
                    f"DELETE FROM {TABLE} WHERE token_hash = ?",
                    [(r[0],) for r in rows])
                conn.commit()
        if not rows:
            break
        deleted += len(rows)
    if deleted:
        log.info(f"llm-broker token purge removed {deleted} expired rows")
    return deleted
