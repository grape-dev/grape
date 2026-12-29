"""Issue #7665：待澄清通知在无 IM 目标/发送失败时留下结构化降级事实。

用例走真实生效路径：真实 Issue/渠道表解析目标与入队、真实 outbox 消费与过期、
真实 events 时间线写入。覆盖无目标、入队期无绑定、正常入队、终态投递失败、
过期、目标解析失败与聚合幂等。
"""
import asyncio
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.im import notify as N
from src.domains.runtime.im import outbox as OB
from src.domains.insight.observability import notify_degraded as ND

_RK_PREFIX = "gitcode:issue7665/"
_INST_PREFIX = "inst-7665-"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key LIKE ?", (_RK_PREFIX + "%",))
        c.execute("DELETE FROM issue WHERE repo_key LIKE ?", (_RK_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_channel_outbound_card WHERE installation_id LIKE ?",
                  (_INST_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_channel_chat_session_binding WHERE installation_id LIKE ?",
                  (_INST_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_channel_installation WHERE id LIKE ?",
                  (_INST_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_channel_lease WHERE installation_id LIKE ?",
                  (_INST_PREFIX + "%",))
        db.commit()


def setup_module():
    from src.api.db_setup import init_database
    init_database()


@pytest.fixture(autouse=True)
def _isolate_rows():
    _clean()
    yield
    _clean()


def _seed_issue(repo_key, number, uid):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status) "
            "VALUES (?,?,?,?,?)",
            (str(uid), "", repo_key, number, "awaiting_input"))
        db.commit()


def _seed_installation(inst, uid, *, with_binding, chat_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_t_channel_installation "
            "(id, channel_type, scope, owner_user_id, config, config_fingerprint, status) "
            "VALUES (?,?,?,?, '{}','', 'active')",
            (inst, "feishu", "user", str(uid)))
        if with_binding:
            c.execute(
                "INSERT OR REPLACE INTO grape_t_channel_chat_session_binding "
                "(id, installation_id, channel_type, channel_chat_id, chat_type) "
                "VALUES (?,?,?,?, 'p2p')",
                ("b-" + inst, inst, "feishu", chat_id))
        db.commit()


def _seed_lease(inst, owner):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_t_channel_lease "
            "(lease_key, channel_type, installation_id, lease_owner, updated_at) "
            "VALUES (?,?,?,?,?)",
            ("feishu:" + inst, "feishu", inst, owner, "2026-12-21 00:00:00"))
        db.commit()


def _degraded_events(repo_key):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT event_type, issue_id, summary, payload, idempotency_key, status, source "
            "FROM events WHERE repo_key=? AND event_type='runtime_blocked' ORDER BY seq",
            (repo_key,)).fetchall()
    return [(r[0], r[1], r[2], json.loads(r[3] or "{}"), r[4], r[5], r[6]) for r in rows]


class _OfflineEngine:
    instance_id = ""

    def __init__(self):
        self.supervisor = type("Sup", (), {"_channels": {}})()


def _dispatch(repo_key, number, text="请补充部署环境"):
    import src.domains.runtime.issues_center as IC
    IC.maybe_notify_review_point_status(repo_key, number, "awaiting_input", text)


def test_no_im_target_writes_timeline_degradation():
    repo_key, number, uid = _RK_PREFIX + "no-target", 766501, 766501
    _seed_issue(repo_key, number, uid)

    _dispatch(repo_key, number)

    events = _degraded_events(repo_key)
    assert len(events) == 1
    event_type, issue_id, summary, payload, idem_key, status, source = events[0]
    assert event_type == "runtime_blocked" and source == "system"
    assert issue_id == f"#{number}" and status == "completed"
    assert "通知未送达" in summary and f"#{number}" in summary
    assert payload == {
        "notice": "notify_degraded",
        "issue_number": number,
        "user_id": uid,
        "reason": ND.REASON_NO_IM_TARGET,
        "kind": ND.NOTIFY_DEGRADED_KIND_AWAITING_INPUT,
    }
    assert idem_key


def test_missing_binding_enqueues_failed_row_and_records_send_failed():
    repo_key, number, uid, inst = _RK_PREFIX + "no-binding", 766502, 766502, _INST_PREFIX + "02"
    _seed_issue(repo_key, number, uid)
    _seed_installation(inst, uid, with_binding=False)

    _dispatch(repo_key, number)

    track = OB.out_track_id(uid, "awaiting", repo_key, number, "feishu", inst)
    row = OB.get_row(track)
    assert row is not None and row["status"] == "failed"
    assert row["last_error"] == "no_binding"
    assert row["payload"]["repo_key"] == repo_key
    assert row["payload"]["issue_number"] == number
    assert row["payload"]["user_id"] == uid

    events = _degraded_events(repo_key)
    assert len(events) == 1
    assert events[0][3]["reason"] == ND.REASON_SEND_FAILED
    assert events[0][3]["user_id"] == uid


