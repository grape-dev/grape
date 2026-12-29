import logging
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import issues_center as IC
from src.domains.runtime.im import notify as N

REPO = "gitcode:issue8311/notify-card"


def setup_module():
    from src.api.db_setup import init_database
    init_database()


def teardown_module():
    with db_lock:
        db.cursor().execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        db.commit()


@pytest.fixture()
def seeded_issue():
    def _seed(number, user_id, conv_id=""):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, number))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "status, conversation_id) VALUES (?,?,?,?,?,?,?)",
                (str(user_id), "", REPO, number, "通知卡测试", "awaiting_input", conv_id))
            db.commit()

    return _seed


def _action_ids(card):
    return [a.id for b in card.blocks if b.kind == "actions" for a in b.options]


def test_all_notification_cards_include_help_action():
    kinds = ["task", "awaiting", "pending_review", "done", "error", "stalled",
             "handoff_alert", "pipeline_failed", "runtime_stalled", "runtime_blocked",
             "channel_unavailable"]
    for kind in kinds:
        card = N.build_card(kind, text="x", repo_key="gitcode:o/r", issue_number=1)
        actions = [a for b in card.blocks if b.kind == "actions" for a in b.options]
        assert any(a.id == "help" and a.label == "❓ 帮助" for a in actions), kind
    _, text_card = N.build_cards_from_payload({
        "text": "x", "repo_key": "gitcode:o/r", "issue_number": 1, "kind": "awaiting"})
    assert "help" in _action_ids(text_card)


@pytest.mark.parametrize("status,kind", [
    ("pending_review", "pending_review"),
    ("awaiting_input", N.NOTIFY_KIND_AWAITING),
])
def test_status_notify_passes_resolved_conv_id(monkeypatch, seeded_issue, status, kind):
    number, user_id, conv_id = 831101, 831101, "conv-8311"
    seeded_issue(number, user_id, conv_id)
    captured = []

    def _spy_enqueue(uid, _kind, _text, **kw):
        captured.append((uid, _kind, kw))
        return True

    def _spy_outcome(uid, _kind, _text, **kw):
        captured.append((uid, _kind, kw))
        return N.NotifyOutcome(state=N.NotifyOutcomeState.QUEUED)

    monkeypatch.setattr(N, "enqueue_user_notify", _spy_enqueue)
    monkeypatch.setattr(N, "enqueue_user_notify_outcome", _spy_outcome)
    IC.maybe_notify_review_point_status(REPO, number, status, "请处理")

    assert len(captured) == 1
    uid, actual_kind, kw = captured[0]
    assert str(uid) == str(user_id)
    assert actual_kind == kind
    assert kw["conv_id"] == conv_id
    assert kw["repo_key"] == REPO and kw["issue_number"] == number

    card, _ = N.build_cards_from_payload({
        "kind": actual_kind, "text": "请处理", "repo_key": REPO,
        "issue_number": number, "conv_id": kw["conv_id"]})
    action_ids = _action_ids(card)
    assert "task-open" in action_ids
    assert "help" in action_ids


def test_resolver_failure_still_dispatches_and_warns(monkeypatch, seeded_issue, caplog):
    number, user_id = 831102, 831102
    seeded_issue(number, user_id, conv_id="")
    captured = []

    def _spy_outcome(uid, _kind, _text, **kw):
        captured.append((uid, kw))
        return N.NotifyOutcome(state=N.NotifyOutcomeState.QUEUED)

    def _boom(*_a, **_kw):
        raise RuntimeError("conversation resolver down")

    monkeypatch.setattr(IC, "_ensure_task_conversation", _boom)
    monkeypatch.setattr(N, "enqueue_user_notify_outcome", _spy_outcome)
    with caplog.at_level(logging.WARNING):
        IC.maybe_notify_review_point_status(REPO, number, "awaiting_input", "请补充信息")

    assert len(captured) == 1
    assert str(captured[0][0]) == str(user_id)
    assert captured[0][1]["conv_id"] == ""
    messages = [r.getMessage() for r in caplog.records]
    assert any("resolve targets" in m and "conversation resolver down" in m for m in messages)