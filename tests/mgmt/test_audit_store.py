"""mgmt 审计存储/查询/清理/队列消费回归。"""
import sqlite3
import threading
import time
import uuid

from src.domains.mgmt.audit.query import query
from src.domains.mgmt.audit import queue as audit_queue
from src.domains.mgmt.audit.queue import drain_once
from src.domains.mgmt.audit.retention import cleanup
from src.domains.mgmt.audit.store import AuditStore, ensure_schema
from src.kernel.audit.chain import verify_chain
from src.kernel.audit.model import AuditEvent
from src.kernel.audit.model import Actor, Target
from src.kernel.audit.queue import enqueue_row, queue_path


def _store(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "audit.db"), check_same_thread=False)
    ensure_schema(conn, "sqlite")
    return conn, AuditStore(conn, dialect="sqlite")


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


def test_audit_query_and_retention(tmp_path):
    conn, store = _store(tmp_path)
    store.write(AuditEvent(event_type="login_success", route="/api/auth/login",
                           method="POST", domain="mgmt", event_uid=uuid.uuid4().hex))
    page = query(conn, limit=10, domain="mgmt")
    assert page["items"] and page["items"][0]["event_type"] == "login_success"
    page_prefix = query(conn, limit=10, q="login")
    assert page_prefix["items"]

    conn.execute("UPDATE audit_logs SET created_at='2000-01-01 00:00:00'")
    conn.commit()
    archive_dir = tmp_path / "archive"
    result = cleanup(conn, days=1, batch=100, dialect="sqlite",
                     archive_dir=str(archive_dir))
    assert result["deleted"] == 1
    assert result["archived"] == 1
    assert list(archive_dir.glob("audit_archive_*.jsonl"))
    assert query(conn, limit=10)["items"] == []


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
        "SELECT actor_id, subject_id, ip, ip_hash, operator_id, user_id, target_id, detail "
        "FROM audit_logs"
    ).fetchone()
    assert all(str(value).startswith("enc:v2:") for value in (raw[0], raw[1], raw[2], raw[4], raw[5], raw[6]))
    assert raw[3] and len(str(raw[3])) == 32
    assert "203.0.113.7" not in " ".join(map(str, raw))
    assert "user-123" not in str(raw[7])
    item = query(conn, limit=10)["items"][0]
    assert item["ip"] == "203.0.113.7"
    assert item["actor_id"] == "user-123"
    assert item["target_id"] == "user-123"
    assert "user-123" not in str(item["detail"])
    assert query(conn, limit=10, target_id="user-123")["items"][0]["id"] == item["id"]
    assert query(conn, limit=10, actor="user-123")["items"][0]["id"] == item["id"]

    spool = tmp_path / "spool"
    queued = AuditEvent(
        event_type="http_write", route="/api/privacy-queue", method="POST",
        domain="runtime", actor=Actor(id="queue-user", type="user"),
        subject_id="queue-subject", ip="198.51.100.8",
        event_uid=uuid.uuid4().hex,
    )
    assert enqueue_row(str(spool), "event", queued.to_row())
    queue_text = next(spool.glob("audit_queue_*.jsonl")).read_text(encoding="utf-8")
    assert "queue-user" not in queue_text
    assert "198.51.100.8" not in queue_text
    assert drain_once(store, str(spool))["applied"] == 1
    row = conn.execute(
        "SELECT ip, ip_hash FROM audit_logs WHERE route='/api/privacy-queue' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row[0].startswith("enc:v2:")
    from src.kernel.audit.privacy import ip_ref
    assert row[1] == ip_ref("198.51.100.8")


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
