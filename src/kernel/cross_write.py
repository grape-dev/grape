from __future__ import annotations

import json
import time
from typing import Any, Callable

from src.kernel import db_registry
from src.kernel.session_manager import db as _process_db

LOG_TABLE = "grape_t_xwrite_log"
MAX_ATTEMPTS = 5
RETRY_BACKOFF_S = 30


def _ddl() -> str:
    import os

    backend = (os.environ.get("DEVOPS_DB_BACKEND") or "sqlite").lower()
    if backend == "mysql":
        return f"""
CREATE TABLE IF NOT EXISTS {LOG_TABLE} (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  idempotency_key VARCHAR(191) NOT NULL,
  target_domain VARCHAR(32) NOT NULL,
  action VARCHAR(64) NOT NULL,
  payload_json MEDIUMTEXT,
  status VARCHAR(16) NOT NULL DEFAULT 'pending',
  attempts INT NOT NULL DEFAULT 0,
  last_error TEXT,
  next_retry_at BIGINT NOT NULL DEFAULT 0,
  created_at BIGINT NOT NULL DEFAULT 0,
  updated_at BIGINT NOT NULL DEFAULT 0,
  UNIQUE KEY uk_xwrite_key (idempotency_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
    return f"""
CREATE TABLE IF NOT EXISTS {LOG_TABLE} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  target_domain TEXT NOT NULL,
  action TEXT NOT NULL,
  payload_json TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  next_retry_at INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL DEFAULT 0
)
"""


def ensure_log_table() -> None:
    c = _process_db.cursor()
    try:
        c.execute(_ddl())
    finally:
        c.close()


def _now() -> int:
    return int(time.time())


def submit_if_lib(lib, target_domain: str, action: str, key_base: str, payload: Any,
                  apply_fn: Callable[[], Any], log=None) -> bool:
    if lib is None:
        return False
    try:
        res = submit(target_domain, action, unique_key(key_base), payload, apply_fn)
        if res.get("status") == "failed" and log is not None:
            log.warning(f"cross write {action} queued for retry: {res.get('error')}")
        return True
    except Exception as exc:
        if log is not None:
            log.warning(f"cross write {action} via lib failed, fallback to local SQL: {exc}")
        return False


def unique_key(base: str) -> str:
    import uuid

    return f"{base}:{uuid.uuid4().hex[:12]}"


def submit(target_domain: str, action: str, idempotency_key: str, payload: Any,
           apply_fn: Callable[[], Any]) -> dict[str, Any]:
    if not idempotency_key:
        raise ValueError("idempotency_key 必填")
    ensure_log_table()
    c = _process_db.cursor()
    now = _now()
    try:
        try:
            c.execute(
                f"INSERT INTO {LOG_TABLE} (idempotency_key, target_domain, action, payload_json, "
                "status, attempts, next_retry_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'pending', 0, 0, ?, ?)",
                (idempotency_key, target_domain, action,
                 json.dumps(payload, ensure_ascii=False, default=str), now, now),
            )
        except Exception:
            c.execute(f"SELECT status FROM {LOG_TABLE} WHERE idempotency_key=?", (idempotency_key,))
            row = c.fetchone()
            return {"status": "duplicate", "key": idempotency_key,
                    "previous": (row[0] if row else "unknown")}

        _process_db.commit()

        try:
            apply_fn()
            c.execute(f"UPDATE {LOG_TABLE} SET status='applied', attempts=attempts+1, "
                      "updated_at=? WHERE idempotency_key=?", (now, idempotency_key))
            _process_db.commit()
            return {"status": "applied", "key": idempotency_key}
        except Exception as exc:
            c.execute(f"UPDATE {LOG_TABLE} SET status='failed', attempts=attempts+1, "
                      "last_error=?, next_retry_at=?, updated_at=? WHERE idempotency_key=?",
                      (str(exc)[:500], now + RETRY_BACKOFF_S, now, idempotency_key))
            _process_db.commit()
            return {"status": "failed", "key": idempotency_key, "error": str(exc)[:200]}
    finally:
        c.close()


def submit_deferred(target_domain: str, action: str, idempotency_key: str, payload: Any) -> dict[str, Any]:
    if not idempotency_key:
        raise ValueError("idempotency_key 必填")
    ensure_log_table()
    now = _now()
    c = _process_db.cursor()
    try:
        try:
            c.execute(
                f"INSERT INTO {LOG_TABLE} (idempotency_key, target_domain, action, payload_json, "
                "status, attempts, next_retry_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'pending', 0, 0, ?, ?)",
                (idempotency_key, target_domain, action,
                 json.dumps(payload, ensure_ascii=False, default=str), now, now),
            )
            return {"status": "deferred", "key": idempotency_key}
        except Exception:
            return {"status": "duplicate", "key": idempotency_key}
    finally:
        c.close()


def drain(apply_fns: dict[str, Callable[[dict[str, Any]], Any]], limit: int = 50) -> dict[str, int]:
    ensure_log_table()
    c = _process_db.cursor()
    now = _now()
    out = {"retried": 0, "applied": 0, "failed": 0, "dead": 0}
    try:
        c.execute(
            f"SELECT id, idempotency_key, action, payload_json, attempts FROM {LOG_TABLE} "
            "WHERE status IN ('pending','failed') AND (next_retry_at=0 OR next_retry_at<=?) "
            "ORDER BY id LIMIT ?", (now, int(limit)),
        )
        rows = c.fetchall()
        for row_id, key, action, payload_json, attempts in rows:
            if attempts >= MAX_ATTEMPTS:
                c.execute(f"UPDATE {LOG_TABLE} SET status='dead', updated_at=? WHERE id=?",
                          (now, row_id))
                _process_db.commit()
                out["dead"] += 1
                continue
            fn = apply_fns.get(action)
            if fn is None:
                c.execute(f"UPDATE {LOG_TABLE} SET last_error=?, next_retry_at=?, updated_at=? "
                          "WHERE id=?", ("no handler for action", now + RETRY_BACKOFF_S, now, row_id))
                _process_db.commit()
                out["failed"] += 1
                continue
            out["retried"] += 1
            try:
                fn(json.loads(payload_json or "{}"))
                c.execute(f"UPDATE {LOG_TABLE} SET status='applied', attempts=attempts+1, "
                          "updated_at=? WHERE id=?", (now, row_id))
                _process_db.commit()
                out["applied"] += 1
            except Exception as exc:
                new_attempts = attempts + 1
                status = "dead" if new_attempts >= MAX_ATTEMPTS else "failed"
                c.execute(f"UPDATE {LOG_TABLE} SET status=?, attempts=?, last_error=?, "
                          "next_retry_at=?, updated_at=? WHERE id=?",
                          (status, new_attempts, str(exc)[:500], now + RETRY_BACKOFF_S, now, row_id))
                _process_db.commit()
                out["dead" if status == "dead" else "failed"] += 1
        _process_db.commit()
        return out
    finally:
        c.close()


def stats() -> dict[str, int]:
    ensure_log_table()
    c = _process_db.cursor()
    try:
        c.execute(f"SELECT status, COUNT(*) FROM {LOG_TABLE} GROUP BY status")
        return {r[0]: r[1] for r in c.fetchall()}
    finally:
        c.close()



APPLIED_TABLE = "grape_t_xwrite_applied"


def _applied_ddl() -> str:
    import os

    backend = (os.environ.get("DEVOPS_DB_BACKEND") or "sqlite").lower()
    if backend == "mysql":
        return f"""
