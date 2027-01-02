import asyncio
import importlib.util
import os
import re
import sqlite3
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.im.channel.capability import Capability

from tests.runtime.im.conftest import FakeChannel, FakeEngine

_MIG_DIR = os.path.join(ROOT, "scripts", "migrations")


def _load_mig(name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_MIG_DIR, name + ".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module



@pytest.fixture()
def outbox_db(tmp_path, monkeypatch):
    from src.kernel import session_manager as SM
    path = str(tmp_path / "outbox.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    from src.domains.runtime.im import engine_wiring
    engine_wiring._reset_backend_cache()
    engine_wiring.run_startup_migration(path)
    SM.reset_db_connection()
    yield path
    SM.reset_db_connection()


@pytest.fixture()
def clean_notify():
    from src.domains.runtime.im import notify as N
    N._reset_for_tests()
    yield
    N._reset_for_tests()



def test_004_migration_adds_columns_to_legacy_table(tmp_path):
    m001 = _load_mig("001_channel_tables")
    m004 = _load_mig("004_notify_outbox")
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE grape_t_channel_outbound_card (
            out_track_id     VARCHAR(191) PRIMARY KEY,
            installation_id  TEXT NOT NULL,
            channel_type     VARCHAR(32) NOT NULL DEFAULT 'dingtalk',
            channel_chat_id  TEXT NOT NULL DEFAULT '',
            chat_type        TEXT NOT NULL DEFAULT 'p2p',
            sender_staff_id  TEXT NOT NULL DEFAULT '',
            card_template_id VARCHAR(191) NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.commit()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(grape_t_channel_outbound_card)")]
    assert "status" not in cols

    added = m004.ensure_notify_outbox_columns(conn)
    assert set(added) == {"payload", "status", "attempt_count", "next_retry_at",
                          "expires_at", "last_error", "updated_at"}
    added2 = m004.ensure_notify_outbox_columns(conn)
    assert added2 == []
    cols = [r[1] for r in conn.execute("PRAGMA table_info(grape_t_channel_outbound_card)")]
    for c in ("payload", "status", "attempt_count", "next_retry_at", "expires_at",
              "last_error", "updated_at", "created_at", "channel_chat_id"):
        assert c in cols, c
    conn.close()


def test_004_new_db_has_columns_directly(tmp_path):
    m001 = _load_mig("001_channel_tables")
    conn = sqlite3.connect(str(tmp_path / "new.db"))
    m001.ensure_channel_tables(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(grape_t_channel_outbound_card)")]
    for c in ("payload", "status", "attempt_count", "next_retry_at", "expires_at",
              "last_error", "updated_at"):
        assert c in cols, c
    conn.close()


def test_004_startup_migration_wired(outbox_db):
    conn = sqlite3.connect(outbox_db)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(grape_t_channel_outbound_card)")]
    assert "status" in cols and "attempt_count" in cols
    conn.close()



def test_engine_wiring_current_engine_registry():
    from src.domains.runtime.im import engine_wiring
    sentinel = object()
    engine_wiring.set_current_engine(None)
    assert engine_wiring.get_current_engine() is None
    engine_wiring.set_current_engine(sentinel)
    assert engine_wiring.get_current_engine() is sentinel
    engine_wiring.set_current_engine(None)
    assert engine_wiring.get_current_engine() is None



def test_resolve_engine_grape_server_model(clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N
    import src.api.grape_server as gs
    monkeypatch.setattr(gs, "im_engine", object(), raising=False)
    try:
        assert N._engine() is not None
    finally:
        monkeypatch.setattr(gs, "im_engine", None, raising=False)


def test_resolve_engine_worker_process_gets_none(clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N
    import src.api.grape_server as gs
    from src.domains.runtime.im import engine_wiring
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(gs, "im_engine", None, raising=False)
    monkeypatch.setattr(N, "_running_asgi_app", None)
    assert N._engine() is None
    names = set(N.resolve_engine.__code__.co_names)
    assert "grape_server" in names
    assert "main" not in names


def test_resolve_engine_wiring_registry_first(clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N, engine_wiring
    sentinel = object()
    engine_wiring.set_current_engine(sentinel)
    try:
        assert N.resolve_engine() is sentinel
    finally:
        engine_wiring.set_current_engine(None)


def test_resolve_engine_app_state_fallback(clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N
    import src.api.grape_server as gs
    from src.domains.runtime.im import engine_wiring

    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(gs, "im_engine", None, raising=False)

    sentinel = object()

    class FakeApp:
        class state:
            im_engine = sentinel

    monkeypatch.setattr(N, "_running_asgi_app", FakeApp)
    try:
        assert N.resolve_engine() is sentinel
    finally:
        monkeypatch.setattr(N, "_running_asgi_app", None)


def test_resolve_engine_all_empty_returns_none(clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N
    import src.api.grape_server as gs
    from src.domains.runtime.im import engine_wiring
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(gs, "im_engine", None, raising=False)
    monkeypatch.setattr(N, "_running_asgi_app", None)
    assert N._engine() is None



def _mk_lease(outbox_db, key: str, owner: str):
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, channel_type, installation_id, lease_owner, updated_at) VALUES (?,?,?,?,?)",
        (key, key.split(":", 1)[0], key.split(":", 1)[1], owner, "2026-11-12 00:00:00"))
    conn.commit()
    conn.close()


def _mk_binding(outbox_db, installation_id: str, chat_id: str):
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_chat_session_binding "
        "(id, installation_id, channel_type, channel_chat_id, chat_type) VALUES (?,?,?,?, 'p2p')",
        (f"b-{installation_id}", installation_id, "feishu", chat_id))
    conn.commit()
    conn.close()


def test_enqueue_idempotent_same_track(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", "inst-1")
    payload = {"kind": "awaiting", "text": "请补充", "repo_key": "gitcode:o/r",
               "issue_number": 7, "user_id": 1}
    first = OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
                       channel_chat_id="oc_1", payload=payload,
                       expires_at=OB.new_expiry())
    second = OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
                        channel_chat_id="oc_1", payload=payload,
                        expires_at=OB.new_expiry())
    assert first is True and second is False
    conn = sqlite3.connect(outbox_db)
    n = conn.execute("SELECT COUNT(*) FROM grape_t_channel_outbound_card").fetchone()[0]
    conn.close()
    assert n == 1


def test_claim_batch_only_lease_owner(outbox_db):
    from src.domains.runtime.im import outbox as OB
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    _mk_lease(outbox_db, "feishu:inst-2", "owner-B")
    for inst in ("inst-1", "inst-2"):
        tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", inst)
        OB.enqueue(out_track_id=tid, installation_id=inst, channel_type="feishu",
                   channel_chat_id=f"oc_{inst}", payload={"kind": "awaiting"},
                   expires_at=OB.new_expiry())
    got_a = OB.claim_batch("owner-A")
    assert [r["installation_id"] for r in got_a] == ["inst-1"]
    got_b = OB.claim_batch("owner-B")
    assert [r["installation_id"] for r in got_b] == ["inst-2"]


def test_claim_batch_skips_when_no_lease(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(1, "done", "gitcode:o/r", 8, "feishu", "inst-x")
    OB.enqueue(out_track_id=tid, installation_id="inst-x", channel_type="feishu",
               channel_chat_id="oc_x", payload={"kind": "done"},
               expires_at=OB.new_expiry())
    assert OB.claim_batch("owner-A") == []


def test_claim_for_sending_exclusive(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(1, "task", "gitcode:o/r", 30, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "task"},
               expires_at=OB.new_expiry())
    assert OB.claim_for_sending(tid) is True
    assert OB.get_row(tid)["status"] == "sending"
    assert OB.claim_for_sending(tid) is False
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    assert OB.claim_batch("owner-A") == []
    OB.mark_sent(tid)
    assert OB.get_row(tid)["status"] == "sent"


def test_claim_batch_rows_are_sending(outbox_db):
    from src.domains.runtime.im import outbox as OB
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    tid = OB.out_track_id(1, "task", "gitcode:o/r", 31, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "task"},
               expires_at=OB.new_expiry())
    rows = OB.claim_batch("owner-A")
    assert len(rows) == 1
    assert OB.get_row(rows[0]["out_track_id"])["status"] == "sending"


def test_mark_failed_backoff_and_max_attempts(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(2, "error", "gitcode:o/r", 9, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "error"},
               expires_at=OB.new_expiry())
    statuses = [OB.mark_failed(tid, "send_failed") for _ in range(OB.MAX_ATTEMPTS)]
    assert all(s == "pending" for s in statuses[:-1])
    assert statuses[-1] == "failed"
    row = OB.get_row(tid)
    assert row["attempt_count"] == OB.MAX_ATTEMPTS
    assert row["status"] == "failed"
    assert row["last_error"] == "send_failed"
    assert all(r["out_track_id"] != tid for r in OB.claim_batch("any"))


def test_mark_failed_backoff_ladder(outbox_db):
    from src.domains.runtime.im import outbox as OB
    from src.domains.runtime.im.outbox import _parse_ts, _now_str
    tid = OB.out_track_id(2, "error", "gitcode:o/r", 32, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "error"},
               expires_at=OB.new_expiry())
    for expected_backoff in OB.RETRY_BACKOFF:
        before = _parse_ts(_now_str())
        status = OB.mark_failed(tid, "send_failed")
        assert status == "pending"
        row = OB.get_row(tid)
        delay = _parse_ts(row["next_retry_at"]) - before
        assert delay >= expected_backoff - 1 and delay <= expected_backoff + 2, \
            f"backoff 档 {expected_backoff}s 不可达（实际 {delay}s）"


def test_mark_failed_optimistic_lock_gives_up_on_conflict(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(2, "error", "gitcode:o/r", 33, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "error"},
               expires_at=OB.new_expiry())
    for _ in range(OB.MAX_ATTEMPTS - 1):
        OB.mark_failed(tid, "send_failed")
    assert OB.get_row(tid)["attempt_count"] == OB.MAX_ATTEMPTS - 1

    conn = sqlite3.connect(outbox_db)
    conn.execute("UPDATE grape_t_channel_outbound_card SET status='failed' "
                 "WHERE out_track_id=?", (tid,))
    conn.commit()
    conn.close()
    OB.requeue_for_retry(tid)
    assert OB.get_row(tid)["attempt_count"] == 0

    old_attempt = OB.MAX_ATTEMPTS - 1
    new_status = "failed" if old_attempt + 1 >= OB.MAX_ATTEMPTS else "pending"
    conn = sqlite3.connect(outbox_db)
    cur = conn.execute(
        "UPDATE grape_t_channel_outbound_card SET status=?, attempt_count=? "
        "WHERE out_track_id=? AND status IN ('pending','sending') AND attempt_count=?",
        (new_status, old_attempt + 1, tid, old_attempt))
    conn.commit()
    changed = (getattr(cur, "rowcount", 0) or 0) > 0
    conn.close()
    assert changed is False
    row = OB.get_row(tid)
    assert row["status"] == "pending" and row["attempt_count"] == 0


def test_expire_overdue_and_expired_not_claimed(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(3, "task", "gitcode:o/r", 10, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "task"},
               expires_at=OB.new_expiry(-600))
    n = OB.expire_overdue()
    assert n == 1
    assert OB.get_row(tid)["status"] == "expired"
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    assert OB.claim_batch("owner-A") == []


def test_requeue_for_retry_resets(outbox_db):
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(4, "pending_review", "gitcode:o/r", 11, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "pending_review"},
               expires_at=OB.new_expiry(-600))
    OB.expire_overdue()
    assert OB.get_row(tid)["status"] == "expired"
    assert OB.requeue_for_retry(tid) is True
    row = OB.get_row(tid)
    assert row["status"] == "pending" and row["attempt_count"] == 0
    assert OB.requeue_for_retry(tid) is False


def test_counts_and_recent_undelivered(outbox_db):
    from src.domains.runtime.im import outbox as OB
    t1 = OB.out_track_id(5, "awaiting", "gitcode:o/r", 12, "feishu", "inst-1")
    t2 = OB.out_track_id(6, "task", "gitcode:o/r", 13, "feishu", "inst-1")
    OB.enqueue(out_track_id=t1, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1",
               payload={"kind": "awaiting", "user_id": 5, "repo_key": "gitcode:o/r",
                        "issue_number": 12},
               expires_at=OB.new_expiry(), status="failed", last_error="no_binding")
    OB.enqueue(out_track_id=t2, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1",
               payload={"kind": "task", "user_id": 6, "repo_key": "gitcode:o/r",
                        "issue_number": 13},
               expires_at=OB.new_expiry())
    c = OB.counts()
    assert c == {"pending": 1, "sending": 0, "sent": 0, "failed": 1, "expired": 0}
    recent = OB.recent_undelivered()
    kinds = {(r["out_track_id"], r["reason"]) for r in recent}
    assert (t1, "no_binding") in kinds
    row = [r for r in recent if r["out_track_id"] == t1][0]
    assert row["kind"] == "awaiting" and row["user_id"] == 5
    assert row["repo_key"] == "gitcode:o/r" and row["issue_number"] == 12
    rows = OB.list_rows(status="failed")
    assert len(rows) == 1 and rows[0]["kind"] == "awaiting"


def test_notify_user_enqueues_and_immediate_deliver(outbox_db, clean_notify):
    from src.domains.runtime.im import notify as N, outbox as OB
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-1','feishu','user','1','active')")
    conn.commit()
    conn.close()
    _mk_binding(outbox_db, "inst-1", "oc_user")

    ch = FakeChannel(Capability.TEXT | Capability.RICH_CARD)
    eng = FakeEngine({"inst-1": ch})

    res = asyncio.run(N.notify_user(1, "awaiting", "请补充信息",
                                    repo_key="gitcode:o/r", issue_number=7,
                                    engine=eng, dedupe=False))
    assert res["sent"] == ["feishu"]
    assert ch.calls == 1
    tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", "inst-1")
    row = OB.get_row(tid)
    assert row is not None and row["status"] == "sent"

    res2 = asyncio.run(N.notify_user(1, "awaiting", "请补充信息（再次提醒）",
                                     repo_key="gitcode:o/r", issue_number=7,
                                     engine=eng, dedupe=True))
    assert ch.calls == 2, "终态后的新一轮触达应真实重发"
    conn = sqlite3.connect(outbox_db)
    n = conn.execute("SELECT COUNT(*) FROM grape_t_channel_outbound_card").fetchone()[0]
    conn.close()
    assert n == 2, "新一轮事件用事件桶派生独立单号，不覆盖历史行"


def test_notify_user_no_binding_writes_failed_row(outbox_db, clean_notify):
    from src.domains.runtime.im import notify as N, outbox as OB
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-9','feishu','user','9','active')")
    conn.commit()
    conn.close()

    res = asyncio.run(N.notify_user(9, "task", "x", targets=[
        {"installation_id": "inst-9", "channel_type": "feishu"}], engine=FakeEngine({})))
    assert res["skipped"]["feishu"] == "no_binding"
    tid = OB.out_track_id(9, "task", "", 0, "feishu", "inst-9")
    row = OB.get_row(tid)
    assert row is not None and row["status"] == "failed"
    assert row["last_error"] == "no_binding"
    assert row["attempt_count"] == 0


def test_notify_user_no_binding_existing_row_rewritten(outbox_db, clean_notify):
    from src.domains.runtime.im import notify as N, outbox as OB
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-9','feishu','user','9','active')")
    conn.commit()
    conn.close()
    tid = OB.out_track_id(9, "task", "", 0, "feishu", "inst-9")
    OB.enqueue(out_track_id=tid, installation_id="inst-9", channel_type="feishu",
               channel_chat_id="", payload={"kind": "task", "user_id": 9},
               expires_at=OB.new_expiry())
    assert OB.get_row(tid)["status"] == "pending"
    asyncio.run(N.notify_user(9, "task", "x", targets=[
        {"installation_id": "inst-9", "channel_type": "feishu"}],
        engine=FakeEngine({}), dedupe=True))
    row = OB.get_row(tid)
    assert row["status"] == "failed" and row["last_error"] == "no_binding"


def test_notify_user_engine_down_leaves_pending(outbox_db, clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N, outbox as OB
    from src.domains.runtime.im import engine_wiring
    import src.api.grape_server as gs
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(gs, "im_engine", None, raising=False)
    monkeypatch.setattr(N, "_running_asgi_app", None)
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-2','feishu','user','2','active')")
    conn.commit()
    conn.close()
    _mk_binding(outbox_db, "inst-2", "oc_2")

    res = asyncio.run(N.notify_user(2, "awaiting", "q", targets=[
        {"installation_id": "inst-2", "channel_type": "feishu"}]))
    assert res["skipped"]["feishu"] == "engine_down"
    tid = OB.out_track_id(2, "awaiting", "", 0, "feishu", "inst-2")
    row = OB.get_row(tid)
    assert row is not None and row["status"] == "pending"


def test_notify_user_skips_when_consumer_holds_row(outbox_db, clean_notify):
    from src.domains.runtime.im import notify as N, outbox as OB
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-1','feishu','user','1','active')")
    conn.commit()
    conn.close()
    _mk_binding(outbox_db, "inst-1", "oc_user")

    tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_user",
               payload={"kind": "awaiting", "text": "请补充", "repo_key": "gitcode:o/r",
                        "issue_number": 7, "user_id": 1},
               expires_at=OB.new_expiry())
    assert OB.claim_for_sending(tid)

    ch = FakeChannel(Capability.TEXT)
    eng = FakeEngine({"inst-1": ch})
    res = asyncio.run(N.notify_user(1, "awaiting", "请补充信息",
                                    repo_key="gitcode:o/r", issue_number=7,
                                    engine=eng, dedupe=True))
    assert ch.calls == 0, "sending 行不得被内联路径重复投递"
    assert res["sent"] == []
    assert OB.get_row(tid)["status"] == "sending"


def test_notify_user_offline_releases_sending_row(outbox_db, clean_notify):
    from src.domains.runtime.im import notify as N, outbox as OB
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-1','feishu','user','1','active')")
    conn.commit()
    conn.close()
    _mk_binding(outbox_db, "inst-1", "oc_user")

    ch = FakeChannel(Capability.TEXT)
    eng = FakeEngine({})
    res = asyncio.run(N.notify_user(1, "task", "x",
                                    repo_key="gitcode:o/r", issue_number=7,
                                    engine=eng, dedupe=False))
    assert res["skipped"]["feishu"] == "offline"
    tid = OB.out_track_id(1, "task", "gitcode:o/r", 7, "feishu", "inst-1")
    row = OB.get_row(tid)
    assert row is not None and row["status"] == "pending", \
        "offline 中止后行应回 pending 而非滞留 sending"


def test_consumer_run_once_delivers_and_marks_sent(outbox_db, clean_notify, monkeypatch):
    from src.domains.runtime.im import outbox as OB
    from src.domains.runtime.im import notify as N
    import src.api.grape_server as gs
    from src.domains.runtime.im import engine_wiring
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-1','feishu','user','1','active')")
    conn.commit()
    conn.close()
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")

    tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1",
               payload={"kind": "awaiting", "text": "请补充", "repo_key": "gitcode:o/r",
                        "issue_number": 7, "user_id": 1, "conv_id": "conv-7"},
               expires_at=OB.new_expiry())

    ch = FakeChannel(Capability.TEXT)
    eng = FakeEngine({"inst-1": ch})
    consumer = OB.OutboxConsumer(eng, instance_id="owner-A")
    n = asyncio.run(consumer.run_once())
    assert n == 1
    assert ch.calls == 1
    row = OB.get_row(tid)
    assert row["status"] == "sent"
    assert row["attempt_count"] == 0, "QA #1314 m3：mark_sent 不得递增 attempt_count"

    tid2 = OB.out_track_id(1, "awaiting", "gitcode:o/r", 8, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid2, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "awaiting", "text": "x",
                                                "repo_key": "gitcode:o/r", "issue_number": 8,
                                                "user_id": 1},
               expires_at=OB.new_expiry())
    consumer_none = OB.OutboxConsumer(None, instance_id="owner-A")
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(gs, "im_engine", None, raising=False)
    monkeypatch.setattr(N, "_running_asgi_app", None)
    try:
        n2 = asyncio.run(consumer_none.run_once())
        assert n2 == 0
        assert OB.get_row(tid2)["status"] == "pending"
    finally:
        monkeypatch.undo()


def test_consumer_run_once_non_owner_no_deliver(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "awaiting", "text": "x",
                                                "repo_key": "gitcode:o/r", "issue_number": 7,
                                                "user_id": 1},
               expires_at=OB.new_expiry())
    ch = FakeChannel(Capability.TEXT)
    eng = FakeEngine({"inst-1": ch})
    consumer = OB.OutboxConsumer(eng, instance_id="owner-B")
    n = asyncio.run(consumer.run_once())
    assert n == 0 and ch.calls == 0
    assert OB.get_row(tid)["status"] == "pending"


