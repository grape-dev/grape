from __future__ import annotations

import os
import re
import time
import uuid

from src.kernel.config import log

TABLE = "grape_t_report_slot"

_MARKER_RE = re.compile(r"<!--\s*grape-report:([^\s<>]+)\s*-->")


DEFAULT_WAIT_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_WAIT_SECONDS", "5") or 5)

DEFAULT_STALE_PENDING_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_STALE_PENDING_SECONDS", "600") or 600)

DEFAULT_RETENTION_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_RETENTION_SECONDS", "86400") or 86400)

_PURGE_INTERVAL_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_PURGE_INTERVAL_SECONDS", "300") or 300)

_last_purge_at = 0.0


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    from src.domains.runtime.migrations.report_slot import DDL
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()


def report_marker(slot_key: str) -> str:
    return f"<!-- grape-report:{str(slot_key or '').strip()} -->"


def extract_report_marker(body) -> str:
    m = _MARKER_RE.search(str(body or ""))
    return m.group(1) if m else ""


def attach_report_marker(body: str, slot_key: str) -> str:
    _key = str(slot_key or "").strip()
    if not _key:
        return body
    _marker = report_marker(_key)
    if _marker in str(body or ""):
        return body
    return f"{body or ''}\n{_marker}"


def find_report_slot(repo_key: str, slot_key: str) -> dict:
    if not (repo_key and slot_key):
        return {}
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, comment_id, status, comment_scope, target_number, "
                f"created_at, updated_at FROM {TABLE} "
                "WHERE repo_key=? AND slot_key=? LIMIT 1",
                (repo_key, slot_key))
            row = c.fetchone()
        if not row:
            return {}
        return {"id": str(row[0] or ""), "comment_id": str(row[1] or ""),
                "status": str(row[2] or ""), "comment_scope": str(row[3] or ""),
                "target_number": str(row[4] or ""),
                "created_at": float(row[5] or 0), "updated_at": float(row[6] or 0),
                "slot_key": slot_key}
    except Exception as exc:
        log.warning(f"report slot: read failed key={slot_key}: {exc}")
        return {}


def _maybe_purge_stale(interval_seconds: float = _PURGE_INTERVAL_SECONDS) -> None:
    global _last_purge_at
    now = time.time()
    if now - _last_purge_at < interval_seconds:
        return
    _last_purge_at = now
    purge_stale_report_slot()


def claim_report_slot(repo_key: str, slot_key: str, *, comment_scope: str = "",
                      target_number="", wait_seconds: float = DEFAULT_WAIT_SECONDS,
                      stale_seconds: float = DEFAULT_STALE_PENDING_SECONDS) -> tuple:
    if not (repo_key and slot_key):
        return "no_key", {}
    _maybe_purge_stale()
    try:
        _ensure_table()
        now = time.time()
        deadline = time.time() + max(float(wait_seconds or 0), 0.0)
        while True:
            db, lock = _rt_pair()
            with lock:
                c = db.cursor()
                c.execute(
                    f"SELECT comment_id, status, updated_at FROM {TABLE} "
                    "WHERE repo_key=? AND slot_key=? LIMIT 1",
                    (repo_key, slot_key))
                row = c.fetchone()
                if row is None:
                    try:
                        c.execute(
                            f"INSERT INTO {TABLE} "
                            "(id, repo_key, slot_key, comment_scope, target_number, "
                            "comment_id, status, created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, repo_key, slot_key, comment_scope,
                             str(target_number or ""), "", "pending", now, now))
                        db.commit()
                        return "claimed", {}
                    except Exception:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                else:
                    _cid = str(row[0] or "")
                    _status = str(row[1] or "")
                    _updated = float(row[2] or 0)
                    if _cid:
                        return "published", {"comment_id": _cid, "status": _status}
                    _stale = (time.time() - _updated) >= max(float(stale_seconds or 0), 0.0)
                    if _status in ("failed", "released") or _stale:
                        c.execute(
                            f"UPDATE {TABLE} SET status='pending', updated_at=? "
                            "WHERE repo_key=? AND slot_key=? AND comment_id='' "
                            "AND updated_at=?",
                            (time.time(), repo_key, slot_key, _updated))
                        won = int(getattr(c, "rowcount", 0) or 0) > 0
                        db.commit()
                        if won:
                            return "claimed", {}
            if time.time() >= deadline:
                return "in_progress", {}
            time.sleep(0.05)
    except Exception as exc:
        log.warning(f"report slot: claim failed (allow): repo={repo_key} "
                    f"key={slot_key}: {exc}")
        return "degraded", {}


def bind_report_slot(repo_key: str, slot_key: str, comment_id,
                     comment_scope: str = "", target_number="") -> bool:
    if not (repo_key and slot_key and str(comment_id or "").strip()):
        return False
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"UPDATE {TABLE} SET comment_id=?, status='published', "
                "comment_scope=?, target_number=?, updated_at=? "
                "WHERE repo_key=? AND slot_key=?",
                (str(comment_id).strip(), comment_scope or "",
                 str(target_number or ""), time.time(), repo_key, slot_key))
            db.commit()
        return True
    except Exception as exc:
        log.warning(f"report slot: bind failed key={slot_key}: {exc}")
        return False


def release_report_slot(repo_key: str, slot_key: str) -> None:
    if not (repo_key and slot_key):
        return
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"DELETE FROM {TABLE} WHERE repo_key=? AND slot_key=? "
                "AND comment_id=''", (repo_key, slot_key))
            db.commit()
    except Exception as exc:
        log.warning(f"report slot: release failed key={slot_key}: {exc}")


def purge_stale_report_slot(retention_seconds: float = DEFAULT_RETENTION_SECONDS) -> int:
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"DELETE FROM {TABLE} WHERE comment_id='' AND created_at<?",
                (time.time() - float(retention_seconds or DEFAULT_RETENTION_SECONDS),))
            n = c.rowcount
            db.commit()
        return int(n or 0)
    except Exception as exc:
        log.warning(f"report slot: purge failed: {exc}")
        return 0
