from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from src.kernel.id_gen import uuid7_str


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _truncate(text: Any, limit: int = 1000) -> str:
    return str(text or "")[:limit]


def _rows(cursor) -> list[dict[str, Any]]:
    cols = [d[0] for d in (cursor.description or [])]
    return [dict(zip(cols, row)) for row in (cursor.fetchall() or [])]


def _row(cursor) -> dict[str, Any] | None:
    row = cursor.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in (cursor.description or [])]
    return dict(zip(cols, row))


def _target(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": row.get("id", ""),
        "target_key": row.get("target_key", ""),
        "enabled": bool(int(row.get("enabled") or 0)),
        "sources_json": row.get("sources_json") or "[]",
        "base_branch": row.get("base_branch") or "",
        "publish_state": row.get("publish_state") or "",
        "publish_attempts": int(row.get("publish_attempts") or 0),
        "publish_next_retry_at": float(row.get("publish_next_retry_at") or 0),
        "last_error": row.get("last_error") or "",
        "aggregate_state_json": row.get("aggregate_state_json") or "{}",
        "evolution_fingerprint": row.get("evolution_fingerprint") or "",
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
    }


_TARGET_COLS = (
    "id, target_key, enabled, sources_json, base_branch, publish_state, publish_attempts, "
    "publish_next_retry_at, last_error, aggregate_state_json, evolution_fingerprint, "
    "created_at, updated_at"
)



def grape_context_target_get(target_key: str) -> dict[str, Any] | None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(f"SELECT {_TARGET_COLS} FROM grape_t_grape_context_target "
                  "WHERE target_key=?", (target_key,))
        return _target(_row(c))


def grape_context_target_list(enabled_only: bool = False) -> list[dict[str, Any]]:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        sql = f"SELECT {_TARGET_COLS} FROM grape_t_grape_context_target"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY target_key"
        c.execute(sql)
        return [t for t in (_target(r) for r in _rows(c)) if t]


def grape_context_target_upsert(target_key: str, enabled: bool,
                                sources_json: str, base_branch: str = "") -> dict[str, Any]:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    now = _utc_now()
    with lock:
        c = db.cursor()
        for attempt in range(2):
            c.execute("SELECT id FROM grape_t_grape_context_target WHERE target_key=?",
                      (target_key,))
            existing = _row(c)
            if existing:
                c.execute(
                    "UPDATE grape_t_grape_context_target SET enabled=?, sources_json=?, "
                    "base_branch=?, publish_state='', publish_attempts=0, "
                    "publish_next_retry_at=0, last_error='', updated_at=? WHERE target_key=?",
                    (1 if enabled else 0, sources_json, base_branch, now, target_key))
                db.commit()
                return grape_context_target_get(target_key) or _empty_target(target_key, now)
            try:
                c.execute(
                    "INSERT INTO grape_t_grape_context_target "
                    "(id, target_key, enabled, sources_json, base_branch, publish_state, "
                    " publish_attempts, publish_next_retry_at, last_error, "
                    " aggregate_state_json, evolution_fingerprint, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid7_str(), target_key, 1 if enabled else 0, sources_json, base_branch,
                     "", 0, 0.0, "", "{}", "", now, now))
                db.commit()
                return grape_context_target_get(target_key) or _empty_target(target_key, now)
            except Exception:
                db.rollback()
                if attempt == 1:
                    raise
    return grape_context_target_get(target_key) or _empty_target(target_key, now)


def _empty_target(target_key: str, now: str) -> dict[str, Any]:
    return {
        "id": "", "target_key": target_key, "enabled": False, "sources_json": "[]",
        "base_branch": "",
        "publish_state": "", "publish_attempts": 0, "publish_next_retry_at": 0.0,
        "last_error": "", "aggregate_state_json": "{}", "evolution_fingerprint": "",
        "created_at": now, "updated_at": now,
    }


def grape_context_target_publish_next_retry_at(target_key: str) -> float:
    row = grape_context_target_get(target_key)
    return float(row["publish_next_retry_at"]) if row else 0.0