def test_consumer_run_once_recovers_after_wal_replacement(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    tid = OB.out_track_id(1, "awaiting", "gitcode:o/r", 7, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "awaiting", "text": "x",
                                                "repo_key": "gitcode:o/r", "issue_number": 7,
                                                "user_id": 1},
               expires_at=OB.new_expiry())
    ch = FakeChannel(Capability.TEXT)
    eng = FakeEngine({"inst-1": ch})
    consumer = OB.OutboxConsumer(eng, instance_id="owner-A")
    assert asyncio.run(consumer.run_once()) == 1
    assert OB.get_row(tid)["status"] == "sent"

    checkpoint = sqlite3.connect(outbox_db)
    checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    checkpoint.close()

    for suffix in ("-wal", "-shm"):
        p = outbox_db + suffix
        if os.path.exists(p):
            os.remove(p)
        with open(p, "wb") as f:
            f.write(b"")

    tid2 = OB.out_track_id(1, "awaiting", "gitcode:o/r", 9, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid2, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "awaiting", "text": "y",
                                                "repo_key": "gitcode:o/r", "issue_number": 9,
                                                "user_id": 1},
               expires_at=OB.new_expiry())
    assert asyncio.run(consumer.run_once()) == 1
    assert ch.calls == 2
    assert OB.get_row(tid)["status"] == "sent"
    assert OB.get_row(tid2)["status"] == "sent"
    assert OB.get_row(tid2)["attempt_count"] == 0


