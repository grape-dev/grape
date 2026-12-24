"""Issue #7728: unified IM seen/dedup contract regressions."""
import time
import uuid

from src.domains.runtime.im import seen_store
from src.domains.runtime.im.adapters.common.seen import (
    SEEN_MAX, mark_seen, prune_seen, trim_seen,
)
from src.domains.runtime.im.channel import (
    ChatType, InboundMessage, MsgType, Source, Type,
)
from src.domains.runtime.im.engine.dedup import (
    InboundDedup, SqliteDedupStore, Verdict,
)


def _msg(mid: str, channel_type: Type = Type.SLACK) -> InboundMessage:
    return InboundMessage(
        event_id=f"evt-{mid}", message_id=mid,
        source=Source(channel_type=channel_type, chat_id="c1",
                      chat_type=ChatType.P2P),
        type=MsgType.TEXT, text="hi",
    )


def _uid(tag: str) -> str:
    return f"issue7728-{tag}-{uuid.uuid4().hex[:10]}"


def _cleanup_dedup(inst: str, *mids: str) -> None:
    from src.domains.mgmt import public as mgmt_public
    for mid in mids:
        mgmt_public.inbound_dedup_release(inst, mid)


def test_same_app_restart_does_not_replay():
    inst = _uid("restart")
    msg = _msg("m-restart", Type.SLACK)
    store1 = SqliteDedupStore()
    dedup1 = InboundDedup(store1)
    assert dedup1.try_claim(inst, msg) == Verdict.CLAIM
    assert dedup1.mark(inst, msg) is None
    assert store1.flush() >= 1
    store1.close()

    store2 = SqliteDedupStore()
    try:
        dedup2 = InboundDedup(store2)
        assert dedup2.try_claim(inst, _msg("m-restart", Type.SLACK)) == Verdict.DROP
    finally:
        store2.close()
        _cleanup_dedup(inst, "m-restart")


def test_cross_channel_message_id_isolated():
    inst_a, inst_b = _uid("slack"), _uid("telegram")
    mid = _uid("shared-mid")
    store = SqliteDedupStore()
    try:
        dedup = InboundDedup(store)
        assert dedup.try_claim(inst_a, _msg(mid, Type.SLACK)) == Verdict.CLAIM
        assert dedup.try_claim(inst_b, _msg(mid, Type.TELEGRAM)) == Verdict.CLAIM
        assert dedup.try_claim(inst_a, _msg(mid, Type.SLACK)) == Verdict.DROP
    finally:
        store.close()
        _cleanup_dedup(inst_a, mid)
        _cleanup_dedup(inst_b, mid)


def test_takeover_claim_lease_semantics_unchanged():
    inst = _uid("takeover")
    mid = _uid("m-claim")
    store = SqliteDedupStore()
    try:
        assert store.try_claim(inst, mid, "tok-1", channel="dingtalk") is True
        assert store.seen(inst, mid, channel="dingtalk") is True
        assert store.try_claim(inst, mid, "tok-2", channel="dingtalk") is False
        assert store.mark(inst, mid, channel="dingtalk") is True
        store.release(inst, mid, channel="dingtalk")
        assert store.seen(inst, mid, channel="dingtalk") is False
        assert store.try_claim(inst, mid, "tok-3", channel="dingtalk") is True
        assert store.mark(inst, mid, channel="dingtalk") is True
        store.flush()
        assert store.seen(inst, mid, channel="dingtalk") is True
    finally:
        store.close()
        _cleanup_dedup(inst, mid)


