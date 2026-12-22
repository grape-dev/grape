"""Issue #7728: unified IM seen/dedup contract regressions."""
import time
import uuid

from src.domains.runtime.im import seen_store
from src.domains.runtime.im.adapters.common.seen import (
    SEEN_MAX, mark_seen, prune_seen, seen_key, trim_seen,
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
    store1 = SqliteDedupStore("")
    dedup1 = InboundDedup(store1)
    assert dedup1.try_claim(inst, msg) == Verdict.CLAIM
    assert dedup1.mark(inst, msg) is None
    assert store1.flush() >= 1
    store1.close()

    store2 = SqliteDedupStore("")
    try:
        dedup2 = InboundDedup(store2)
        assert dedup2.try_claim(inst, _msg("m-restart", Type.SLACK)) == Verdict.DROP
    finally:
        store2.close()
        _cleanup_dedup(inst, "m-restart")


def test_cross_channel_message_id_isolated():
    inst_a, inst_b = _uid("slack"), _uid("telegram")
    mid = _uid("shared-mid")
    store = SqliteDedupStore("")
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
    store = SqliteDedupStore("")
    try:
        assert store.try_claim(inst, mid, "tok-1", channel="dingtalk") is True
        assert store.seen(inst, mid, channel="dingtalk") is True
        assert store.try_claim(inst, mid, "tok-2", channel="dingtalk") is False
        assert store.mark(inst, mid, channel="dingtalk") is True
        store.release(inst, mid, channel="dingtalk")
        assert store.seen(inst, mid, channel="dingtalk") is False
        assert store.try_claim(inst, mid, "tok-3", channel="dingtalk") is True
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
    monkeypatch.setattr(mgmt_public, "inbound_dedup_apply_batch",
                        lambda ops: calls.__setitem__("batch", calls["batch"] + 1) or len(ops))
    store = SqliteDedupStore("")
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
    seen_store._STATES.pop(app_a, None)
    seen_store._STATES.pop(app_b, None)
    seen_store._PENDING.pop(app_a, None)
    seen_store._PENDING.pop(app_b, None)
    try:
        assert seen_store.check_and_mark_seen(app_a, mid, channel="slack") is True
        assert seen_store.check_and_mark_seen(app_a, mid, channel="slack") is False
        assert seen_store.check_and_mark_seen(app_b, mid, channel="telegram") is True
        assert seen_store.flush_seen_msg_ids(app_a, channel="slack") == 1
        # Simulate process restart: in-memory state gone, DB retains seen ids.
        seen_store._STATES.pop(app_a, None)
        seen_store._PENDING.pop(app_a, None)
        assert mid in seen_store.load_seen_ids(app_a, channel="slack")
        assert seen_store.check_and_mark_seen(app_a, mid, channel="slack") is False
    finally:
        seen_store._STATES.pop(app_a, None)
        seen_store._STATES.pop(app_b, None)
        seen_store._PENDING.pop(app_a, None)
        seen_store._PENDING.pop(app_b, None)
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
    assert seen_key("inst", "mid") == ("inst", "mid")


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
