from __future__ import annotations

import re

from src.api.external_node_report import (
    EXTERNAL_SOURCE,
    NODE_EVENT_TYPE,
    build_external_node_event,
    external_report_idempotency_key,
)

_KEY_RE = re.compile(r"^[A-Za-z0-9_:.\-]{1,128}$")


def test_same_issue_node_session_yields_same_key():
    a = external_report_idempotency_key(2792, "issue", "sess-1")
    b = external_report_idempotency_key("2792", "issue", "sess-1")
    assert a == b


def test_key_distinguishes_issue_node_and_session():
    base = external_report_idempotency_key(2792, "issue", "sess-1")
    assert base != external_report_idempotency_key(2793, "issue", "sess-1")
    assert base != external_report_idempotency_key(2792, "coding", "sess-1")
    assert base != external_report_idempotency_key(2792, "issue", "sess-2")


def test_key_is_safe_for_event_store_constraint():
    for node, session in (("issue", ""), ("编码节点", "sess/1 with spaces"),
                          ("coding", "s" * 300)):
        key = external_report_idempotency_key(2792, node, session)
        assert _KEY_RE.match(key), key
        assert len(key) <= 128


def test_event_fields_mark_source_and_node():
    ev = build_external_node_event(
        2792, "issue", '{"conclusion": "Spec 已确认"}',
        task_id=7, session="sess-1", actor="alice")
    assert ev["event_type"] == NODE_EVENT_TYPE == "a2a_event"
    assert ev["source"] == EXTERNAL_SOURCE == "external"
    assert ev["agent_type"] == "issue"
    assert ev["issue_id"] == "#2792"
    assert ev["status"] == "completed"
    assert ev["payload"]["external"] is True
    assert ev["payload"]["node"] == "issue"
    assert ev["payload"]["issue_number"] == 2792
    assert ev["payload"]["task_id"] == 7
    assert ev["payload"]["session"] == "sess-1"
    assert ev["actor"] == "alice"
    assert ev["result"] == '{"conclusion": "Spec 已确认"}'


def test_event_idempotency_key_matches_helper():
    ev = build_external_node_event(2792, "qa", "结论", session="sess-9")
    assert ev["idempotency_key"] == external_report_idempotency_key(2792, "qa", "sess-9")


def test_event_title_names_node_and_is_not_a_bare_event_type():
    ev = build_external_node_event(2792, "coding", "结论")
    assert "coding" in ev["title"]
    assert ev["title"] not in ("a2a_event", "issue_opened")
