import base64
import os
import sqlite3
import threading
import time
import uuid

import pytest

from src.domains.mgmt.audit import queue as audit_queue
from src.domains.mgmt.audit.queue import drain_once
from src.domains.mgmt.audit.retention import cleanup
from src.domains.mgmt.audit.store import AuditStore, ensure_schema
from src.kernel.audit.chain import verify_chain
from src.kernel.audit.model import AuditEvent
from src.kernel.audit.model import Actor, Target
from src.kernel.audit.queue import enqueue_row, queue_path

os.environ.setdefault(
    "GRAPE_AUDIT_ENCRYPTION_KEY",
    base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode(),
)


def _store(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "audit.db"), check_same_thread=False)
    ensure_schema(conn, "sqlite")
    return conn, AuditStore(conn, dialect="sqlite")


class _FakeMySQLCursor:
    def __init__(self, state):
        self.state = state
        self.description = None
        self._one = None
        self._all = []

    def execute(self, sql, params=None):
        self.state["queries"].append((sql, params))
        normalized = sql.strip().upper()
        if normalized.startswith("SELECT * FROM AUDIT_LOGS LIMIT"):
            self.description = [(name,) for name in self.state["columns"]]
        elif "INFORMATION_SCHEMA.VIEWS" in normalized:
            self._one = (1,) if self.state["view_exists"] else None
        elif "INFORMATION_SCHEMA.STATISTICS" in normalized:
            self._all = []
        elif normalized.startswith("CREATE VIEW") and self.state["create_error"] is not None:
            raise self.state["create_error"]
        return None

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all

    def close(self):
        pass


class _FakeMySQLConnection:
    def __init__(self, state):
        self.state = state

    def cursor(self):
        return _FakeMySQLCursor(self.state)

    def commit(self):
        self.state["commits"] += 1


def _mysql_state(view_exists=False, create_error=None):
    from src.domains.mgmt.audit.store import _V2_COLUMNS

    return {
        "queries": [],
        "view_exists": view_exists,
        "create_error": create_error,
        "columns": list(_V2_COLUMNS),
        "commits": 0,
    }


def test_mysql_view_bootstrap_creates_only_when_absent_and_tolerates_race():
    state = _mysql_state(view_exists=False)
    ensure_schema(_FakeMySQLConnection(state), "mysql")
    creates = [sql for sql, _ in state["queries"] if sql.upper().startswith("CREATE VIEW")]
    assert len(creates) == 1
    assert "audit_logs_admin_v" in creates[0]
    assert all("OR REPLACE" not in sql.upper() for sql, _ in state["queries"])
    assert state["commits"] == 1

    state = _mysql_state(view_exists=True)
    ensure_schema(_FakeMySQLConnection(state), "mysql")
    creates = [sql for sql, _ in state["queries"] if sql.upper().startswith("CREATE VIEW")]
    assert creates == []
    assert state["commits"] == 1

    state = _mysql_state(
        view_exists=False,
        create_error=RuntimeError(1050, "Table 'audit_logs_admin_v' already exists"),
    )
    ensure_schema(_FakeMySQLConnection(state), "mysql")
    assert state["commits"] == 1

    state = _mysql_state(
        view_exists=False,
        create_error=RuntimeError(1142, "CREATE VIEW command denied"),
    )
    with pytest.raises(RuntimeError):
        ensure_schema(_FakeMySQLConnection(state), "mysql")
    assert state["commits"] == 0


def test_audit_store_concurrent_chain(tmp_path):
    conn, store = _store(tmp_path)
    errors = []

    def worker():
        try:
            for _ in range(10):
                store.write(AuditEvent(
                    event_type="http_write", route="/api/concurrent-test",
                    method="POST", domain="mgmt", event_uid=uuid.uuid4().hex,
                ))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM audit_logs ORDER BY seq")]
    assert len(rows) == 40
    result = verify_chain(rows)
    assert result["ok"], result


def test_audit_retention_archives_and_cleans(tmp_path):
    conn, store = _store(tmp_path)
    store.write(AuditEvent(event_type="login_success", route="/api/auth/login",
                           method="POST", domain="mgmt", event_uid=uuid.uuid4().hex))
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1

    conn.execute("UPDATE audit_logs SET created_at='2000-01-01 00:00:00'")
    conn.commit()
    archive_dir = tmp_path / "archive"
    result = cleanup(conn, days=1, batch=100, dialect="sqlite",
                     archive_dir=str(archive_dir))
    assert result["deleted"] == 1
    assert result["archived"] == 1
    assert list(archive_dir.glob("audit_archive_*.jsonl"))
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0


