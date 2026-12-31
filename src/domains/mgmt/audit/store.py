from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable

from src.domains.mgmt.audit.serial import (
    AUDIT_WRITE_RETRIES,
    acquire_audit_serial,
    audit_dialect,
    release_audit_serial,
    sleep_audit_retry,
)
from src.kernel.audit.chain import compute_hash
from src.kernel.audit.mask import mask_detail_payload, subject_ref
from src.kernel.audit.metrics import inc as _inc, observe as _observe
from src.kernel.audit.model import AuditEvent
from src.kernel.ddl_safety import table_columns as _table_columns

TABLE = "audit_logs"
HASH_VERSION = 2
_MAX_ROWS_PER_STATEMENT = 200
_INSERT_BATCH_MAX_BYTES = 512 * 1024
log = logging.getLogger("devops-bot")

_LEGACY_COLUMNS = frozenset({
    "seq", "event_type", "user_id", "operator_id", "ip", "detail",
    "prev_hash", "curr_hash", "created_at",
})

_V2_COLUMNS = {
    "ts_utc": "CHAR(24) DEFAULT ''",
    "trace_id": "CHAR(32) DEFAULT ''",
    "span_id": "CHAR(16) DEFAULT ''",
    "request_id": "VARCHAR(64) DEFAULT ''",
    "method": "VARCHAR(8) DEFAULT ''",
    "route": "VARCHAR(255) DEFAULT ''",
    "operation_id": "VARCHAR(128) DEFAULT ''",
    "status": "SMALLINT DEFAULT 0",
    "result": "VARCHAR(16) DEFAULT ''",
    "duration_ms": "INTEGER DEFAULT 0",
    "actor_type": "VARCHAR(16) DEFAULT ''",
    "actor_id": "TEXT DEFAULT ''",
    "subject_id": "TEXT DEFAULT ''",
    "target_type": "VARCHAR(32) DEFAULT ''",
    "target_id": "VARCHAR(512) DEFAULT ''",
    "repo_key": "VARCHAR(191) DEFAULT ''",
    "error_code": "VARCHAR(64) DEFAULT ''",
    "source": "VARCHAR(32) DEFAULT ''",
    "event_uid": "CHAR(32) DEFAULT ''",
    "user_agent": "VARCHAR(191) DEFAULT ''",
    "domain": "VARCHAR(16) DEFAULT ''",
    "op_type": "VARCHAR(16) DEFAULT ''",
    "hash_version": "SMALLINT DEFAULT 1",
}

_ADMIN_VIEW = "audit_logs_admin_v"
_ADMIN_VIEW_SQL = """
SELECT
    id, seq, event_uid, event_type, domain, actor_id, actor_type,
    operator_id, subject_id, op_type, target_type, target_id, repo_key,
    ip, method, route, operation_id, status, result, duration_ms,
    error_code, source, user_agent, trace_id, span_id, request_id,
    ts_utc, created_at, hash_version, detail, prev_hash, curr_hash
FROM audit_logs
"""


def _columns(conn, dialect: str = "sqlite") -> set[str]:
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT * FROM {TABLE} LIMIT 1")
        return {d[0] for d in (cur.description or [])}
    finally:
        cur.close()


def _is_duplicate(exc: Exception) -> bool:
    code = getattr(exc, "args", (None,))[0]
    if code in (1050, 1060, 1061):
        return True
    text = str(exc).lower()
    return "duplicate column" in text or "already exists" in text or "duplicate key name" in text


def missing_v2_columns(conn, dialect: str = "sqlite") -> list[str]:
    try:
        cur = conn.cursor()
        try:
            existing = set(_table_columns(cur, TABLE))
        finally:
            cur.close()
    except Exception:
        existing = set()
    return [name for name in _V2_COLUMNS if name not in existing]