def grape_context_target_record_publish_failure(target_key: str, delay_seconds: float,
                                                error: str, now: float) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute("SELECT publish_attempts FROM grape_t_grape_context_target WHERE target_key=?",
                  (target_key,))
        row = _row(c)
        if not row:
            return
        attempts = int(row.get("publish_attempts") or 0) + 1
        c.execute(
            "UPDATE grape_t_grape_context_target SET publish_state='failed', publish_attempts=?, "
            "publish_next_retry_at=?, last_error=?, updated_at=? WHERE target_key=?",
            (attempts, float(now) + float(delay_seconds), _truncate(error), _utc_now(), target_key))
        db.commit()


def grape_context_target_record_publish_permanent_failure(target_key: str,
                                                          error: str) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute("SELECT publish_attempts FROM grape_t_grape_context_target WHERE target_key=?",
                  (target_key,))
        row = _row(c)
        if not row:
            return
        attempts = int(row.get("publish_attempts") or 0) + 1
        c.execute(
            "UPDATE grape_t_grape_context_target SET publish_state='failed_permanent', "
            "publish_attempts=?, publish_next_retry_at=0, last_error=?, updated_at=? "
            "WHERE target_key=?",
            (attempts, _truncate(error), _utc_now(), target_key))
        db.commit()


def grape_context_target_publish_blocked(target_key: str) -> bool:
    row = grape_context_target_get(target_key)
    return bool(row and row.get("publish_state") == "failed_permanent")


def grape_context_target_clear_publish_failure(target_key: str) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_grape_context_target SET publish_state='ok', publish_attempts=0, "
            "publish_next_retry_at=0, last_error='', updated_at=? WHERE target_key=?",
            (_utc_now(), target_key))
        db.commit()


def _decode_aggregate_state(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_aggregate_state(c, target_key: str, state: dict[str, Any]) -> None:
    c.execute(
        "UPDATE grape_t_grape_context_target SET aggregate_state_json=?, updated_at=? "
        "WHERE target_key=?",
        (json.dumps(state, ensure_ascii=False), _utc_now(), target_key))


def _upsert_pending_cursor(c, item: dict[str, Any], min_interval: float, now: float) -> None:
    c.execute(
        "SELECT id, state, updated_at FROM grape_t_grape_context_unit "
        "WHERE target_key=? AND kind=? AND unit_key=?",
        (item["target_key"], item["kind"], item["unit_key"]))
    existing = _row(c)
    if not existing:
        c.execute(
            "INSERT INTO grape_t_grape_context_unit "
            "(id, target_key, kind, unit_key, state, force_flag, source_ref_json, source_hash, "
            " attempts, next_retry_at, generated_json, files_json, aggregate_delta_json, "
            " last_error, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item["id"], item["target_key"], item["kind"], item["unit_key"],
             "pending", 1 if item.get("force") else 0, item.get("source_ref_json", "{}"),
             "", 0, 0.0, "", "", "", "", now, now))
        return
    state = str(existing.get("state") or "")
    updated = float(existing.get("updated_at") or 0)
    force = bool(item.get("force"))
    if not force and state in ("pending", "failed") and min_interval > 0 \
            and now - updated < float(min_interval):
        return
    if force:
        c.execute(
            "UPDATE grape_t_grape_context_unit SET state='pending', force_flag=1, "
            "source_ref_json=?, source_hash='', attempts=0, next_retry_at=0, "
            "generated_json='', files_json='', aggregate_delta_json='', "
            "last_error='', updated_at=? WHERE id=?",
            (item.get("source_ref_json", "{}"), now, existing["id"]))
    else:
        c.execute(
            "UPDATE grape_t_grape_context_unit SET state='pending', force_flag=0, "
            "source_ref_json=?, attempts=0, next_retry_at=0, "
            "last_error='', updated_at=? WHERE id=?",
            (item.get("source_ref_json", "{}"), now, existing["id"]))


def grape_context_queue_upsert_pending(item: dict[str, Any], min_interval: float,
                                       now: float) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        for attempt in range(2):
            try:
                _upsert_pending_cursor(c, item, min_interval, now)
                db.commit()
                return
            except Exception:
                db.rollback()
                if attempt == 1:
                    raise