def test_queue_drain_is_idempotent(tmp_path):
    conn, store = _store(tmp_path)
    spool = tmp_path / "spool"
    event = AuditEvent(event_type="login_success", route="/api/auth/login",
                       method="POST", domain="runtime", event_uid=uuid.uuid4().hex)
    assert enqueue_row(str(spool), "worker", event.to_row())
    first = drain_once(store, str(spool))
    assert first["applied"] == 1
    assert not list(spool.glob("audit_queue_*.jsonl"))

    assert enqueue_row(str(spool), "worker", event.to_row())
    second = drain_once(store, str(spool))
    assert second["duplicate"] == 1 and second["applied"] == 0


def test_queue_concurrent_append_during_drain_keeps_rows(tmp_path):
    conn, store = _store(tmp_path)
    spool = tmp_path / "spool"
    errors = []

    def producer():
        try:
            for _ in range(50):
                enqueue_row(str(spool), "event", AuditEvent(
                    event_type="http_write", route="/api/concurrent-queue",
                    method="POST", domain="runtime", event_uid=uuid.uuid4().hex,
                ).to_row())
                time.sleep(0.001)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=producer)
    thread.start()
    while thread.is_alive():
        drain_once(store, str(spool))
        time.sleep(0.002)
    drain_once(store, str(spool))

    assert not errors
    count = conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
    assert count == 50


def test_actor_rta_prefix_is_worker():
    from src.domains.mgmt.audit.bridge import _actor_from_scope

    actor = _actor_from_scope({
        "headers": [(b"authorization", b"Bearer rta_probe")],
        "state": {},
    })
    assert actor.type == "worker"


def test_queue_bad_row_quarantined_and_spool_failure_reported(tmp_path):
    conn, store = _store(tmp_path)
    spool = tmp_path / "spool"
    spool.mkdir()
    bad_path = queue_path(str(spool), "event")
    with open(bad_path, "w", encoding="utf-8") as fh:
        fh.write("{not-json}\n")
    result = drain_once(store, str(spool))
    assert result["dead"] == 1
    assert list(spool.glob("audit_deadletter_*.jsonl"))

    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    store._spool_dir = str(blocked)
    errors = []
    store._on_error = lambda name, exc: errors.append(name)
    store._spool({"event_uid": "x"})
    assert errors == ["audit_spool_write_failed"]