def ensure_schema(conn, dialect: str = "sqlite") -> list[str]:
    cur = conn.cursor()
    try:
        if dialect == "mysql":
            cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                seq BIGINT NOT NULL UNIQUE,
                event_type VARCHAR(64) NOT NULL,
                user_id TEXT,
                operator_id VARCHAR(512) NOT NULL DEFAULT '0',
                ip VARCHAR(255) DEFAULT '',
                detail TEXT,
                prev_hash VARCHAR(64) DEFAULT '',
                curr_hash VARCHAR(64) DEFAULT '',
                created_at VARCHAR(32) DEFAULT '',
                hash_version SMALLINT DEFAULT 1
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        else:
            cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                seq          INTEGER NOT NULL UNIQUE,
                event_type   VARCHAR(64) NOT NULL,
                user_id      TEXT DEFAULT 0,
                operator_id  VARCHAR(512) NOT NULL DEFAULT '0',
                ip           VARCHAR(255) DEFAULT '',
                detail       TEXT DEFAULT '{{}}',
                prev_hash    VARCHAR(64) DEFAULT '',
                curr_hash    VARCHAR(64) DEFAULT '',
                created_at   TEXT DEFAULT (datetime('now'))
            )""")
        existing = _columns(conn, dialect)
        added = []
        for name, ddl in _V2_COLUMNS.items():
            if name in existing:
                continue
            try:
                cur.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {ddl}")
                added.append(name)
            except Exception as exc:
                if not _is_duplicate(exc):
                    raise
        if dialect == "mysql":
            cur.execute("SELECT DISTINCT INDEX_NAME FROM information_schema.statistics "
                        "WHERE table_schema=DATABASE() AND table_name=?", (TABLE,))
            indexes = {r[0] for r in cur.fetchall()}
        else:
            cur.execute(f"SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='{TABLE}'")
            indexes = {r[0] for r in cur.fetchall()}
        created_at_col = "created_at(24)" if dialect == "mysql" else "created_at"
        wanted = {"seq": ("seq",), "trace_id": ("trace_id",), "request_id": ("request_id",),
                  "created_at": (created_at_col,), "event_uid": ("event_uid",),
                  "target_id": ("target_id",),
                  "target": ("target_type", "target_id"),
                  "domain": ("domain", created_at_col),
                  "event_type": ("event_type",), "operation_id": ("operation_id",),
                  "route": ("route",)}
        for suffix, cols in wanted.items():
            name = f"idx_{TABLE}_{suffix}"
            if name in indexes:
                continue
            try:
                cur.execute(f"CREATE INDEX {name} ON {TABLE} ({', '.join(cols)})")
            except Exception as exc:
                if not _is_duplicate(exc):
                    raise
        if dialect == "mysql":
            cur.execute("SELECT 1 FROM information_schema.views "
                        "WHERE table_schema=DATABASE() AND table_name=?", (_ADMIN_VIEW,))
            if cur.fetchone() is None:
                try:
                    cur.execute(f"CREATE VIEW {_ADMIN_VIEW} AS {_ADMIN_VIEW_SQL}")
                except Exception as exc:
                    if not _is_duplicate(exc):
                        raise
        else:
            cur.execute(f"CREATE VIEW IF NOT EXISTS {_ADMIN_VIEW} AS {_ADMIN_VIEW_SQL}")
        conn.commit()
        return added
    finally:
        cur.close()


class _BaseStore:
    def write(self, event: AuditEvent) -> None:
        raise NotImplementedError

    def flush(self) -> int:
        return 0

    def stats(self) -> dict[str, int]:
        return {}

    def close(self) -> None:
        pass


class MemoryStore(_BaseStore):

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._seq = 0
        self._last_hash = ""
        self.failures = 0

    def write(self, event: AuditEvent) -> None:
        row = self._prepare(event)
        self.rows.append(row)

    def _prepare(self, event: AuditEvent) -> dict[str, Any]:
        row = event.to_row()
        row["seq"] = self._seq + 1
        row["hash_version"] = HASH_VERSION
        row["prev_hash"] = self._last_hash
        row["curr_hash"] = compute_hash(HASH_VERSION, row, self._last_hash)
        self._seq = row["seq"]
        self._last_hash = row["curr_hash"]
        return row


class AuditStore(_BaseStore):

    def __init__(self, conn, *, lock=None, dialect: str = "sqlite",
                 hmac_secret: bytes | None = None, spool_dir: str = "",
                 mask: Callable[[Any], Any] | None = None,
                 on_error: Callable[[str, Exception], None] | None = None) -> None:
        self._conn = conn
        self._lock = lock or threading.RLock()
        self._advisory_depth = 0
        self._dialect = str(dialect or audit_dialect(conn) or "sqlite")
        self._hmac_secret = hmac_secret
        self._spool_dir = spool_dir
        self._on_error = on_error
        self._mask = mask or (lambda payload: mask_detail_payload(payload, hmac_secret=self._hmac_secret))
        self._seq = 0
        self._last_hash = ""
        self._written = 0
        self._failed = 0
        self._spooled = 0
        self._table_cols: set[str] | None = None
        self._refresh_head()

    @contextmanager
    def _chain_lock(self):
        """与 log_audit 共用 serial.py 串行锁：MySQL GET_LOCK / SQLite BEGIN IMMEDIATE。"""
        if self._advisory_depth > 0:
            self._advisory_depth += 1
            try:
                yield
            finally:
                self._advisory_depth -= 1
            return
        self._dialect = acquire_audit_serial(self._conn, self._dialect)
        self._advisory_depth = 1
        try:
            yield
        finally:
            self._advisory_depth = 0
            release_audit_serial(self._conn, self._dialect)

    def _read_tail_unlocked(self) -> tuple[int, str]:
        cur = self._conn.cursor()
        try:
            cur.execute(f"SELECT seq, curr_hash FROM {TABLE} ORDER BY seq DESC LIMIT 1")
            row = cur.fetchone()
            return (int(row[0]), str(row[1] or "")) if row else (0, "")
        finally:
            cur.close()

    def _sync_tail_unlocked(self) -> None:
        self._seq, self._last_hash = self._read_tail_unlocked()
        self._head_ready = True

    def _begin_serial_unlocked(self) -> None:
        self._dialect = acquire_audit_serial(self._conn, self._dialect)

    def _end_serial_unlocked(self) -> None:
        release_audit_serial(self._conn, self._dialect)

    def _finish_serial_without_writes_unlocked(self) -> None:
        # SQLite acquire runs BEGIN IMMEDIATE; an empty batch must still end it.
        if str(getattr(self, "_dialect", "") or "").lower() == "sqlite":
            self._rollback()
        self._end_serial_unlocked()

    def _available_columns(self) -> set[str]:
        if self._table_cols is not None:
            return self._table_cols
        cols: set[str] = set()
        failure: Exception | None = None
        try:
            cur = self._conn.cursor()
            try:
                cur.execute(f"SELECT * FROM {TABLE} LIMIT 1")
                cols = {d[0] for d in (cur.description or []) if d and d[0]}
                if not cols:
                    cols = {c for c in _table_columns(cur, TABLE) if c}
            finally:
                cur.close()
        except Exception as exc:
            failure = exc
            cols = set()
        if cols:
            self._table_cols = cols
            return cols
        err = failure or RuntimeError("audit_logs returned no columns")
        _inc("errors", {"phase": "audit_columns_probe"})
        log.warning(f"audit_logs column probe failed, writes fail-closed: {err}")
        if self._on_error:
            try:
                self._on_error("audit_columns_probe_failed", err)
            except Exception:
                pass
        return set()

    def _refresh_head(self) -> bool:
        try:
            with self._lock:
                cur = self._conn.cursor()
                cur.execute(f"SELECT seq, curr_hash FROM {TABLE} ORDER BY seq DESC LIMIT 1")
                row = cur.fetchone()
                cur.close()
            self._seq, self._last_hash = (int(row[0]), row[1] or "") if row else (0, "")
            self._head_ready = True
            return True
        except Exception as exc:
            self._head_ready = False
            _inc("errors", {"phase": "head_refresh"})
            log.warning(f"audit chain head refresh failed, writes fail-closed: {exc}")
            if self._on_error:
                try:
                    self._on_error("audit_head_refresh_failed", exc)
                except Exception:
                    pass
            return False

    def write(self, event: AuditEvent) -> None:
        prepared = self._prepare_event(event)
        self._write_prepared(prepared, event.event_type, event.domain or "")

    def _write_prepared(self, prepared: dict[str, Any], event_type: str,
                        domain: str, *, dedupe_uid: str = "") -> bool:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        started = time.perf_counter()
        with feature_span("audit.store_write", {
            "audit.event_type": event_type,
            "audit.domain": domain,
        }), feature_profile({"feature": "audit", "operation": "store_write"}):
            with self._lock:
                if dedupe_uid and self._has_event_uid_unlocked(dedupe_uid):
                    return False
                if not self._head_ready and not self._refresh_head():
                    self._failed += 1
                    _inc("write", {"result": "chain_unavailable"})
                    self._spool(prepared)
                    _observe("duration", time.perf_counter() - started, {"phase": "store_write"})
                    return True
                row = prepared
                for attempt in range(AUDIT_WRITE_RETRIES):
                    locked = False
                    try:
                        self._begin_serial_unlocked()
                        locked = True
                        self._sync_tail_unlocked()
                        row = self._rechain(prepared)
                        self._insert(row)
                        self._end_serial_unlocked()
                        locked = False
                        self._written += 1
                        _inc("write", {"result": "ok"})
                        _observe("duration", time.perf_counter() - started, {"phase": "store_write"})
                        return True
                    except Exception as exc:
                        self._rollback()
                        if locked:
                            self._end_serial_unlocked()
                        _inc("write", {"result": "retry"})
                        if attempt < AUDIT_WRITE_RETRIES - 1:
                            sleep_audit_retry(attempt)
                            continue
                        self._failed += 1
                        _inc("write", {"result": "failed"})
                        if self._on_error:
                            try:
                                self._on_error("audit_write_failed", exc)
                            except Exception:
                                pass
                        self._spool(row)
                        _observe("duration", time.perf_counter() - started, {"phase": "store_write"})
                        return True
                self._failed += 1
                _inc("write", {"result": "failed"})
                self._spool(prepared)
                _observe("duration", time.perf_counter() - started, {"phase": "store_write"})
                return True

    def _prepare_event(self, event: AuditEvent) -> dict[str, Any]:
        detail = self._mask(dict(event.detail or {}))
        if event.target.type == "user" and event.subject_id:
            ref = subject_ref(event.subject_id, self._hmac_secret)
            if ref:
                detail.setdefault("subject_ref", ref)
        row = event.to_row()
        row["detail"] = detail
        from src.kernel.audit.privacy import protect_row

        return protect_row(row)

    def write_once(self, event: AuditEvent) -> bool:
        prepared = self._prepare_event(event)
        return self._write_prepared(prepared, event.event_type, event.domain or "",
                                    dedupe_uid=event.event_uid or "")

    def write_batch(self, events: list[AuditEvent]) -> tuple[int, int]:
        if not events:
            return 0, 0
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        started = time.perf_counter()
        prepared = [self._prepare_event(event) for event in events]
        with feature_span("audit.store_write_batch", {
            "audit.batch": len(events),
        }), feature_profile({"feature": "audit", "operation": "store_write_batch"}):
            with self._lock:
                uids = {event.event_uid for event in events if event.event_uid}
                pending: list[tuple[AuditEvent, dict[str, Any], str]] = []
                duplicates = 0
                seen: set[str] = set()
                locked = False
                try:
                    self._begin_serial_unlocked()
                    locked = True
                    self._sync_tail_unlocked()
                    existing = self._existing_event_uids_unlocked(uids)
                    for event, row in zip(events, prepared):
                        uid = event.event_uid or ""
                        if uid and (uid in existing or uid in seen):
                            duplicates += 1
                            continue
                        if uid:
                            seen.add(uid)
                        pending.append((event, row, uid))
                    if not pending:
                        self._finish_serial_without_writes_unlocked()
                        locked = False
                        return 0, duplicates
                    chained = self._chain_rows([row for _event, row, _uid in pending])
                    self._insert_rows(chained, commit=True)
                    self._seq = int(chained[-1]["seq"])
                    self._last_hash = str(chained[-1]["curr_hash"] or "")
                    self._written += len(chained)
                    self._end_serial_unlocked()
                    locked = False
                    _inc("write", {"result": "ok"})
                    _observe("duration", time.perf_counter() - started, {"phase": "store_write_batch"})
                    return len(chained), duplicates
                except Exception:
                    self._rollback()
                    if locked:
                        self._end_serial_unlocked()
                applied = 0
                for event, row, uid in (pending or [(e, r, e.event_uid or "")
                                                    for e, r in zip(events, prepared)]):
                    if self._write_prepared(row, event.event_type, event.domain or "",
                                            dedupe_uid=uid):
                        applied += 1
                    else:
                        duplicates += 1
                return applied, duplicates

    def _rechain(self, row: dict[str, Any]) -> dict[str, Any]:
        row = dict(row)
        available = self._available_columns()
        if not available:
            raise RuntimeError("audit_logs columns unavailable")
        version = HASH_VERSION if set(_V2_COLUMNS).issubset(available) else 1
        row["seq"] = self._seq + 1
        row["hash_version"] = version
        row["prev_hash"] = self._last_hash
        row["curr_hash"] = compute_hash(version, row, self._last_hash)
        return row

    def _chain_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按当前链头一次性为整批行分配 seq/prev_hash/curr_hash（不落库）。"""
        available = self._available_columns()
        if not available:
            raise RuntimeError("audit_logs columns unavailable")
        version = HASH_VERSION if set(_V2_COLUMNS).issubset(available) else 1
        seq = self._seq
        last_hash = self._last_hash
        chained: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            seq += 1
            item["seq"] = seq
            item["hash_version"] = version
            item["prev_hash"] = last_hash
            item["curr_hash"] = compute_hash(version, item, last_hash)
            last_hash = item["curr_hash"]
            chained.append(item)
        return chained

    def _insert_rows(self, rows: list[dict[str, Any]], *, commit: bool = True) -> None:
        """多行 INSERT（按方言参数上限/包大小分片），把一批写入从 N 次往返压到 1~2 次。"""
        if not rows:
            return
        available = self._available_columns()
        if not available:
            raise RuntimeError("audit_logs columns unavailable")
        cols = [c for c in rows[0] if c in available]
        if not cols:
            raise RuntimeError("audit_logs columns unavailable")
        max_params = 30000 if self._dialect == "mysql" else 900
        rows_per_stmt = max(1, min(_MAX_ROWS_PER_STATEMENT, max_params // len(cols)))
        row_placeholder = "(" + ",".join("?" for _ in cols) + ")"
        cur = self._conn.cursor()
        try:
            with self._lock:
                batch_rows: list[dict[str, Any]] = []
                batch_params: list[Any] = []
                batch_bytes = 0

                def _flush() -> None:
                    nonlocal batch_rows, batch_params, batch_bytes
                    if not batch_rows:
                        return
                    sql = (f"INSERT INTO {TABLE} ({','.join(cols)}) VALUES "
                           + ",".join(row_placeholder for _ in batch_rows))
                    cur.execute(sql, tuple(batch_params))
                    batch_rows = []
                    batch_params = []
                    batch_bytes = 0

                for row in rows:
                    params = [_encode(row[c]) for c in cols]
                    size = sum(len(p) if isinstance(p, str) else 16 for p in params)
                    if batch_rows and (len(batch_rows) >= rows_per_stmt
                                       or batch_bytes + size > _INSERT_BATCH_MAX_BYTES):
                        _flush()
                    batch_rows.append(row)
                    batch_params.extend(params)
                    batch_bytes += size
                _flush()
                if commit:
                    self._conn.commit()
        finally:
            cur.close()

    def _insert(self, row: dict[str, Any], *, commit: bool = True) -> None:
        available = self._available_columns()
        if not available:
            raise RuntimeError("audit_logs columns unavailable")
        allowed = available
        cols = [c for c in row if c in allowed]
        placeholders = ",".join("?" for _ in cols)
        sql = (f"INSERT INTO {TABLE} ({','.join(cols)}) VALUES ({placeholders})")
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute(sql, tuple(_encode(row[c]) for c in cols))
            finally:
                cur.close()
            if commit:
                self._conn.commit()
        self._seq = int(row["seq"])
        self._last_hash = row["curr_hash"]

    def _rollback(self) -> None:
        self._table_cols = None
        try:
            self._conn.rollback()
        except Exception:
            pass

    def _spool(self, row: dict[str, Any]) -> None:
        if not self._spool_dir:
            return
        try:
            os.makedirs(self._spool_dir, exist_ok=True)
            path = os.path.join(self._spool_dir, "audit_spool.jsonl")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._spooled += 1
        except Exception as exc:
            _inc("write", {"result": "spool_failed"})
            if self._on_error:
                try:
                    self._on_error("audit_spool_write_failed", exc)
                except Exception:
                    pass

    def replay_spool(self) -> int:
        if not self._spool_dir:
            return 0
        path = os.path.join(self._spool_dir, "audit_spool.jsonl")
        if not os.path.exists(path):
            return 0
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span("audit.spool_replay", {"audit.spool": "local"}), \
                feature_profile({"feature": "audit", "operation": "spool_replay"}):
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.readlines()
            except OSError:
                return 0
            valid: list[tuple[str, AuditEvent, dict[str, Any]]] = []
            kept: list[str] = []
            for line in lines:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                    event = AuditEvent.from_row(row)
                    prepared_row = self._prepare_event(event)
                    for _k in ("created_at", "ts_utc"):
                        if row.get(_k):
                            prepared_row[_k] = row[_k]
                    valid.append((text, event, prepared_row))
                except Exception:
                    kept.append(text)
            if not valid:
                self._spooled = len(kept)
                return 0
            replayed = 0
            pending: list[tuple[str, AuditEvent, dict[str, Any], str]] = []
            locked = False
            with self._lock:
                try:
                    self._begin_serial_unlocked()
                    locked = True
                    self._sync_tail_unlocked()
                    uids = {event.event_uid for _text, event, _row in valid if event.event_uid}
                    existing = self._existing_event_uids_unlocked(uids)
                    seen: set[str] = set()
                    for text, event, row in valid:
                        uid = event.event_uid or ""
                        if uid and (uid in existing or uid in seen):
                            replayed += 1
                            continue
                        if uid:
                            seen.add(uid)
                        pending.append((text, event, row, uid))
                    if pending:
                        chained = self._chain_rows([row for _text, _event, row, _uid in pending])
                        self._insert_rows(chained, commit=True)
                        self._seq = int(chained[-1]["seq"])
                        self._last_hash = str(chained[-1]["curr_hash"] or "")
                        self._written += len(chained)
                        replayed += len(chained)
                        self._end_serial_unlocked()
                    else:
                        self._finish_serial_without_writes_unlocked()
                    locked = False
                except Exception:
                    self._rollback()
                    if locked:
                        self._end_serial_unlocked()
                    self._spooled = len(kept) + len(valid)
                    _inc("write", {"result": "replay_failed"})
                    return 0
            if kept:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    for line in kept:
                        fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            elif os.path.exists(path):
                os.remove(path)
            self._spooled = len(kept)
            _inc("write", {"result": "replayed"})
            return replayed

    def refresh(self) -> None:
        self._refresh_head()

    def _has_event_uid_unlocked(self, event_uid: str) -> bool:
        if "event_uid" not in self._available_columns():
            return False
        cur = self._conn.cursor()
        try:
            cur.execute(f"SELECT 1 FROM {TABLE} WHERE event_uid = ? LIMIT 1", (event_uid,))
            return cur.fetchone() is not None
        finally:
            cur.close()

    def _existing_event_uids_unlocked(self, uids: set[str]) -> set[str]:
        if not uids or "event_uid" not in self._available_columns():
            return set()
        ordered = sorted(uids)
        placeholders = ",".join("?" for _ in ordered)
        cur = self._conn.cursor()
        try:
            cur.execute(
                f"SELECT event_uid FROM {TABLE} WHERE event_uid IN ({placeholders})",
                tuple(ordered),
            )
            return {str(row[0]) for row in cur.fetchall() if row and row[0]}
        finally:
            cur.close()

    def has_event_uid(self, event_uid: str) -> bool:
        if not event_uid:
            return False
        with self._lock:
            try:
                return self._has_event_uid_unlocked(event_uid)
            except Exception:
                return False

    def stats(self) -> dict[str, int]:
        return {"written": self._written, "failed": self._failed, "spooled": self._spooled}


def _encode(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return value