def grape_context_queue_upsert_evolution(items: list[dict[str, Any]], target_key: str,
                                         fingerprint: str, min_interval: float,
                                         now: float) -> int:
    if not items or not fingerprint:
        return 0
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            c.execute(
                "UPDATE grape_t_grape_context_target SET evolution_fingerprint=?, updated_at=? "
                "WHERE target_key=? AND evolution_fingerprint<>?",
                (fingerprint, now, target_key, fingerprint))
            if not c.rowcount:
                db.rollback()
                return 0
            for item in items:
                _upsert_pending_cursor(c, item, min_interval, now)
            db.commit()
            return len(items)
        except Exception:
            db.rollback()
            raise


_UNIT_COLS = (
    "id, target_key, kind, unit_key, state, force_flag AS is_force, source_ref_json, source_hash, "
    "attempts, next_retry_at, generated_json, files_json, aggregate_delta_json, "
    "last_error, created_at, updated_at"
)


def grape_context_queue_claim_due(target_key: str | None, now: float,
                                  lease_seconds: float = 300.0) -> dict[str, Any] | None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        sql = f"SELECT {_UNIT_COLS} FROM grape_t_grape_context_unit " \
              "WHERE state IN ('pending','failed') AND next_retry_at <= ?"
        args: list[Any] = [float(now)]
        if target_key:
            sql += " AND target_key=?"
            args.append(target_key)
        sql += " ORDER BY next_retry_at ASC, updated_at ASC, id ASC LIMIT 1"
        for _ in range(5):
            c.execute(sql, tuple(args))
            row = _row(c)
            if not row:
                return None
            old_next = row.get("next_retry_at")
            new_next = float(now) + max(1.0, float(lease_seconds))
            c.execute(
                "UPDATE grape_t_grape_context_unit SET next_retry_at=?, updated_at=? "
                "WHERE id=? AND state=? AND next_retry_at=?",
                (new_next, float(now), row["id"], row["state"], old_next))
            if c.rowcount:
                db.commit()
                row["next_retry_at"] = new_next
                return row
            db.rollback()
        return None


def grape_context_queue_mark_ready(item_id: str, source_hash: str, generated_json: str,
                                   files_json: str, aggregate_delta_json: str,
                                   now: float, lease: float | None = None) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        sql = (
            "UPDATE grape_t_grape_context_unit SET state='ready', force_flag=0, source_hash=?, "
            "generated_json=?, files_json=?, aggregate_delta_json=?, attempts=0, "
            "next_retry_at=0, last_error='', updated_at=? WHERE id=?")
        args: list[Any] = [source_hash, generated_json, files_json, aggregate_delta_json,
                           float(now), item_id]
        if lease is not None:
            sql += " AND state IN ('pending','failed') AND next_retry_at=?"
            args.append(float(lease))
        c.execute(sql, tuple(args))
        db.commit()


def grape_context_queue_fail(item_id: str, attempts: int, next_retry_at: float,
                             error: str, now: float,
                             lease: float | None = None) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        sql = (
            "UPDATE grape_t_grape_context_unit SET state='failed', attempts=?, "
            "next_retry_at=?, last_error=?, generated_json='', files_json='', "
            "aggregate_delta_json='', updated_at=? WHERE id=?")
        args: list[Any] = [int(attempts), float(next_retry_at), _truncate(error),
                           float(now), item_id]
        if lease is not None:
            sql += " AND state IN ('pending','failed') AND next_retry_at=?"
            args.append(float(lease))
        c.execute(sql, tuple(args))
        db.commit()


def grape_context_queue_delete(item_id: str, lease: float | None = None) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        if lease is None:
            c.execute("DELETE FROM grape_t_grape_context_unit WHERE id=?", (item_id,))
        else:
            c.execute(
                "DELETE FROM grape_t_grape_context_unit WHERE id=? AND next_retry_at=?",
                (item_id, float(lease)))
        db.commit()