def test_consumer_set_engine_after_mode_flip(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")

    old_ch = FakeChannel(Capability.TEXT)
    old_eng = FakeEngine({"inst-1": old_ch}, instance_id="owner-A")
    consumer = OB.OutboxConsumer(old_eng)
    assert consumer.instance_id == "owner-A"

    tid = OB.out_track_id(1, "task", "gitcode:o/r", 34, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "task", "text": "x",
                                                "repo_key": "gitcode:o/r", "issue_number": 34,
                                                "user_id": 1},
               expires_at=OB.new_expiry())

    new_ch = FakeChannel(Capability.TEXT)
    new_eng = FakeEngine({"inst-1": new_ch}, instance_id="owner-A2")
    consumer.set_engine(new_eng)
    assert consumer.instance_id == "owner-A2"
    assert consumer._engine is new_eng

    _mk_lease(outbox_db, "feishu:inst-1", "owner-A2")
    n = asyncio.run(consumer.run_once())
    assert n == 1 and new_ch.calls == 1
    assert OB.get_row(tid)["status"] == "sent"


def test_consumer_run_once_self_heals_engine_from_registry(outbox_db, clean_notify, monkeypatch):
    from src.domains.runtime.im import outbox as OB, engine_wiring
    _mk_lease(outbox_db, "feishu:inst-1", "owner-A")
    tid = OB.out_track_id(1, "task", "gitcode:o/r", 35, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "task", "text": "x",
                                                "repo_key": "gitcode:o/r", "issue_number": 35,
                                                "user_id": 1},
               expires_at=OB.new_expiry())
    ch = FakeChannel(Capability.TEXT)
    eng = FakeEngine({"inst-1": ch}, instance_id="owner-A")
    engine_wiring.set_current_engine(eng)
    consumer = OB.OutboxConsumer(None, instance_id="owner-A")
    try:
        n = asyncio.run(consumer.run_once())
        assert n == 1 and ch.calls == 1
        assert OB.get_row(tid)["status"] == "sent"
    finally:
        engine_wiring.set_current_engine(None)



