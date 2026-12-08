"""Issue #5453：patrol 新增断链/停滞 findings 送达 Issue 归属人 IM（与 webhook 并存）。"""
from __future__ import annotations

import json
import os

os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.api import patrol
from src.domains.runtime import public as _rt


def _finding(task_id="t-1", reason="no_handoff_evidence", agent="coding",
             minutes=12.5, question=""):
    detail = {"reason": reason, "agent_type": agent, "completed_at": "2026-01-01T00:00:00",
              "age_minutes": minutes}
    if question:
        detail["question_text"] = question
    return {
        "kind": "broken_chain", "task_id": task_id, "event_seq": 0,
        "repo_key": "gitcode:o/r", "issue_id": "#7",
        "detail": json.dumps(detail, ensure_ascii=False), "suggestion": "",
    }


def test_notify_new_findings_uses_stalled_card(monkeypatch):
    calls = []
    monkeypatch.setattr(_rt, "task_event_seqs", lambda ids, chunk=500: {"t-1": 99})
    monkeypatch.setattr(_rt, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {"issue_owner": True})
    n = patrol.notify_patrol_findings([_finding()], known=set())
    assert n == 1
    kw = calls[0]
    assert kw["kind"] == "stalled"
    assert kw["issue_number"] == "7"
    assert kw["stage"] == "coding"
    assert kw["stalled_minutes"] == 12.5
    assert "未交接" in kw["reason"]
    assert kw["discriminator"] == "coding:2026-01-01T00:00:00"
    assert kw["event_url"] == kw["retry_url"]


def test_notify_question_unanswered_carries_text(monkeypatch):
    calls = []
    monkeypatch.setattr(_rt, "task_event_seqs", lambda ids, chunk=500: {})
    monkeypatch.setattr(_rt, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {"issue_owner": True})
    n = patrol.notify_patrol_findings(
        [_finding(reason="question_unanswered", question="请确认是否继续？")], known=set())
    assert n == 1
    kw = calls[0]
    assert "结果含提问" in kw["reason"]
    assert kw["question_text"] == "请确认是否继续？"


def test_known_findings_not_notified(monkeypatch):
    calls = []
    monkeypatch.setattr(_rt, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {})
    f = _finding()
    n = patrol.notify_patrol_findings([f], known={(f["kind"], f["task_id"])})
    assert n == 0 and calls == []


def test_dispatch_failure_does_not_break_round(monkeypatch):
    def _boom(**kw):
        raise RuntimeError("notify down")

    monkeypatch.setattr(_rt, "task_event_seqs", lambda ids, chunk=500: {})
    monkeypatch.setattr(_rt, "dispatch_observability_notification", _boom)
    assert patrol.notify_patrol_findings([_finding()], known=set()) == 0

def test_dispatch_no_channel_does_not_count_as_sent(monkeypatch):
    calls = []
    monkeypatch.setattr(_rt, "task_event_seqs", lambda ids, chunk=500: {})
    monkeypatch.setattr(_rt, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {"issue_owner": False,
                                                          "repo_group": False,
                                                          "channels": []})
    assert patrol.notify_patrol_findings([_finding()], known=set()) == 0
    assert len(calls) == 1


def test_same_episode_known_is_suppressed(monkeypatch):
    calls = []
    monkeypatch.setattr(_rt, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {"issue_owner": True})
    f = _finding()
    known = {(f["kind"], f["task_id"])}
    episodes = {(f["kind"], f["task_id"]): {"2026-01-01T00:00:00"}}
    assert patrol.notify_patrol_findings(
        [f], known=known, known_episodes=episodes) == 0
    assert calls == []


def test_new_episode_after_recovery_notifies_again(monkeypatch):
    calls = []
    monkeypatch.setattr(_rt, "task_event_seqs", lambda ids, chunk=500: {})
    monkeypatch.setattr(_rt, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {"issue_owner": True})
    f = _finding()
    f["detail"] = json.dumps({"reason": "no_handoff_evidence", "agent_type": "coding",
                              "completed_at": "2026-01-02T00:00:00", "age_minutes": 12.5})
    known = {(f["kind"], f["task_id"])}
    episodes = {(f["kind"], f["task_id"]): {"2026-01-01T00:00:00"}}
    assert patrol.notify_patrol_findings(
        [f], known=known, known_episodes=episodes) == 1
    assert calls[0]["discriminator"] == "coding:2026-01-02T00:00:00"