def grape_context_queue_delete_batch(item_ids: list[str]) -> None:
    if not item_ids:
        return
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        placeholders = ",".join(["?"] * len(item_ids))
        c.execute(
            "DELETE FROM grape_t_grape_context_unit "
            f"WHERE state='ready' AND id IN ({placeholders})",
            tuple(item_ids))
        db.commit()


def grape_context_queue_list_ready(target_key: str | None = None,
                                   limit: int = 50) -> list[dict[str, Any]]:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        sql = f"SELECT {_UNIT_COLS} FROM grape_t_grape_context_unit WHERE state='ready'"
        args: list[Any] = []
        if target_key:
            sql += " AND target_key=?"
            args.append(target_key)
        sql += " ORDER BY updated_at ASC LIMIT ?"
        args.append(max(1, int(limit)))
        c.execute(sql, tuple(args))
        return _rows(c)


def grape_context_queue_aggregate_due(target_key: str, kind: str,
                                      now: float) -> dict[str, Any] | None:
    row = grape_context_target_get(target_key)
    if not row:
        return None
    state = _decode_aggregate_state(row.get("aggregate_state_json") or "{}")
    entry = state.get(kind)
    if not isinstance(entry, dict):
        entry = {"last_run_at": 0.0, "next_due_at": 0.0}
        state[kind] = entry
    if float(entry.get("next_due_at") or 0) <= float(now):
        return {"target_key": target_key, "kind": kind,
                "last_run_at": float(entry.get("last_run_at") or 0),
                "next_due_at": float(entry.get("next_due_at") or 0)}
    return None


def _update_aggregate_schedule(target_key: str, kind: str, *,
                               last_run_at: float | None = None,
                               next_due_at: float | None = None) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute("SELECT aggregate_state_json FROM grape_t_grape_context_target WHERE target_key=?",
                  (target_key,))
        row = _row(c)
        if not row:
            return
        state = _decode_aggregate_state(row.get("aggregate_state_json") or "{}")
        entry = state.get(kind) if isinstance(state.get(kind), dict) else {}
        entry = dict(entry or {})
        if last_run_at is not None:
            entry["last_run_at"] = float(last_run_at)
        if next_due_at is not None:
            entry["next_due_at"] = float(next_due_at)
        state[kind] = entry
        _save_aggregate_state(c, target_key, state)
        db.commit()


def grape_context_queue_mark_aggregate_done(target_key: str, kind: str, now: float,
                                            next_due_at: float) -> None:
    _update_aggregate_schedule(target_key, kind, last_run_at=now, next_due_at=next_due_at)


def grape_context_queue_request_aggregate(target_key: str, kind: str, now: float) -> None:
    _update_aggregate_schedule(target_key, kind, next_due_at=now)


def grape_context_queue_defer_aggregate(target_key: str, kind: str, next_due_at: float) -> None:
    _update_aggregate_schedule(target_key, kind, next_due_at=next_due_at)


def grape_context_queue_stats() -> dict[str, dict[str, float]]:
    from src.kernel.owner_db import db_pair

    states = ("pending", "failed", "ready")
    out = {state: {"count": 0, "oldest_updated_at": 0.0} for state in states}
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT state, COUNT(*), MIN(updated_at) FROM grape_t_grape_context_unit "
            "WHERE state IN ('pending','failed','ready') GROUP BY state")
        for row in c.fetchall() or []:
            state = str(row[0] or "")
            if state in out:
                out[state] = {
                    "count": int(row[1] or 0),
                    "oldest_updated_at": float(row[2] or 0),
                }
    return out


def _webhook_event(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": row.get("id", ""),
        "repo_key": row.get("repo_key", ""),
        "provider": row.get("provider", ""),
        "event_header": row.get("event_header", ""),
        "delivery_id": row.get("delivery_id", ""),
        "payload_json": row.get("payload_json", ""),
        "state": row.get("state", ""),
        "attempts": int(row.get("attempts") or 0),
        "next_retry_at": float(row.get("next_retry_at") or 0),
        "last_error": row.get("last_error", ""),
    }


