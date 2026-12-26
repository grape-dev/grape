import asyncio

from src.domains.runtime.im.adapters.feishu.inbound import parsed_to_inbound
from src.domains.runtime.im.channel import InboundMessage, Source, ChatType, MsgType, Type
from src.domains.runtime.im.engine.dedup import InMemoryDedupStore, InboundDedup, Verdict


def _msg(mid: str) -> InboundMessage:
    return InboundMessage(
        event_id=f"evt-{mid}", message_id=mid,
        source=Source(channel_type=Type.FEISHU, chat_id="oc", chat_type=ChatType.P2P),
        type=MsgType.TEXT, text="hi",
    )


def test_first_claim_then_drop():
    dedup = InboundDedup(InMemoryDedupStore())
    assert dedup.try_claim("inst1", _msg("m1")) == Verdict.CLAIM
    assert dedup.try_claim("inst1", _msg("m1")) == Verdict.DROP


def test_mark_prevents_reprocess():
    dedup = InboundDedup(InMemoryDedupStore())
    msg = _msg("m2")
    dedup.try_claim("inst1", msg)
    dedup.mark("inst1", msg)
    assert dedup.try_claim("inst1", _msg("m2")) == Verdict.DROP


def test_infra_error_releases_claim():
    store = InMemoryDedupStore()
    dedup = InboundDedup(store)
    msg = _msg("m3")
    assert dedup.try_claim("inst1", msg) == Verdict.CLAIM
    dedup.release("inst1", msg)
    assert dedup.try_claim("inst1", _msg("m3")) == Verdict.CLAIM


def test_seen_survives_restart():
    store = InMemoryDedupStore()
    dedup = InboundDedup(store)
    msg = _msg("m4")
    dedup.try_claim("inst1", msg)
    dedup.mark("inst1", msg)
    dedup_after_restart = InboundDedup(store)
    assert dedup_after_restart.try_claim("inst1", _msg("m4")) == Verdict.DROP


def test_installation_isolation():
    dedup = InboundDedup(InMemoryDedupStore())
    assert dedup.try_claim("instA", _msg("m5")) == Verdict.CLAIM
    assert dedup.try_claim("instB", _msg("m5")) == Verdict.CLAIM