def test_status_includes_outbox_section(outbox_db, clean_notify):
    from src.domains.mgmt.routes import im as IM
    from src.domains.runtime.im import outbox as OB
    t1 = OB.out_track_id(7, "awaiting", "gitcode:o/r", 20, "feishu", "inst-1")
    OB.enqueue(out_track_id=t1, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1",
               payload={"kind": "awaiting", "user_id": 7, "repo_key": "gitcode:o/r",
                        "issue_number": 20},
               expires_at=OB.new_expiry(), status="failed", last_error="no_binding")
    data = IM.im_engine_status(user=_user())
    assert "outbox" in data
    ob = data["outbox"]
    assert ob["counts"]["failed"] == 1
    recent = ob["recent_undelivered"]
    assert recent and recent[0]["reason"] == "no_binding"
    assert recent[0]["kind"] == "awaiting"


def _user(uid=1234):
    return {"id": uid, "username": "tester", "auth_type": "jwt"}


def _seed_installation(db_path, inst_id="inst-1", owner="1234"):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO grape_t_channel_installation "
            "(id, channel_type, scope, owner_user_id, status) "
            "VALUES (?,?,?,?,?)", (inst_id, "feishu", "user", owner, "active"))
        conn.commit()
    finally:
        conn.close()


def test_outbound_list_and_retry(outbox_db, clean_notify):
    from src.domains.mgmt.routes import im as IM
    from src.domains.runtime.im import outbox as OB
    _seed_installation(outbox_db)
    tid = OB.out_track_id(8, "pending_review", "gitcode:o/r", 21, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1",
               payload={"kind": "pending_review", "user_id": 8, "repo_key": "gitcode:o/r",
                        "issue_number": 21, "text": "请审核"},
               expires_at=OB.new_expiry(-600))
    OB.expire_overdue()

    rows = IM.im_outbound(status="expired", user=_user())
    assert rows["total"] == 1
    assert rows["outbound"][0]["out_track_id"] == tid
    assert rows["outbound"][0]["kind"] == "pending_review"
    assert rows["outbound"][0]["status"] == "expired"

    res = IM.im_outbound_retry(tid, _user())
    assert res["out_track_id"] == tid and res["status"] == "pending"
    assert OB.get_row(tid)["status"] == "pending"