def test_write_once_concurrent_duplicate_only_once(tmp_path):
    conn, store = _store(tmp_path)
    event = AuditEvent(event_type="http_write", route="/api/dup",
                       method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
    results = []

    def call():
        results.append(store.write_once(event))

    threads = [threading.Thread(target=call) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1


def test_write_batch_chain_and_duplicate(tmp_path):
    conn, store = _store(tmp_path)
    events = [AuditEvent(event_type="http_write", route=f"/api/batch/{i}",
                         method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
              for i in range(3)]
    applied, duplicate = store.write_batch(events)
    assert (applied, duplicate) == (3, 0)
    again_applied, again_duplicate = store.write_batch(events)
    assert (again_applied, again_duplicate) == (0, 3)
    same_uid = uuid.uuid4().hex
    dup_events = [AuditEvent(event_type="http_write", route=f"/api/batch-dup/{i}",
                             method="POST", domain="mgmt", event_uid=same_uid)
                  for i in range(2)]
    assert store.write_batch(dup_events) == (1, 1)
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM audit_logs ORDER BY seq")]
    assert len(rows) == 4
    assert verify_chain(rows)["ok"]


def test_write_batch_uses_multi_row_insert(tmp_path):
    conn, store = _store(tmp_path)
    sqls: list[str] = []
    conn.set_trace_callback(sqls.append)
    events = [AuditEvent(event_type="http_write", route=f"/api/batch-multi/{i}",
                         method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
              for i in range(60)]
    assert store.write_batch(events) == (60, 0)
    conn.set_trace_callback(None)
    inserts = [s for s in sqls if s.lstrip().upper().startswith("INSERT INTO AUDIT_LOGS")]
    assert inserts, "write_batch 没有发出 INSERT"
    assert len(inserts) < len(events), "write_batch 退化成逐行长往返（每次持锁一整批往返）"
    assert any("),(" in s.replace(" ", "") for s in inserts), "不是多行 VALUES 插入"
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM audit_logs ORDER BY seq")]
    assert len(rows) == 60
    assert verify_chain(rows)["ok"]


def test_write_batch_falls_back_to_per_row_and_keeps_chain(tmp_path, monkeypatch):
    conn, store = _store(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError("batch insert failed")

    monkeypatch.setattr(store, "_insert_rows", boom)
    events = [AuditEvent(event_type="http_write", route=f"/api/batch-fb/{i}",
                         method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
              for i in range(3)]
    assert store.write_batch(events) == (3, 0)
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM audit_logs ORDER BY seq")]
    assert len(rows) == 3
    assert verify_chain(rows)["ok"]


def test_queue_retry_after_store_failure_next_round(tmp_path, monkeypatch):
    conn, store = _store(tmp_path)
    spool = tmp_path / "spool"
    event = AuditEvent(event_type="http_write", route="/api/retry",
                       method="POST", domain="runtime", event_uid=uuid.uuid4().hex)
    assert enqueue_row(str(spool), "event", event.to_row())
    original = store.write_batch
    calls = {"n": 0}

    def flaky(events):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db temporarily unavailable")
        return original(events)

    monkeypatch.setattr(store, "write_batch", flaky)
    first = drain_once(store, str(spool))
    assert first["failed"] == 1
    assert (spool / "audit_queue_retry.jsonl").exists()
    second = drain_once(store, str(spool))
    assert second["applied"] == 1
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1


def test_queue_retry_write_failure_keeps_processing(tmp_path, monkeypatch):
    conn, store = _store(tmp_path)
    spool = tmp_path / "spool"
    event = AuditEvent(event_type="http_write", route="/api/retry-fail",
                       method="POST", domain="runtime", event_uid=uuid.uuid4().hex)
    assert enqueue_row(str(spool), "event", event.to_row())
    original_batch = store.write_batch
    real_append = audit_queue.append_line

    def boom(events):
        raise RuntimeError("db unavailable")

    def fail_retry(path, line):
        if path.endswith("audit_queue_retry.jsonl"):
            raise OSError("disk full")
        return real_append(path, line)

    monkeypatch.setattr(store, "write_batch", boom)
    monkeypatch.setattr(audit_queue, "append_line", fail_retry)
    first = drain_once(store, str(spool))
    assert first["failed"] == 1
    assert list(spool.glob("audit_queue_*.processing"))

    monkeypatch.setattr(store, "write_batch", original_batch)
    monkeypatch.setattr(audit_queue, "append_line", real_append)
    second = drain_once(store, str(spool))
    assert second["applied"] == 1
    assert not list(spool.glob("audit_queue_*.processing"))


def test_privacy_fields_encrypted_in_store_and_queue(tmp_path):
    from src.kernel.audit.privacy import decrypt_field

    conn, store = _store(tmp_path)
    event = AuditEvent(
        event_type="http_write", route="/api/privacy", method="POST", domain="mgmt",
        actor=Actor(id="user-123", type="user"), subject_id="subject-456",
        target=Target(type="user", id="user-123"), ip="203.0.113.7",
        detail={"path_params": {"user_id": "user-123"}},
        event_uid=uuid.uuid4().hex,
    )
    store.write(event)
    raw = conn.execute(
        "SELECT actor_id, subject_id, ip, operator_id, user_id, target_id, detail FROM audit_logs"
    ).fetchone()
    assert all(str(value).startswith("enc:v2:") for value in raw[:6])
    assert [decrypt_field(value) for value in raw[:6]] == [
        "user-123", "subject-456", "203.0.113.7",
        "user-123", "subject-456", "user-123",
    ]
    assert '"user_id": "***"' in str(raw[6])

    spool = tmp_path / "spool"
    queued = AuditEvent(
        event_type="http_write", route="/api/privacy-queue", method="POST",
        domain="runtime", actor=Actor(id="queue-user", type="user"),
        subject_id="queue-subject", ip="198.51.100.8",
        event_uid=uuid.uuid4().hex,
    )
    assert enqueue_row(str(spool), "event", queued.to_row())
    queue_text = next(spool.glob("audit_queue_*.jsonl")).read_text(encoding="utf-8")
    assert "enc:v2:" in queue_text
    assert "queue-user" not in queue_text
    assert "198.51.100.8" not in queue_text
    assert drain_once(store, str(spool))["applied"] == 1
    view_rows = conn.execute(
        "SELECT actor_id, subject_id, ip FROM audit_logs_admin_v"
    ).fetchall()
    decoded = [tuple(decrypt_field(value) for value in row) for row in view_rows]
    assert ("queue-user", "queue-subject", "198.51.100.8") in decoded


def test_head_refresh_failure_fails_closed_and_spools(tmp_path, monkeypatch):
    conn, store = _store(tmp_path)
    store._spool_dir = str(tmp_path)
    original = store._refresh_head
    store._head_ready = False
    monkeypatch.setattr(store, "_refresh_head", lambda: False)
    event = AuditEvent(event_type="http_write", route="/api/head-down",
                       method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
    store.write(event)
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0
    assert (tmp_path / "audit_spool.jsonl").exists()
    monkeypatch.setattr(store, "_refresh_head", original)
    assert store.replay_spool() >= 1
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1


def test_actor_from_scope_classifies_tokens(monkeypatch):
    from src.domains.mgmt.audit import bridge
    from src.kernel.auth_sdk import auth_token, jwt_utils

    monkeypatch.setattr(auth_token, "verify_api_token",
                        lambda token: {"user_id": "user-1"} if token == "grape_test" else None)
    monkeypatch.setattr(auth_token, "verify_session_token",
                        lambda token: {"user_id": "user-2"} if token == "tk_test" else None)
    monkeypatch.setattr(auth_token, "verify_takeover_token",
                        lambda token: {"user_id": "user-3"} if token == "tko_test" else None)
    monkeypatch.setattr(jwt_utils, "verify_access_token",
                        lambda token: {"sub": "admin-1", "username": "admin", "role": "admin"}
                        if token == "jwt_admin" else {})

    scope = lambda token: {"headers": [(b"authorization", ("Bearer " + token).encode())]}
    assert bridge._actor_from_scope(scope("grape_test")).type == "api_key"
    assert bridge._actor_from_scope(scope("tk_test")).type == "session"
    assert bridge._actor_from_scope(scope("tko_test")).type == "session"
    assert bridge._actor_from_scope(scope("jwt_admin")).type == "admin"
    assert bridge._actor_from_scope({"headers": []}).type == "system"


def test_retention_defaults_to_90_days(monkeypatch):
    import time
    from src.domains.mgmt.audit import retention

    monkeypatch.delenv(retention.RETENTION_ENV, raising=False)
    cutoff = retention.cutoff_local(retention.retention_days())
    age = time.time() - time.mktime(time.strptime(cutoff, "%Y-%m-%d %H:%M:%S"))
    assert abs(age - 90 * 86400) < 5


def test_encrypted_fields_fit_widened_column_types(tmp_path):
    from src.kernel.audit.privacy import encrypt_field
    from src.domains.mgmt.audit import store as audit_store
    from src.domains.mgmt import schema_ddl

    ipv6 = "0000:0000:0000:0000:0000:ffff:cb00:7100"
    assert len(encrypt_field(ipv6)) <= 255
    assert len(encrypt_field("t" * 191)) <= 512
    assert len(encrypt_field("u" * 191)) <= 512
    assert "VARCHAR(512)" in audit_store._V2_COLUMNS["target_id"]
    assert "VARCHAR(255)" in schema_ddl._AUDIT_LOGS_DDL
    assert "operator_id  VARCHAR(512) NOT NULL DEFAULT '0'" in schema_ddl._AUDIT_LOGS_DDL
    conn = sqlite3.connect(str(tmp_path / "cols.db"))
    ensure_schema(conn, "sqlite")
    cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(audit_logs)")}
    assert cols["ip"].upper() == "VARCHAR(255)"
    assert cols["target_id"].upper() == "VARCHAR(512)"
    assert cols["operator_id"].upper() == "VARCHAR(512)"


def test_audit_sensitive_width_migration_sqlite(monkeypatch):
    from src.api import db_setup
    from src.domains.mgmt.migrations.audit_sensitive_width import migrate_audit_sensitive_width

    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: False)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE audit_logs (ip TEXT, target_id TEXT)")
    stats = migrate_audit_sensitive_width(conn)
    assert stats["engine"] == "sqlite"
    assert stats["after"] == {"ip": 255, "target_id": 512}


def test_audit_operator_width_migration_sqlite(monkeypatch):
    from src.api import db_setup
    from src.domains.mgmt.migrations.audit_sensitive_width import migrate_audit_operator_width

    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: False)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE audit_logs (operator_id VARCHAR(36) DEFAULT '0')")
    stats = migrate_audit_operator_width(conn)
    assert stats["engine"] == "sqlite"
    assert stats["after"] == {"operator_id": 512}


class _LockCursor:
    def __init__(self, log):
        self.log = log
        self._row = None

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if "GET_LOCK" in sql or "RELEASE_LOCK" in sql:
            self._row = (1,)
        else:
            self._row = None

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []

    def close(self):
        pass


class _LockConn:
    def __init__(self):
        self.log = []

    def cursor(self):
        return _LockCursor(self.log)

    def commit(self):
        pass

    def rollback(self):
        pass


def test_mysql_chain_lock_uses_single_reentrant_advisory_lock():
    conn = _LockConn()
    store = AuditStore(conn, dialect="mysql")
    before = len(conn.log)
    with store._chain_lock():
        with store._chain_lock():
            pass
    entered = conn.log[before:]
    gets = [sql for sql, _params in entered if "GET_LOCK" in sql]
    releases = [sql for sql, _params in entered if "RELEASE_LOCK" in sql]
    assert len(gets) == 1
    assert len(releases) == 1
    assert "'grape_audit:mgmt'" in gets[0]
    assert "'grape_audit:mgmt'" in releases[0]


def test_sqlite_chain_lock_begins_immediate_transaction(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "audit.db"), check_same_thread=False)
    ensure_schema(conn, "sqlite")
    store = AuditStore(conn, dialect="sqlite")
    with store._chain_lock():
        assert conn.in_transaction
    conn.rollback()
    conn.close()