CREATE TABLE IF NOT EXISTS {APPLIED_TABLE} (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  idempotency_key VARCHAR(191) NOT NULL,
  action VARCHAR(64) NOT NULL,
  applied_at BIGINT NOT NULL DEFAULT 0,
  UNIQUE KEY uk_xwrite_applied (idempotency_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
    return f"""
CREATE TABLE IF NOT EXISTS {APPLIED_TABLE} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  action TEXT NOT NULL,
  applied_at INTEGER NOT NULL DEFAULT 0
)
"""


def ensure_applied_table() -> None:
    c = _process_db.cursor()
    try:
        c.execute(_applied_ddl())
    finally:
        c.close()


def claim_applied(idempotency_key: str, action: str) -> bool:
    import os

    key = (idempotency_key or "").strip()
    if not key:
        raise ValueError("idempotency_key 必填")
    ensure_applied_table()
    backend = (os.environ.get("DEVOPS_DB_BACKEND") or "sqlite").lower()
    verb = "INSERT IGNORE" if backend == "mysql" else "INSERT OR IGNORE"
    c = _process_db.cursor()
    try:
        c.execute(f"{verb} INTO {APPLIED_TABLE} (idempotency_key, action, applied_at) "
                  f"VALUES (?, ?, ?)", (key, action, _now()))
        _process_db.commit()
        return int(c.rowcount or 0) > 0
    finally:
        c.close()