def test_outbound_retry_rejects_not_found_and_bad_state(outbox_db):
    from src.domains.mgmt.routes import im as IM
    import fastapi
    _seed_installation(outbox_db)
    with pytest.raises(fastapi.HTTPException) as ei:
        IM.im_outbound_retry("no-such-track", _user())
    assert ei.value.status_code == 404
    from src.domains.runtime.im import outbox as OB
    tid = OB.out_track_id(9, "task", "", 0, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1", payload={"kind": "task", "user_id": 9},
               expires_at=OB.new_expiry())
    with pytest.raises(fastapi.HTTPException) as ei:
        IM.im_outbound_retry(tid, _user())
    assert ei.value.status_code == 400



def test_grape_server_lifespan_starts_consumer_and_registry(clean_notify, monkeypatch):
    from src.domains.runtime.im import engine_wiring, notify as N, outbox as OB

    class FakeEngine:
        instance_id = "fake-A"
        supervisor = None
        async def stop(self):
            engine_wiring.set_current_engine(None)

    captured = {}

    async def fake_start_im_engine(db_path=None):
        eng = FakeEngine()
        captured["engine"] = eng
        engine_wiring.set_current_engine(eng)
        return eng

    monkeypatch.setattr(engine_wiring, "engine_mode", lambda: "on")
    monkeypatch.setattr(engine_wiring, "start_im_engine", fake_start_im_engine)

    import src.api.grape_server as gs

    async def scenario():
        from fastapi import FastAPI
        app = FastAPI()
        async with gs.lifespan(app):
            eng = N._engine()
            assert eng is not None, "A 进程模型下 _engine() 必须 非 None（#2261 根因）"
            assert engine_wiring.get_current_engine() is captured["engine"]
            consumer = getattr(app.state, "outbox_consumer", None)
            assert isinstance(consumer, OB.OutboxConsumer)
            assert consumer._task is not None and not consumer._task.done()
        assert engine_wiring.get_current_engine() is None

    asyncio.run(scenario())