def test_persisted_mark_adds_no_extra_flush_write(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    inst = _uid("persisted")
    mid = _uid("m-persisted")
    calls = {"batch": 0, "load": 0}

    monkeypatch.setattr(mgmt_public, "inbound_dedup_load", lambda *_a, **_k: [])
    monkeypatch.setattr(mgmt_public, "inbound_dedup_claim", lambda *_a, **_k: True)
    monkeypatch.setattr(mgmt_public, "inbound_dedup_apply_batch",
                        lambda ops: calls.__setitem__("batch", calls["batch"] + 1) or len(ops))
    store = SqliteDedupStore()
    try:
        assert store.try_claim(inst, mid, "tok", channel="feishu") is True
        assert store.mark(inst, mid, persisted=True, channel="feishu") is True
        assert store.flush() == 0
        assert calls["batch"] == 0  # persisted mark drops claim pending -> no flush write
    finally:
        store.close()


def test_seen_store_app_restart_no_replay_and_cross_app_isolation(monkeypatch):
    app_a, app_b = _uid("seen-a"), _uid("seen-b")
    mid = _uid("seen-mid")
    seen_store._reset_for_tests(app_a)
    seen_store._reset_for_tests(app_b)
    try:
        assert seen_store.check_and_mark_seen(app_a, mid, channel="slack") is True
        assert seen_store.check_and_mark_seen(app_a, mid, channel="slack") is False
        assert seen_store.check_and_mark_seen(app_b, mid, channel="telegram") is True
        assert seen_store.flush_seen_msg_ids(app_a, channel="slack") == 1
        # Simulate process restart: in-memory state gone, DB retains seen ids.
        seen_store._reset_for_tests(app_a)
        assert mid in seen_store.load_seen_ids(app_a, channel="slack")
        assert seen_store.check_and_mark_seen(app_a, mid, channel="slack") is False
    finally:
        seen_store._reset_for_tests(app_a)
        seen_store._reset_for_tests(app_b)
        with seen_store.db_lock:
            c = seen_store.db.cursor()
            c.execute("DELETE FROM bot_seen_messages WHERE app_id IN (?,?)", (app_a, app_b))
            seen_store.db.commit()


def test_shared_helper_ttl_and_bound():
    seen = {}
    now = time.time()
    seen["old"] = now - 200000
    seen["new"] = now
    assert prune_seen(seen, now=now) == 1
    assert "old" not in seen and "new" in seen
    assert mark_seen(seen, "new", now=now) is False
    assert mark_seen(seen, "fresh", now=now) is True
    full = {f"m{i}": None for i in range(10)}
    trim_seen(full, 8)
    assert list(full) == ["m6", "m7", "m8", "m9"]
    assert SEEN_MAX >= 2000


def test_outbox_idle_poll_caches_owner_and_throttles_expire(monkeypatch):
    """Idle rounds reuse lease-owner lookup (5s cache) and expire sweep (10 rounds)."""
    import asyncio
    from types import SimpleNamespace
    import src.domains.runtime.im.outbox as OB

    calls = {"owned": 0, "pending": 0, "expire": 0}

    def _owned(_iid):
        calls["owned"] += 1
        return [("inst-x", "feishu")]

    def _pending(_now, _limit, _owned=None):
        calls["pending"] += 1
        return []

    def _expire():
        calls["expire"] += 1
        return 0

    monkeypatch.setattr(OB, "owned_installations", _owned)
    monkeypatch.setattr(OB, "_pending_rows", _pending)
    monkeypatch.setattr(OB, "expire_overdue", _expire)
    monkeypatch.setattr(OB, "claim_batch",
                        lambda instance_id, *, now=None, limit=OB.BATCH_LIMIT,
                        owned=None: (list(owned or []), _pending(now, limit, owned) and [])[1])

    consumer = OB.OutboxConsumer(SimpleNamespace(instance_id="inst-x"), "inst-x")
    for _ in range(5):
        assert asyncio.run(consumer.run_once()) == 0
    assert calls == {"owned": 1, "pending": 5, "expire": 1}


def test_takeover_claim_atomic_across_processes():
    inst, mid = _uid("xproc"), _uid("m-xproc")
    store1, store2 = SqliteDedupStore(), SqliteDedupStore()
    try:
        assert store1.try_claim(inst, mid, "tok-1", channel="dingtalk") is True
        assert store2.try_claim(inst, mid, "tok-2", channel="dingtalk") is False
        assert store2.seen(inst, mid, channel="dingtalk") is True
    finally:
        store1.close()
        store2.close()
        _cleanup_dedup(inst, mid)


def test_dedup_normal_path_one_roundtrip_per_message(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    import src.domains.runtime.im.engine.dedup as dedup_mod

    monkeypatch.setattr(dedup_mod, "_LOAD_REFRESH_SECS", 3600.0)
    inst = _uid("rt")
    mids = [_uid(f"m-rt-{i}") for i in range(3)]
    calls = {"load": 0, "claim": 0, "batch": 0}
    real_load = mgmt_public.inbound_dedup_load
    real_claim = mgmt_public.inbound_dedup_claim
    real_batch = mgmt_public.inbound_dedup_apply_batch

    def _load(installation_id, *args, **kwargs):
        if installation_id == inst:
            calls["load"] += 1
        return real_load(installation_id, *args, **kwargs)

    def _claim(installation_id, *args, **kwargs):
        if installation_id == inst:
            calls["claim"] += 1
        return real_claim(installation_id, *args, **kwargs)

    def _batch(ops):
        if any(op[0] == inst for op in ops):
            calls["batch"] += 1
        return real_batch(ops)

    monkeypatch.setattr(mgmt_public, "inbound_dedup_load", _load)
    monkeypatch.setattr(mgmt_public, "inbound_dedup_claim", _claim)
    monkeypatch.setattr(mgmt_public, "inbound_dedup_apply_batch", _batch)
    store = SqliteDedupStore()
    try:
        assert store.seen(inst, _uid("warm"), channel="feishu") is False
        assert calls == {"load": 1, "claim": 0, "batch": 0}
        calls.update(load=0, claim=0, batch=0)
        for mid in mids:
            assert store.try_claim(inst, mid, "tok", channel="feishu") is True
            assert store.mark(inst, mid, persisted=True, channel="feishu") is True
        assert store.flush() == 0
        rows = real_load(inst)
        assert {r[0] for r in rows} == set(mids)
    finally:
        store.close()
        _cleanup_dedup(inst, *mids)
    # 真实 DB 往返实测（按目标 installation 统计 mgmt 公共原语调用，不依赖拓扑）：
    # 冷启动 1 次 load（装载分区）；之后正常路径每条消息仅 1 次原子 claim，
    # 0 次热路径 load（分区刷新走后台线程），persisted mark 0 次 batch flush。
    assert calls == {"load": 0, "claim": len(mids), "batch": 0}


def test_refresh_db_read_does_not_hold_lock_across_partitions(monkeypatch):
    import threading
    from src.domains.mgmt import public as mgmt_public
    import src.domains.runtime.im.engine.dedup as dedup_mod

    monkeypatch.setattr(dedup_mod, "_LOAD_REFRESH_SECS", 3600.0)
    inst_a, inst_b = _uid("refresh-a"), _uid("refresh-b")
    warm_a, warm_b = _uid("warm-a"), _uid("warm-b")
    mid_a, mid_b = _uid("m-a"), _uid("m-b")
    real_load = mgmt_public.inbound_dedup_load
    entered = threading.Event()
    release = threading.Event()
    blocking = {"on": False}

    def _load(installation_id, *args, **kwargs):
        if blocking["on"] and installation_id == inst_a:
            entered.set()
            release.wait(2.0)
        return real_load(installation_id, *args, **kwargs)

    monkeypatch.setattr(mgmt_public, "inbound_dedup_load", _load)
    store = SqliteDedupStore()
    try:
        assert store.seen(inst_a, warm_a, channel="slack") is False
        assert store.seen(inst_b, warm_b, channel="slack") is False
        blocking["on"] = True
        worker = threading.Thread(target=store.refresh_loaded)
        worker.start()
        assert entered.wait(1.0)
        done = {}
        claim_thread = threading.Thread(
            target=lambda: done.__setitem__(
                "b", store.try_claim(inst_b, mid_b, "tok-b", channel="slack")))
        claim_thread.start()
        claim_thread.join(timeout=1.0)
        assert not claim_thread.is_alive(), "refresh DB read blocked partition claim"
        assert done.get("b") is True
        assert store.try_claim(inst_a, mid_a, "tok-a", channel="slack") is True
        assert store.mark(inst_a, mid_a, persisted=True, channel="slack") is True
        store.release(inst_a, mid_a, channel="slack")
        release.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
    finally:
        release.set()
        store.close()
        _cleanup_dedup(inst_a, warm_a, mid_a)
        _cleanup_dedup(inst_b, warm_b, mid_b)


def test_refresh_stale_snapshot_does_not_override_concurrent_claim(monkeypatch):
    import threading
    from src.domains.mgmt import public as mgmt_public
    import src.domains.runtime.im.engine.dedup as dedup_mod

    monkeypatch.setattr(dedup_mod, "_LOAD_REFRESH_SECS", 3600.0)
    inst, warm, mid = _uid("stale"), _uid("warm-stale"), _uid("m-stale")
    real_load = mgmt_public.inbound_dedup_load
    entered = threading.Event()
    release = threading.Event()
    blocking = {"on": False}

    def _load(installation_id, *args, **kwargs):
        rows = real_load(installation_id, *args, **kwargs)
        if blocking["on"] and installation_id == inst:
            entered.set()
            release.wait(2.0)
        return rows

    monkeypatch.setattr(mgmt_public, "inbound_dedup_load", _load)
    store = SqliteDedupStore()
    try:
        assert store.seen(inst, warm, channel="slack") is False
        blocking["on"] = True
        worker = threading.Thread(target=store.refresh_loaded)
        worker.start()
        assert entered.wait(1.0)
        # 刷新已读到 claim 前的旧快照；同分区并发 claim 在返回快照前落库并写内存。
        assert store.try_claim(inst, mid, "tok-stale", channel="slack") is True
        assert store.seen(inst, mid, channel="slack") is True
        release.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert store.seen(inst, mid, channel="slack") is True
        assert store.mark(inst, mid, persisted=True, channel="slack") is True
        assert store.try_claim(inst, mid, "tok-stale-2", channel="slack") is False
    finally:
        release.set()
        store.close()
        _cleanup_dedup(inst, warm, mid)


def test_idle_partition_stops_refresh_and_is_evicted(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    import src.domains.runtime.im.engine.dedup as dedup_mod

    monkeypatch.setattr(dedup_mod, "_LOAD_REFRESH_SECS", 3600.0)
    monkeypatch.setattr(dedup_mod, "_PARTITION_IDLE_SECS", 0.1)
    inst, mid = _uid("idle"), _uid("m-idle")
    calls = {"load": 0, "claim": 0}
    real_load = mgmt_public.inbound_dedup_load
    real_claim = mgmt_public.inbound_dedup_claim

    def _load(installation_id, *args, **kwargs):
        if installation_id == inst:
            calls["load"] += 1
        return real_load(installation_id, *args, **kwargs)

    def _claim(installation_id, *args, **kwargs):
        if installation_id == inst:
            calls["claim"] += 1
        return real_claim(installation_id, *args, **kwargs)

    monkeypatch.setattr(mgmt_public, "inbound_dedup_load", _load)
    monkeypatch.setattr(mgmt_public, "inbound_dedup_claim", _claim)
    store = SqliteDedupStore()
    fresh_mid = _uid("m-idle-fresh")
    try:
        assert store.seen(inst, mid, channel="slack") is False
        assert calls["load"] == 1
        assert store.refresh_loaded() == 1
        assert calls["load"] == 2
        time.sleep(0.15)
        assert store.refresh_loaded() == 0
        assert calls["load"] == 2
        assert store.seen(inst, mid, channel="slack") is False
        assert calls["load"] == 3
        # 空闲淘汰后新消息仍走文档化冷启动例外：load + claim 共 2 次 DB 往返。
        time.sleep(0.15)
        assert store.refresh_loaded() == 0
        calls["load"] = 0
        assert store.try_claim(inst, fresh_mid, "tok", channel="slack") is True
        assert calls == {"load": 1, "claim": 1}
    finally:
        store.close()
        _cleanup_dedup(inst, fresh_mid)


def test_failed_append_restart_does_not_replay(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    import src.domains.runtime.im.engine.dedup as dedup_mod
    monkeypatch.setattr(dedup_mod, "SEEN_FLUSH_INTERVAL_SECS", 3600.0)
    inst, mid = _uid("failrestart"), _uid("m-failrestart")
    real_batch = mgmt_public.inbound_dedup_apply_batch
    failures = {"left": 1}

    def _flaky_batch(ops):
        if failures["left"] > 0:
            failures["left"] -= 1
            raise RuntimeError("db still down")
        return real_batch(ops)

    monkeypatch.setattr(mgmt_public, "inbound_dedup_apply_batch", _flaky_batch)
    store1 = SqliteDedupStore()
    try:
        dedup1 = InboundDedup(store1)
        msg = _msg(mid, Type.SLACK)
        assert dedup1.try_claim(inst, msg) == Verdict.CLAIM
        dedup1.mark(inst, msg, persisted=False)
        assert store1.flush() == 0
        assert store1.seen(inst, mid, channel="slack") is True
        # 进程在 flush 失败后重启：claim 行仍在 → 不重放；待写标记在 store1 保留。
        store2 = SqliteDedupStore()
        try:
            assert InboundDedup(store2).try_claim(inst, _msg(mid, Type.SLACK)) == Verdict.DROP
        finally:
            store2.close()
        assert store1.flush() >= 1
        rows = {r[0]: r[1] for r in mgmt_public.inbound_dedup_load(inst)}
        assert rows.get(mid) == "marked"
    finally:
        store1.close()
        _cleanup_dedup(inst, mid)


def test_mark_not_persisted_requeues_until_flush(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    inst, mid = _uid("requeue"), _uid("m-requeue")
    batches = []
    monkeypatch.setattr(mgmt_public, "inbound_dedup_load", lambda *_a, **_k: [])
    monkeypatch.setattr(mgmt_public, "inbound_dedup_claim", lambda *_a, **_k: True)
    monkeypatch.setattr(mgmt_public, "inbound_dedup_apply_batch",
                        lambda ops: batches.append(list(ops)) or len(ops))
    store = SqliteDedupStore()
    try:
        assert store.try_claim(inst, mid, "tok", channel="slack") is True
        assert store.mark(inst, mid, persisted=False, channel="slack") is True
        assert store.flush() == 1
        assert batches and batches[0][0][:3] == (inst, mid, "marked")
        assert store.seen(inst, mid, channel="slack") is True
    finally:
        store.close()


def test_inbound_dedup_close_forwards_to_store():
    closed = []

    class _Store:
        def seen(self, *a, **k):
            return False

        def try_claim(self, *a, **k):
            return True

        def mark(self, *a, **k):
            return True

        def release(self, *a, **k):
            return None

        def close(self):
            closed.append(True)

    dedup = InboundDedup(_Store())
    dedup.close()
    assert closed == [True]


async def test_router_append_failure_keeps_claim_pending():
    from types import SimpleNamespace
    from src.domains.runtime.im.engine.router import Installation, Identity, Router
    from src.domains.runtime.im.engine.session import SessionBinding

    marked = []

    class _Dedup:
        def try_claim(self, inst_id, msg):
            return Verdict.CLAIM

        def mark(self, inst_id, msg, *, persisted=False):
            marked.append(persisted)

        def release(self, inst_id, msg):
            pass

    inst = Installation(installation_id="inst-a", channel_type="slack",
                        scope="user")
    binding = SessionBinding(installation_id="inst-a", binding_key="c1",
                             chat_type="p2p", scope="user")

    async def installations(_msg):
        return inst

    async def identity(_inst, _msg):
        return Identity(user_id="u1", unbound=False)

    async def append_message(_session, _msg):
        return False

    class _Bindings:
        def get(self, *_a):
            return binding

        def upsert(self, b):
            return b

    msg = _msg("m-router-append-fail", Type.SLACK)
    msg.skip_agent_run = True
    router = Router(
        installations=installations,
        identity=identity,
        bindings=_Bindings(),
        dedup=_Dedup(),
        replier=SimpleNamespace(),
        append_message=append_message,
    )
    assert await router.handle(SimpleNamespace(), msg) is None
    assert marked == [False], "append 未确认落库时不得以 persisted=True 丢弃 claim 待写"


def test_mark_seen_persist_failure_logged(caplog):
    seen = {}

    def _boom(_key):
        raise RuntimeError("db down")

    with caplog.at_level("WARNING"):
        assert mark_seen(seen, "m-persist-fail", persist=_boom) is True
    assert "m-persist-fail" in seen
    assert any("seen persist callback failed" in r.message for r in caplog.records)


def test_load_seen_entries_expire_with_shared_ttl():
    from src.domains.runtime.im.adapters.common.seen import (
        SEEN_TTL_SECS, load_seen,
    )
    seen = load_seen(["m-old", "m-new"])
    assert isinstance(seen["m-old"], float)
    later = time.time() + SEEN_TTL_SECS + 1
    assert mark_seen(seen, "m-old", now=later) is True
    assert "m-new" not in seen


def test_seen_store_background_flush_and_cleanup_mapping(monkeypatch):
    app, mid = _uid("seen-bg"), _uid("m-seen-bg")
    seen_store._reset_for_tests(app)
    try:
        assert seen_store.check_and_mark_seen(app, mid, channel="slack") is True
        assert seen_store._FLUSH_THREAD is not None
        assert seen_store._FLUSH_THREAD.is_alive()
        seen_store.flush_all_pending()
        assert mid in seen_store.load_seen_ids(app, channel="slack")
        seen_store.cleanup_seen_msg_ids(app, channel="slack")
        assert seen_store._channel_for_app(app, "") == ""
    finally:
        seen_store._reset_for_tests(app)
        with seen_store.db_lock:
            c = seen_store.db.cursor()
            c.execute("DELETE FROM bot_seen_messages WHERE app_id=?", (app,))
            seen_store.db.commit()


def test_seen_store_load_merges_ids_added_during_db_failure(monkeypatch):
    app = _uid("seen-merge")
    mid_old, mid_local, mid_new = _uid("db-old"), _uid("local"), _uid("new")
    seen_store._reset_for_tests(app)
    loads = {"n": 0}

    def _load(_app, channel="feishu"):
        loads["n"] += 1
        if loads["n"] == 1:
            return None
        return [mid_old]

    monkeypatch.setattr(seen_store, "_load_seen_msg_ids", _load)
    try:
        assert seen_store.check_and_mark_seen(app, mid_local, channel="slack") is True
        assert seen_store.check_and_mark_seen(app, mid_new, channel="slack") is True
        ids = seen_store.load_seen_ids(app, channel="slack")
        assert mid_old in ids and mid_local in ids and mid_new in ids
        assert seen_store.check_and_mark_seen(app, mid_local, channel="slack") is False
    finally:
        seen_store._reset_for_tests(app)


def test_outbox_run_backs_off_to_cap(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import src.domains.runtime.im.outbox as OB

    timeouts = []
    consumer = OB.OutboxConsumer(SimpleNamespace(instance_id="inst-b"),
                                 "inst-b", poll_interval=0.01)

    async def _run_once():
        return 0

    async def _fake_wait(tasks, *, timeout, return_when):
        timeouts.append(round(timeout, 4))
        if len(timeouts) >= 4:
            consumer._stopped.set()
        return set(), set(tasks)

    monkeypatch.setattr(consumer, "run_once", _run_once)
    monkeypatch.setattr(OB, "MAX_IDLE_POLL_INTERVAL", 0.04)
    monkeypatch.setattr(OB.asyncio, "wait", _fake_wait)
    asyncio.run(asyncio.wait_for(consumer.run(), 2.0))
    assert timeouts == [0.01, 0.02, 0.04, 0.04]


def test_outbox_run_wake_resumes_polling():
    import asyncio
    from types import SimpleNamespace
    import src.domains.runtime.im.outbox as OB

    calls = []
    consumer = OB.OutboxConsumer(SimpleNamespace(instance_id="inst-w"),
                                 "inst-w", poll_interval=5.0)

    async def _run_once():
        calls.append(time.time())
        return 0

    consumer.run_once = _run_once

    async def _main():
        task = asyncio.create_task(consumer.run())
        try:
            await asyncio.sleep(0.05)
            assert len(calls) == 1
            OB.notify_outbox_wake()
            await asyncio.sleep(0.05)
            assert len(calls) >= 2
        finally:
            consumer._stopped.set()
            OB.notify_outbox_wake()
            await asyncio.wait_for(task, 1.0)

    asyncio.run(_main())


def test_outbox_run_keeps_wake_arriving_during_run_once():
    import asyncio
    from types import SimpleNamespace
    import src.domains.runtime.im.outbox as OB

    calls = []
    consumer = OB.OutboxConsumer(SimpleNamespace(instance_id="inst-wr"),
                                 "inst-wr", poll_interval=5.0)

    async def _run_once():
        calls.append(time.time())
        if len(calls) == 1:
            OB.notify_outbox_wake()
            await asyncio.sleep(0)  # 唤醒在本轮 run_once 内生效
        return 0

    consumer.run_once = _run_once

    async def _main():
        task = asyncio.create_task(consumer.run())
        try:
            await asyncio.sleep(0.1)
            assert len(calls) >= 2
        finally:
            consumer._stopped.set()
            OB.notify_outbox_wake()
            await asyncio.wait_for(task, 1.0)

    asyncio.run(_main())


def test_cross_process_release_becomes_visible(monkeypatch):
    import src.domains.runtime.im.engine.dedup as dedup_mod
    from src.domains.runtime.im.adapters.common.seen import SEEN_FLUSH_INTERVAL_SECS
    # 生产默认刷新窗口与落库节拍一致；用例注入更短周期以验证后台刷新节拍本身。
    assert dedup_mod._LOAD_REFRESH_SECS == SEEN_FLUSH_INTERVAL_SECS
    monkeypatch.setattr(dedup_mod, "_LOAD_REFRESH_SECS", 0.05)
    inst, mid = _uid("xrelease"), _uid("m-xrelease")
    store1, store2 = SqliteDedupStore(), SqliteDedupStore()
    try:
        assert store1.try_claim(inst, mid, "tok-1", channel="dingtalk") is True
        assert store2.try_claim(inst, mid, "tok-2", channel="dingtalk") is False
        assert store2.seen(inst, mid, channel="dingtalk") is True
        store1.release(inst, mid, channel="dingtalk")
        deadline = time.monotonic() + 1.0
        while store2.seen(inst, mid, channel="dingtalk") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert store2.seen(inst, mid, channel="dingtalk") is False
        assert store2.try_claim(inst, mid, "tok-3", channel="dingtalk") is True
    finally:
        store1.close()
        store2.close()
        _cleanup_dedup(inst, mid)


def test_released_row_not_resurrected_by_flush_or_apply_batch(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    import src.domains.runtime.im.engine.dedup as dedup_mod
    monkeypatch.setattr(dedup_mod, "SEEN_FLUSH_INTERVAL_SECS", 3600.0)
    inst, mid = _uid("noresurrect"), _uid("m-noresurrect")
    try:
        mgmt_public.inbound_dedup_claim(inst, mid, "tok")
        store = SqliteDedupStore()
        try:
            assert store.mark(inst, mid, persisted=False, channel="slack") is True
            store.release(inst, mid, channel="slack")
            assert store.flush() == 0
        finally:
            store.close()
        assert mgmt_public.inbound_dedup_seen(inst, mid) is False

        # 旧快照在跨进程 release 后到达：marked 不得把已删除的去重位复活。
        mgmt_public.inbound_dedup_claim(inst, mid, "tok-2")
        mgmt_public.inbound_dedup_release(inst, mid)
        mgmt_public.inbound_dedup_apply_batch([(inst, mid, "marked", "")])
        assert mgmt_public.inbound_dedup_seen(inst, mid) is False
        # 入站保存 + marked 同样只推进已存在 claim，不复活已释放行。
        mgmt_public.inbound_dedup_claim(inst, mid, "tok-3")
        mgmt_public.inbound_dedup_release(inst, mid)
        mgmt_public.inbound_message_save_and_mark(inst, mid, "c1", "u1", "hi")
        assert mgmt_public.inbound_dedup_seen(inst, mid) is False
    finally:
        _cleanup_dedup(inst, mid)


def test_bad_im_env_values_fall_back_to_defaults():
    import os
    import subprocess
    import sys
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    env = dict(os.environ)
    env.update({
        "GRAPE_IM_SEEN_FLUSH_INTERVAL": "abc",
        "GRAPE_IM_OUTBOX_POLL_INTERVAL": "0",
        "GRAPE_IM_OUTBOX_MAX_IDLE_POLL_INTERVAL": "nan",
        "GRAPE_IM_OUTBOX_OWNED_CACHE_TTL_SECONDS": "inf",
        "GRAPE_IM_OUTBOX_EXPIRE_EVERY_ROUNDS": "0",
        "GRAPE_IM_DEDUP_PARTITION_IDLE_SECS": "abc",
        "GRAPE_IM_DEDUP_PARTITION_LOCK_STRIPES": "0",
    })
    probe = (
        "from src.domains.runtime.im.adapters.common.seen import SEEN_FLUSH_INTERVAL_SECS as s\n"
        "from src.domains.runtime.im import outbox as o\n"
        "from src.domains.runtime.im.engine import dedup as d\n"
        "assert s == 3.0, s\n"
        "assert o.POLL_INTERVAL == 1.0, o.POLL_INTERVAL\n"
        "assert o.MAX_IDLE_POLL_INTERVAL == 5.0, o.MAX_IDLE_POLL_INTERVAL\n"
        "assert o.OWNED_CACHE_TTL_SECONDS == 5.0, o.OWNED_CACHE_TTL_SECONDS\n"
        "assert o.EXPIRE_EVERY_ROUNDS == 10, o.EXPIRE_EVERY_ROUNDS\n"
        "assert d._PARTITION_IDLE_SECS == 60.0, d._PARTITION_IDLE_SECS\n"
        "assert d._PARTITION_LOCK_STRIPES == 64, d._PARTITION_LOCK_STRIPES\n"
        "print('OK')\n"
    )
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                       text=True, cwd=root, env=env, timeout=300)
    assert r.returncode == 0, f"bad IM env values broke import: {r.stderr[-800:]}"


def test_seen_callbacks_wired_for_all_five_channels(monkeypatch, tmp_path):
    from src.domains.runtime.im import engine_wiring
    from src.domains.runtime.im.channel.channel import ChannelConfig
    from src.domains.runtime.im.channel.registry import ChannelRegistry
    from src.domains.runtime.im.channel.types import Scope, Type

    calls = []
    monkeypatch.setattr(seen_store, "load_seen_ids",
                        lambda app, channel="": calls.append(("load", app, channel)) or [])
    monkeypatch.setattr(seen_store, "check_and_mark_seen",
                        lambda app, mid, channel="": calls.append(("persist", app, mid, channel)) or True)
    monkeypatch.setattr(seen_store, "cleanup_seen_msg_ids",
                        lambda app, channel="": calls.append(("cleanup", app, channel)))

    def _lookup(_db_path, app_id):
        return {"installation_id": f"inst-{app_id}"}

    monkeypatch.setattr(engine_wiring, "_lookup_installation_by_app_sync", _lookup)
    engine = engine_wiring.ImEngine(
        str(tmp_path / "im.db"), registry=ChannelRegistry(),
        lease_store=object(), scan_interval=3600)
    engine._channel_factory = lambda cfg, ch_type, sender_cls, build_channel, sender_factory=None: (
        build_channel(cfg, "sender-stub"))

    cases = [
        ("dingtalk", engine._dingtalk_factory, Type.DINGTALK, "app-dt"),
        ("wecom", engine._wecom_factory, Type.WECOM, "app-wc"),
        ("slack", engine._slack_factory, Type.SLACK, "app-sl"),
        ("telegram", engine._telegram_factory, Type.TELEGRAM, "app-tg"),
        ("wechat", engine._wechat_factory, Type.WECHAT, "app-wx"),
    ]
    for channel_type, factory, typ, app_id in cases:
        cfg = ChannelConfig(type=typ, raw={"app_id": app_id, "app_secret": "sec"},
                            installation_id=f"i-{app_id}", scope=Scope.USER)
        ch = factory(cfg)
        assert ch is not None, channel_type
        ch._seen_loader()
        ch._seen_persist("m-wire")
        ch._seen_cleanup()
        identity = f"inst-{app_id}"
        assert ("load", identity, channel_type) in calls, calls
        assert ("persist", identity, "m-wire", channel_type) in calls, calls
        assert ("cleanup", identity, channel_type) in calls, calls
