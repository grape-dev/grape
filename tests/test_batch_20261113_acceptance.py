"""Issue #2261 批级验收（20261113）——IM 通知 outbox 移植到四进程后的功能验证。

覆盖：需求目的（跨进程不丢通知）+ 四进程适配（租约归属、只挂 A、迁移挂 db_setup）。

跑法（仓库根）：
    .venv/bin/python -m pytest -q tests/test_batch_20261113_acceptance.py

约定：全部用隔离 sqlite 库（tmp_path），网络/渠道全部打桩，不碰生产库。
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading

import pytest


# ---------------------------------------------------------------- fixtures

@pytest.fixture()
def ob_db(tmp_path, monkeypatch):
    """隔离库 + 启动迁移（001 + 004），返回路径。"""
    path = str(tmp_path / "acc.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    from src.domains.runtime.im import engine_wiring
    engine_wiring._reset_backend_cache()
    engine_wiring.run_startup_migration(path)
    return path


@pytest.fixture()
def clean_notify():
    from src.domains.runtime.im import notify as N
    N._reset_for_tests()
    yield
    N._reset_for_tests()


def _conn(db):
    return sqlite3.connect(db)


def seed_user_install(db, inst, user_id, *, channel="feishu", status="active",
                      chat_id="chat-1"):
    """种一条用户安装 + p2p 会话绑定（notify_user 解析目标用）。"""
    conn = _conn(db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status, config, updated_at) "
        "VALUES (?,?,'user',?,?, '{}', datetime('now'))",
        (inst, channel, str(user_id), status))
    if chat_id:
        conn.execute(
            "INSERT OR REPLACE INTO grape_t_channel_chat_session_binding "
            "(installation_id, channel_type, channel_chat_id, chat_type, updated_at) "
            "VALUES (?,?,?,'p2p', datetime('now'))", (inst, channel, chat_id))
    conn.commit()
    conn.close()


def seed_lease(db, inst, owner, channel="feishu"):
    """种一条安装租约（owner 决定哪个实例可投递）。"""
    conn = _conn(db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, installation_id, channel_type, lease_owner, lease_token, updated_at) "
        "VALUES (?,?,?,?,'tok', datetime('now'))",
        (f"{channel}:{inst}", inst, channel, owner))
    conn.commit()
    conn.close()


class Engine:
    """最小引擎替身：supervisor._channels + instance_id（_deliver 只用这两样）。"""

    def __init__(self, mapping, instance_id):
        self.instance_id = instance_id
        from tests.runtime.im.conftest import FakeSup
        self.supervisor = FakeSup(mapping)


# ---------------------------------------------------------------- 1. 跨进程不丢（需求核心）

def test_worker_process_enqueues_instead_of_dropping(ob_db, clean_notify, monkeypatch):
    """B/C 进程（无引擎）调 notify_user：不再 engine_down 丢通知，而是落 pending 等 A 补投。"""
    from src.domains.runtime.im import notify as N, outbox as OB, engine_wiring
    seed_user_install(ob_db, "inst-b", 101)
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(N, "_running_asgi_app", None)

    res = asyncio.run(N.notify_user(101, "task", "任务分配：T-1", repo_key="o/r",
                                    issue_number=7, dedupe=False))
    assert res["failed"] == ["feishu"] and res["skipped"].get("feishu") == "engine_down"
    track = OB.out_track_id(101, "task", "o/r", 7, "feishu", "inst-b")
    row = OB.get_row(track)
    assert row is not None and row["status"] == "pending"      # 行在，等租约持有者
    assert row["attempt_count"] == 0                            # 不算失败尝试
    assert row["payload"]["issue_number"] == 7


def test_no_binding_lands_failed_in_one_step(ob_db, clean_notify, monkeypatch):
    """无 p2p 绑定：一步落 failed/no_binding（不静默跳过、不留 pending）。"""
    from src.domains.runtime.im import notify as N, outbox as OB, engine_wiring
    seed_user_install(ob_db, "inst-nb", 102, chat_id="")
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(N, "_running_asgi_app", None)

    res = asyncio.run(N.notify_user(102, "task", "x", dedupe=False))
    assert res["skipped"].get("feishu") == "no_binding"
    track = OB.out_track_id(102, "task", "", 0, "feishu", "inst-nb")
    row = OB.get_row(track)
    assert row["status"] == "failed" and row["last_error"] == "no_binding"
    assert row["attempt_count"] == 0


# ---------------------------------------------------------------- 2. 幂等与互斥

def test_three_process_concurrent_enqueue_yields_one_row(ob_db, clean_notify):
    """A/B/C 三进程对同一事件并发入队 → 只有一行、只有一次发送机会。"""
    from src.domains.runtime.im import notify as N, outbox as OB, engine_wiring
    seed_user_install(ob_db, "inst-m", 201)
    engine_wiring.set_current_engine(None)
    track = OB.out_track_id(201, "task", "o/r", 9, "feishu", "inst-m")
    results = []

    async def one():
        r = await N.notify_user(201, "task", "并发", repo_key="o/r", issue_number=9,
                                dedupe=False)
        results.append(r)

    async def main():
        await asyncio.gather(one(), one(), one())

    asyncio.run(main())
    conn = _conn(ob_db)
    n = conn.execute("SELECT COUNT(*) FROM grape_t_channel_outbound_card").fetchone()[0]
    conn.close()
    assert n == 1, f"应只 1 行，实际 {n}"


def test_atomic_claim_has_single_winner(ob_db, clean_notify):
    """同一行被 8 个线程同时认领 → 恰好 1 个成功（跨进程/跨轮次防双发）。"""
    from src.domains.runtime.im import outbox as OB
    track = OB.out_track_id(301, "task", "o/r", 1, "feishu", "inst-c")
    OB.enqueue(out_track_id=track, installation_id="inst-c", channel_type="feishu",
               channel_chat_id="chat-1", payload={"kind": "task", "text": "t"},
               expires_at=OB.new_expiry())
    wins = []
    lock = threading.Lock()

    def worker():
        ok = OB.claim_for_sending(track)
        with lock:
            wins.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wins.count(True) == 1, f"应恰好 1 个赢家，实际 {wins}"


# ---------------------------------------------------------------- 3. 租约归属（多主控路由）

def test_claim_batch_only_takes_leased_installations(ob_db, clean_notify):
    """租约 owner=A 的行归 A；B 实例 claim 不到（不抢，防重复发送）。"""
    from src.domains.runtime.im import outbox as OB
    for inst, owner in (("inst-a1", "node-A"), ("inst-b1", "node-B")):
        seed_user_install(ob_db, inst, 401)
        seed_lease(ob_db, inst, owner)
        OB.enqueue(out_track_id=OB.out_track_id(401, "task", "o/r", 2, "feishu", inst),
                   installation_id=inst, channel_type="feishu", channel_chat_id="c",
                   payload={"kind": "task", "text": "t"}, expires_at=OB.new_expiry())

    a_rows = OB.claim_batch("node-A")
    b_rows = OB.claim_batch("node-B")
    assert [r["installation_id"] for r in a_rows] == ["inst-a1"]
    assert [r["installation_id"] for r in b_rows] == ["inst-b1"]
    # 再claim 一轮：两边都已被置 sending，不应重复取
    assert OB.claim_batch("node-A") == [] and OB.claim_batch("node-B") == []


# ---------------------------------------------------------------- 4. 消费者补投

def test_consumer_delivers_leased_pending_row(ob_db, clean_notify):
    """A 进程消费者把 B 进程入队的行补投出去：1 次投递、状态 sent。"""
    from tests.runtime.im.conftest import FakeChannel
    from src.domains.runtime.im import outbox as OB, engine_wiring
    seed_user_install(ob_db, "inst-d", 501)
    seed_lease(ob_db, "inst-d", "node-A")
    track = OB.out_track_id(501, "task", "o/r", 3, "feishu", "inst-d")
    OB.enqueue(out_track_id=track, installation_id="inst-d", channel_type="feishu",
               channel_chat_id="chat-1",
               payload={"kind": "task", "text": "补投", "repo_key": "o/r", "issue_number": 3},
               expires_at=OB.new_expiry())

    ch = FakeChannel()
    engine = Engine({"inst-d": ch}, "node-A")
    engine_wiring.set_current_engine(engine)
    consumer = OB.OutboxConsumer(engine)
    n = asyncio.run(consumer.run_once())
    engine_wiring.set_current_engine(None)

    assert n == 1 and ch.calls == 1
    assert OB.get_row(track)["status"] == "sent"


def test_consumer_skips_when_no_engine(ob_db, clean_notify):
    """B/C/D 进程没有引擎：消费者空转（0 行），行保持 pending 不被置失败。"""
    from src.domains.runtime.im import outbox as OB, engine_wiring
    seed_user_install(ob_db, "inst-e", 601)
    seed_lease(ob_db, "inst-e", "node-A")
    track = OB.out_track_id(601, "task", "o/r", 4, "feishu", "inst-e")
    OB.enqueue(out_track_id=track, installation_id="inst-e", channel_type="feishu",
               channel_chat_id="c", payload={"kind": "task", "text": "t"},
               expires_at=OB.new_expiry())
    engine_wiring.set_current_engine(None)
    assert asyncio.run(OB.OutboxConsumer(None).run_once()) == 0
    assert OB.get_row(track)["status"] == "pending"


# ---------------------------------------------------------------- 5. 失败退避与终态

def test_backoff_four_steps_then_failed(ob_db, clean_notify, monkeypatch):
    """1 首发 + 4 档退避（1/2/4/8s）= 5 次尝试，第 5 次失败落 failed 不再重试。"""
    from src.domains.runtime.im import outbox as OB
    track = OB.out_track_id(701, "task", "o/r", 5, "feishu", "inst-f")
    OB.enqueue(out_track_id=track, installation_id="inst-f", channel_type="feishu",
               channel_chat_id="c", payload={"kind": "task", "text": "t"},
               expires_at=OB.new_expiry())
    assert OB.claim_for_sending(track)
    expect = ["pending", "pending", "pending", "pending", "failed"]
    for i, want in enumerate(expect, 1):
        st = OB.mark_failed(track, f"e{i}")
        assert st == want, f"第 {i} 次失败应 {want}，实际 {st}"
        row = OB.get_row(track)
        assert row["attempt_count"] == i
        if want == "pending":
            assert row["next_retry_at"] != ""
            if st == "pending" and i < 5:
                OB.claim_for_sending(track)      # 模拟下一轮重新认领


def test_overdue_rows_expire_and_are_not_delivered(ob_db, clean_notify):
    """超过 expires_at（10min）的行置 expired，消费者不再投。"""
    from src.domains.runtime.im import outbox as OB
    track = OB.out_track_id(801, "task", "o/r", 6, "feishu", "inst-g")
    OB.enqueue(out_track_id=track, installation_id="inst-g", channel_type="feishu",
               channel_chat_id="c", payload={"kind": "task", "text": "t"},
               expires_at="2000-01-01 00:00:00")
    assert OB.expire_overdue() >= 1
    assert OB.get_row(track)["status"] == "expired"
    assert OB.claim_batch("") == []


def test_manual_retry_requeues_failed_row(ob_db, clean_notify):
    """failed/expired → pending（重置 attempts 与 TTL），消费者可再次投递。"""
    from tests.runtime.im.conftest import FakeChannel
    from src.domains.runtime.im import outbox as OB, engine_wiring
    seed_user_install(ob_db, "inst-h", 901)
    seed_lease(ob_db, "inst-h", "node-A")
    track = OB.out_track_id(901, "task", "o/r", 8, "feishu", "inst-h")
    OB.enqueue(out_track_id=track, installation_id="inst-h", channel_type="feishu",
               channel_chat_id="c", payload={"kind": "task", "text": "t"},
               expires_at=OB.new_expiry(), status="failed", last_error="send_failed")
    assert OB.requeue_for_retry(track)
    row = OB.get_row(track)
    assert row["status"] == "pending" and row["attempt_count"] == 0
    ch = FakeChannel()
    engine = Engine({"inst-h": ch}, "node-A")
    engine_wiring.set_current_engine(engine)
    assert asyncio.run(OB.OutboxConsumer(engine).run_once()) == 1
    engine_wiring.set_current_engine(None)
    assert ch.calls == 1 and OB.get_row(track)["status"] == "sent"


# ---------------------------------------------------------------- 6. 可观测（API 层）

def _route_deps():
    return {"user": {"id": 1, "org_id": 0}}


def test_status_endpoint_exposes_outbox_section(ob_db, clean_notify, monkeypatch):
    """/api/im/status 带 outbox 段（未送达计数 + 最近明细）。"""
    from src.domains.runtime.im import outbox as OB, engine_wiring
    from src.domains.mgmt.routes import im as route
    engine_wiring.set_current_engine(None)
    monkeypatch.setattr(route, "_engine", lambda: None)
    OB.enqueue(out_track_id=OB.out_track_id(1001, "task", "o/r", 10, "feishu", "inst-i"),
               installation_id="inst-i", channel_type="feishu", channel_chat_id="c",
               payload={"kind": "task", "text": "t", "user_id": 1001},
               expires_at=OB.new_expiry())
    body = route.im_engine_status(**_route_deps())
    assert "outbox" in body
    assert body["outbox"]["counts"]["pending"] == 1
    assert body["outbox"]["recent_undelivered"][0]["user_id"] == 1001


def test_outbound_listing_and_retry_endpoint(ob_db, clean_notify, monkeypatch):
    """/api/im/outbound 按状态筛；/retry 只放 failed/expired，404/400 分支齐全。"""
    from fastapi import HTTPException
    from src.domains.runtime.im import outbox as OB
    from src.domains.mgmt.routes import im as route

    track = OB.out_track_id(1002, "task", "o/r", 11, "feishu", "inst-j")
    OB.enqueue(out_track_id=track, installation_id="inst-j", channel_type="feishu",
               channel_chat_id="c", payload={"kind": "task", "text": "t"},
               expires_at=OB.new_expiry(), status="failed", last_error="send_failed")

    listed = route.im_outbound(status="failed", limit=50, **_route_deps())
    assert listed["total"] == 1 and listed["outbound"][0]["out_track_id"] == track

    ok = route.im_outbound_retry(track, **_route_deps())
    assert ok["requeued"] is True and OB.get_row(track)["status"] == "pending"

    with pytest.raises(HTTPException) as e404:
        route.im_outbound_retry("nope", **_route_deps())
    assert e404.value.status_code == 404

    OB.claim_for_sending(track)          # 置 sending：非 failed/expired
    with pytest.raises(HTTPException) as e400:
        route.im_outbound_retry(track, **_route_deps())
    assert e400.value.status_code == 400

# ---------------------------------------------------------------- 7. 性能整改（20261113）

def test_purge_index_created_by_migration(ob_db):
    """005：建 (status, updated_at) 索引（幂等，二次执行不重复建）。"""
    conn = _conn(ob_db)
    idx = {r[1] for r in conn.execute("PRAGMA index_list(grape_t_channel_outbound_card)")}
    conn.close()
    assert "idx_outbound_card_status_updated" in idx
    from src.domains.runtime.im import engine_wiring
    conn = _conn(ob_db)
    added = engine_wiring.ensure_notify_outbox_schema(conn)   # 再跑一次：幂等不报错
    conn.close()
    assert added == []


def test_purge_keeps_recent_and_pending(ob_db, clean_notify):
    """保留期清理：只删过期终态行；未投递(pending)与新终态行一律保留。"""
    from src.domains.runtime.im import outbox as OB
    old = OB._future_str(-10 * 86400)
    c = _conn(ob_db)

    def insert(track, status, updated_at):
        c.execute(
            "INSERT OR REPLACE INTO grape_t_channel_outbound_card "
            "(out_track_id, installation_id, channel_type, channel_chat_id, status, "
            " attempt_count, next_retry_at, expires_at, last_error, payload, "
            " updated_at, created_at) VALUES (?,?,?,?,?,0,'','','','{}',?,?)",
            (track, "inst-p", "feishu", "chat", status, updated_at, updated_at))

    insert("old-sent", "sent", old)
    insert("old-failed", "failed", old)
    insert("old-pending", "pending", old)          # 还要投 → 永不删
    insert("new-sent", "sent", OB._now_str())
    c.commit()
    c.close()

    assert OB.purge_old_rows(retention_days=7, limit=500) == 2
    left = {r[0] for r in _conn(ob_db).execute(
        "SELECT out_track_id FROM grape_t_channel_outbound_card")}
    assert left == {"old-pending", "new-sent"}, left
    # 0 天 = 关闭清理（排障期开关）
    assert OB.purge_old_rows(retention_days=0) == 0


def test_recent_undelivered_keeps_failed_and_hides_sent(ob_db, clean_notify):
    """收窄后仍返回 failed/expired（运维要看），只是不再扫 sent。"""
    from src.domains.runtime.im import outbox as OB
    for track, status in (("s-1", "sent"), ("f-1", "failed"), ("p-1", "pending")):
        OB.enqueue(out_track_id=track, installation_id="inst-q", channel_type="feishu",
                   channel_chat_id="c", payload={"kind": "task", "text": "t", "user_id": 7},
                   expires_at=OB.new_expiry(), status=status, last_error="boom")
    got = {r["out_track_id"] for r in OB.recent_undelivered(20)}
    assert got == {"f-1", "p-1"}, got


def test_bulk_marks_keep_retry_semantics(ob_db, clean_notify):
    """批量收尾与逐行版语义一致：5 次上限、退避写入、乐观锁不覆盖并发结果。"""
    from src.domains.runtime.im import outbox as OB

    tracks = []
    for i in range(3):
        t = f"bulk-{i}"
        OB.enqueue(out_track_id=t, installation_id="inst-r", channel_type="feishu",
                   channel_chat_id="c", payload={"kind": "task", "text": "t"},
                   expires_at=OB.new_expiry())
        OB.claim_for_sending(t)
        tracks.append(t)

    # 成功批量：一条 SQL 置 sent
    assert OB.mark_sent_many(tracks[:1]) == 1
    assert OB.get_row(tracks[0])["status"] == "sent"

    # 失败批量：第 1 次 pending（attempt=1 且写了 next_retry_at）
    st = OB.mark_failed_many([(tracks[1], "net"), (tracks[2], "net")])
    assert st == {tracks[1]: "pending", tracks[2]: "pending"}
    row = OB.get_row(tracks[1])
    assert row["attempt_count"] == 1 and row["next_retry_at"] != ""

    # 推到第 5 次：failed；不存在的 track 返回空串
    for _ in range(4):
        OB.claim_for_sending(tracks[1])
        OB.mark_failed_many([(tracks[1], "net")])
    assert OB.get_row(tracks[1])["status"] == "failed"
    assert OB.mark_failed_many([("nope", "x")]) == {"nope": ""}