def test_main_mode_flip_rebinds_consumer(monkeypatch):
    from src.domains.runtime.im import outbox as OB
    from fastapi import FastAPI

    class FakeEngine:
        def __init__(self, iid):
            self.instance_id = iid
            self.supervisor = None
        async def stop(self):
            pass

    async def scenario():
        app = FastAPI()
        eng1 = FakeEngine("inst-old")
        consumer = OB.attach_outbox_consumer(app, eng1)
        assert consumer is not None
        assert consumer.instance_id == "inst-old"
        OB.stop_outbox_consumer(app)
        eng2 = FakeEngine("inst-new")
        consumer2 = OB.attach_outbox_consumer(app, eng2)
        assert consumer2 is not None and consumer2 is not consumer
        assert consumer2.instance_id == "inst-new"
        consumer.set_engine(eng2)
        assert consumer.instance_id == "inst-new"
        await consumer.stop()
        await consumer2.stop()

    asyncio.run(scenario())


def test_outbox_columns_wired_into_db_setup_not_only_engine_start():
    import inspect
    from src.api import db_setup
    src = inspect.getsource(db_setup.setup_db) if hasattr(db_setup, "setup_db") else inspect.getsource(db_setup)
    assert "ensure_notify_outbox_schema" in src or "ensure_channel_schema" in src