def _configured_repo_key(source: Any) -> str:
    if not isinstance(source, dict):
        return ""
    provider = str(source.get("provider") or "").strip().lower()
    owner = str(source.get("owner") or "").strip().lower()
    repo = str(source.get("repo") or "").strip().lower()
    if not provider or not owner or not repo:
        return ""
    return f"{provider}:{owner}/{repo}"


def grape_context_configured_repo_keys() -> list[str]:
    keys: set[str] = set()
    for target in grape_context_target_list(enabled_only=True):
        try:
            sources = json.loads(target.get("sources_json") or "[]")
        except Exception:
            continue
        for source in sources if isinstance(sources, list) else []:
            key = _configured_repo_key(source)
            if key:
                keys.add(key)
    return sorted(keys)


def grape_context_webhook_enqueue(repo_key: str, provider: str, event_header: str,
                                  delivery_id: str, payload_json: str) -> dict[str, Any]:
    import time

    from src.kernel.id_gen import uuid7_str
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    now = time.time()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT id, state FROM grape_t_grape_context_webhook "
            "WHERE repo_key=? AND delivery_id=?", (repo_key, delivery_id))
        existing = _row(c)
        if existing:
            return {"id": str(existing.get("id") or ""), "duplicate": True}
        event_id = uuid7_str()
        try:
            c.execute(
                "INSERT INTO grape_t_grape_context_webhook "
                "(id, repo_key, provider, event_header, delivery_id, payload_json, "
                " state, attempts, next_retry_at, last_error, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (event_id, repo_key, provider or "", event_header or "",
                 delivery_id, payload_json, "pending", 0, 0.0, "", now, now))
            db.commit()
        except Exception:
            db.rollback()
            c.execute(
                "SELECT id FROM grape_t_grape_context_webhook "
                "WHERE repo_key=? AND delivery_id=?", (repo_key, delivery_id))
            existing = _row(c)
            if not existing:
                raise
            return {"id": str(existing.get("id") or ""), "duplicate": True}
    return {"id": event_id, "duplicate": False}


def grape_context_webhook_claim(now: float,
                                lease_seconds: float = 900.0) -> dict[str, Any] | None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        for _ in range(5):
            c.execute(
                "SELECT id, repo_key, provider, event_header, delivery_id, payload_json, "
                "state, attempts, next_retry_at, last_error, created_at, updated_at "
                "FROM grape_t_grape_context_webhook "
                "WHERE state IN ('pending','failed','processing') AND next_retry_at <= ? "
                "ORDER BY created_at ASC, id ASC LIMIT 1", (float(now),))
            row = _row(c)
            if not row:
                return None
            lease = float(now) + max(1.0, float(lease_seconds))
            c.execute(
                "UPDATE grape_t_grape_context_webhook SET state='processing', "
                "next_retry_at=?, updated_at=? "
                "WHERE id=? AND state=? AND next_retry_at=?",
                (lease, float(now), row["id"], row["state"], row.get("next_retry_at")))
            if c.rowcount:
                db.commit()
                row["state"] = "processing"
                row["next_retry_at"] = lease
                return _webhook_event(row)
            db.rollback()
        return None


def grape_context_webhook_finish(event_id: str, lease: float) -> None:
    import time

    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_grape_context_webhook SET state='consumed', "
            "payload_json='', last_error='', updated_at=? "
            "WHERE id=? AND state='processing' AND next_retry_at=?",
            (time.time(), str(event_id), float(lease)))
        db.commit()


def grape_context_webhook_purge(cutoff: float) -> int:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(
            "DELETE FROM grape_t_grape_context_webhook "
            "WHERE state='consumed' AND updated_at < ?", (float(cutoff),))
        deleted = int(c.rowcount or 0)
        db.commit()
    return deleted


def grape_context_webhook_fail(event_id: str, attempts: int, next_retry_at: float,
                               error: str, lease: float, now: float) -> None:
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_grape_context_webhook SET state='failed', attempts=?, "
            "next_retry_at=?, last_error=?, updated_at=? "
            "WHERE id=? AND state='processing' AND next_retry_at=?",
            (int(attempts), float(next_retry_at), _truncate(error), float(now),
             str(event_id), float(lease)))
        db.commit()