def test_queued_target_keeps_existing_behaviour_without_degradation():
    repo_key, number, uid, inst = _RK_PREFIX + "queued", 766503, 766503, _INST_PREFIX + "03"
    chat_id = "chat-7665-03"
    _seed_issue(repo_key, number, uid)
    _seed_installation(inst, uid, with_binding=True, chat_id=chat_id)

    _dispatch(repo_key, number)

    track = OB.out_track_id(uid, "awaiting", repo_key, number, "feishu", inst)
    row = OB.get_row(track)
    assert row is not None and row["status"] == "pending"
    assert row["channel_chat_id"] == chat_id
    assert _degraded_events(repo_key) == []


def test_outbox_terminal_delivery_failure_records_send_failed():
    repo_key, number, uid, inst = _RK_PREFIX + "delivery-fail", 766504, 766504, _INST_PREFIX + "04"
    _seed_issue(repo_key, number, uid)
    _seed_installation(inst, uid, with_binding=True, chat_id="chat-7665-04")
    _dispatch(repo_key, number)
    track = OB.out_track_id(uid, "awaiting", repo_key, number, "feishu", inst)
    _seed_lease(inst, "node-7665")

    consumer = OB.OutboxConsumer(_OfflineEngine(), instance_id="node-7665")
    for _ in range(OB.MAX_ATTEMPTS):
        asyncio.run(consumer.run_once())
        with db_lock:
            db.cursor().execute(
                "UPDATE grape_t_channel_outbound_card SET next_retry_at='' WHERE out_track_id=?",
                (track,))
            db.commit()

    row = OB.get_row(track)
    assert row["status"] == "failed" and row["attempt_count"] == OB.MAX_ATTEMPTS
    events = _degraded_events(repo_key)
    assert len(events) == 1
    assert events[0][3]["reason"] == ND.REASON_SEND_FAILED
    assert events[0][3]["issue_number"] == number


def test_outbox_expiry_records_send_failed():
    repo_key, number, uid, inst = _RK_PREFIX + "expired", 766505, 766505, _INST_PREFIX + "05"
    _seed_issue(repo_key, number, uid)
    _seed_installation(inst, uid, with_binding=True, chat_id="chat-7665-05")
    _dispatch(repo_key, number)
    track = OB.out_track_id(uid, "awaiting", repo_key, number, "feishu", inst)
    with db_lock:
        db.cursor().execute(
            "UPDATE grape_t_channel_outbound_card SET expires_at=? WHERE out_track_id=?",
            (OB.new_expiry(-60), track))
        db.commit()

    asyncio.run(OB.OutboxConsumer(_OfflineEngine()).run_once())

    assert OB.get_row(track)["status"] == "expired"
    events = _degraded_events(repo_key)
    assert len(events) == 1
    assert events[0][3]["reason"] == ND.REASON_SEND_FAILED


def test_timeline_write_is_idempotent_per_issue_reason_window():
    repo_key, number, uid = _RK_PREFIX + "idempotent", 766506, 766506
    first = ND.record_notify_degraded(
        repo_key=repo_key, issue_number=number, user_id=uid,
        reason=ND.REASON_NO_IM_TARGET)
    duplicate = ND.record_notify_degraded(
        repo_key=repo_key, issue_number=number, user_id=uid,
        reason=ND.REASON_NO_IM_TARGET)
    other_reason = ND.record_notify_degraded(
        repo_key=repo_key, issue_number=number, user_id=uid,
        reason=ND.REASON_SEND_FAILED)

    assert first > 0 and duplicate == first
    assert other_reason > 0 and other_reason != first
    events = _degraded_events(repo_key)
    assert [e[3]["reason"] for e in events] == [
        ND.REASON_NO_IM_TARGET, ND.REASON_SEND_FAILED]
    assert all(e[4] for e in events)
    assert "user" not in events[0][3]


def test_target_resolution_error_is_distinguished(monkeypatch):
    repo_key, number, uid = _RK_PREFIX + "target-error", 766507, 766507
    _seed_issue(repo_key, number, uid)

    def _boom(_uid):
        raise RuntimeError("mgmt db down")

    monkeypatch.setattr(N, "active_targets", _boom)
    _dispatch(repo_key, number)

    events = _degraded_events(repo_key)
    assert len(events) == 1
    assert events[0][3]["reason"] == ND.REASON_TARGET_RESOLUTION_ERROR
    assert "目标解析失败" in events[0][2]