def test_mgmt_router_mounted_on_a_process_only():
    import src.api.grape_server as gs
    import src.api.grape_worker_server as gw

    def paths(app):
        out = set()
        for r in app.routes:
            for sub in getattr(getattr(r, "original_router", None), "routes", []) or [r]:
                p = getattr(sub, "path", "")
                if p:
                    out.add(p)
        return out

    a = paths(gs.app)
    c = paths(gw.app)
    assert "/api/im/status" in gs.app.openapi()["paths"]
    assert not any(p.startswith("/api/im") for p in c), "C 进程不应挂载 /api/im"


def test_purge_index_present_after_migration(outbox_db):
    conn = sqlite3.connect(outbox_db)
    idx = {r[1] for r in conn.execute("PRAGMA index_list(grape_t_channel_outbound_card)")}
    conn.close()
    assert "idx_outbound_card_status_updated" in idx


def test_purge_only_deletes_aged_terminal_rows(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    old = OB._future_str(-10 * 86400)
    now = OB._now_str()
    conn = sqlite3.connect(outbox_db)
    for track, status, ts in (("old-sent", "sent", old), ("old-failed", "failed", old),
                              ("old-pending", "pending", old), ("new-sent", "sent", now)):
        conn.execute(
            "INSERT OR REPLACE INTO grape_t_channel_outbound_card "
            "(out_track_id, installation_id, channel_type, channel_chat_id, status, "
            " attempt_count, next_retry_at, expires_at, last_error, payload, "
            " updated_at, created_at) VALUES (?,?,?,?,?,0,'','','','{}',?,?)",
            (track, "inst-p", "feishu", "c", status, ts, ts))
    conn.commit()
    conn.close()
    assert OB.purge_old_rows(retention_days=7, limit=500) == 2
    left = {r[0] for r in sqlite3.connect(outbox_db).execute(
        "SELECT out_track_id FROM grape_t_channel_outbound_card")}
    assert left == {"old-pending", "new-sent"}
    assert OB.purge_old_rows(retention_days=0) == 0


def test_bulk_mark_keeps_attempt_semantics(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    t1, t2 = "bulk-a", "bulk-b"
    for t in (t1, t2):
        OB.enqueue(out_track_id=t, installation_id="inst-x", channel_type="feishu",
                   channel_chat_id="c", payload={"kind": "task", "text": "t"},
                   expires_at=OB.new_expiry())
        OB.claim_for_sending(t)
    assert OB.mark_sent_many([t1]) == 1
    assert OB.get_row(t1)["status"] == "sent"
    assert OB.mark_failed_many([(t2, "net")]) == {t2: "pending"}
    assert OB.get_row(t2)["attempt_count"] == 1
    for _ in range(4):
        OB.claim_for_sending(t2)
        OB.mark_failed_many([(t2, "net")])
    assert OB.get_row(t2)["status"] == "failed"
    assert OB.mark_failed_many([("nope", "x")]) == {"nope": ""}


def test_claim_batch_not_starved_by_other_installation_backlog(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB

    def mk(inst, ctype, owner, i):
        _mk_lease(outbox_db, f"{ctype}:{inst}", owner)
        OB.enqueue(out_track_id=OB.out_track_id(i, "task", "o/r", i, ctype, inst),
                   installation_id=inst, channel_type=ctype, channel_chat_id="c",
                   payload={"kind": "task", "text": "t"}, expires_at=OB.new_expiry())

    for i in range(51):
        mk("inst-busy", "feishu", "node-B", 5000 + i)
    mk("inst-mine", "feishu", "node-A", 9001)

    got_a = OB.claim_batch("node-A")
    assert [r["installation_id"] for r in got_a] == ["inst-mine"], (
        f"owner-A 被其他安装积压饿死，实际 {got_a}")
    got_b = OB.claim_batch("node-B")
    assert got_b, "B 实例应取到自己积压的行（说明它不是被饿死的那一侧）"
    assert all(r["installation_id"] == "inst-busy" for r in got_b), "B 不应取到 A 的行"


def test_no_lease_means_no_scan(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    _mk_lease(outbox_db, "feishu:inst-x", "node-X")
    OB.enqueue(out_track_id=OB.out_track_id(1, "task", "o/r", 1, "feishu", "inst-x"),
               installation_id="inst-x", channel_type="feishu", channel_chat_id="c",
               payload={"kind": "task", "text": "t"}, expires_at=OB.new_expiry())
    assert OB.claim_batch("node-nobody") == []


def test_purge_does_not_delete_requeued_row(outbox_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    old = OB._future_str(-10 * 86400)
    c = sqlite3.connect(outbox_db)
    c.execute(
        "INSERT OR REPLACE INTO grape_t_channel_outbound_card "
        "(out_track_id, installation_id, channel_type, channel_chat_id, status, "
        " attempt_count, next_retry_at, expires_at, last_error, payload, "
        " updated_at, created_at) VALUES (?,?,?,?,?,0,'','','','{}',?,?)",
        ("race", "inst-p", "feishu", "c", "failed", old, old))
    c.commit()
    c.close()
    assert OB.requeue_for_retry("race") is True
    c = sqlite3.connect(outbox_db)
    c.execute("UPDATE grape_t_channel_outbound_card SET updated_at=? WHERE out_track_id='race'",
              (old,))
    c.commit()
    c.close()
    OB.purge_old_rows(retention_days=7, limit=100)
    assert OB.get_row("race") is not None, "pending 行被清理误删"
    assert OB.get_row("race")["status"] == "pending"

def test_same_event_still_dedupes_before_terminal(outbox_db, clean_notify, monkeypatch):
    from src.domains.runtime.im import notify as N, outbox as OB
    monkeypatch.setattr(N, "_event_bucket", lambda: "bucket-fixed")
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) VALUES ('inst-dedup','feishu','user','9090','active')")
    conn.commit()
    conn.close()
    _mk_binding(outbox_db, "inst-dedup", "oc_dedup")

    for _ in range(3):
        asyncio.run(N.notify_user(9090, "task", "同一事件", engine=None, dedupe=False))

    conn = sqlite3.connect(outbox_db)
    n = conn.execute("SELECT COUNT(*) FROM grape_t_channel_outbound_card").fetchone()[0]
    conn.close()
    assert n == 1, f"同一在途事件应只 1 行，实际 {n}"

    _mk_lease(outbox_db, "feishu:inst-dedup", "node-A")
    ch = FakeChannel(Capability.TEXT | Capability.RICH_CARD)
    eng = FakeEngine({"inst-dedup": ch}, instance_id="node-A")
    rounds = 0
    consumer = OB.OutboxConsumer(eng)
    while asyncio.run(consumer.run_once()) and rounds < 5:
        rounds += 1
    assert ch.calls == 1, f"同一事件只允许发送一次，实际 {ch.calls}"


def test_single_process_entry_has_same_im_api_surface():
    def im_paths(app):
        spec = app.openapi()
        return {p for p in spec.get("paths", {}) if p.startswith("/api/im")}

    import src.api.main as m
    import src.api.grape_server as gs
    a = im_paths(gs.app)
    b = im_paths(m.app)
    assert "/api/im/outbound" in a and "/api/im/outbound/{out_track_id}/retry" in a
    assert a == b, f"两入口 IM 端点集合不一致：{a ^ b}"




class _Rows:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeMySQLTextUpdatedAt:

    def __init__(self):
        self.indexes = {}
        self.created = []

    def execute(self, sql, params=()):
        low = sql.lower()
        if low.startswith("pragma table_info"):
            return _Rows([
                (0, "status", "varchar(32)", 0, "", 0),
                (1, "updated_at", "text", 0, "", 0),
            ])
        if "select seq_in_index" in low:
            return _Rows(self.indexes.get(params[1], []))
        if "information_schema.statistics" in low:
            idx = params[1] if len(params) > 1 else ""
            return _Rows([(1 if idx in self.indexes else 0,)])
        if low.startswith("create index"):
            self.created.append(sql)
            name = sql.split()[2]
            cols_sql = sql[sql.index("(") + 1: sql.rindex(")")]
            parts = []
            for i, part in enumerate(p.strip() for p in cols_sql.split(",")):
                m = re.match(r"`?(\w+)`?(?:\((\d+)\))?$", part)
                parts.append((i + 1, m.group(1), int(m.group(2)) if m.group(2) else None))
            self.indexes[name] = parts
            return _Rows([])
        return _Rows([])

    def commit(self):
        pass


def test_005_mysql_text_column_uses_prefix_index(monkeypatch, caplog):
    import logging
    m005 = _load_mig("005_outbox_purge_index")
    conn = _FakeMySQLTextUpdatedAt()
    with caplog.at_level(logging.WARNING):
        assert m005.ensure_purge_index(conn) is True
    assert len(conn.created) == 1
    created_sql = conn.created[0]
    assert "`updated_at`(20)" in created_sql
    assert "`status`" in created_sql
    with caplog.at_level(logging.WARNING):
        assert m005.ensure_purge_index(conn) is False
    assert len(conn.created) == 1
    assert "[005]" not in caplog.text


def test_005_sqlite_text_column_needs_no_prefix():
    import sqlite3
    m005 = _load_mig("005_outbox_purge_index")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_channel_outbound_card (status TEXT, updated_at TEXT)")
    assert m005.ensure_purge_index(conn) is True
    assert m005._index_usable(conn) is True
    assert m005.ensure_purge_index(conn) is False
    conn.close()


def test_005_full_column_index_on_text_column_is_not_silent(caplog):
    import logging
    m005 = _load_mig("005_outbox_purge_index")
    conn = _FakeMySQLTextUpdatedAt()
    conn.indexes[m005._IDX] = [(1, "status", None), (2, "updated_at", None)]
    with caplog.at_level(logging.ERROR):
        assert m005.ensure_purge_index(conn) is False
    assert conn.created == []
    assert "unusable" in caplog.text
