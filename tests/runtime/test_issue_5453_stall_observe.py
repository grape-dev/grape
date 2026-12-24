"""Issue #5453：形态②提问启发式 + 停滞通知携带卡片四要素 + episode 幂等键。"""
from __future__ import annotations

import json
import time

import pytest

from src.domains.runtime.engine import stall_observe as so
from src.domains.runtime.engine import stall_observe


@pytest.mark.parametrize("text,expect", [
    ("请确认是否继续？", True),
    ("需要你补充仓库地址", True),
    ("选 A 还是 B?", True),
    ("已完成实现并提交 PR", False),
    ("", False),
    ("测试通过，无问题。", False),
])
def test_result_looks_like_question(text, expect):
    assert stall_observe.result_looks_like_question(text) is expect


def test_sweep_notification_carries_stage_minutes_reason(monkeypatch):
    snapshot = {
        "status": "running",
        "effective_silent_sec": 720,
        "effective_progress": {"last_at": "2026-01-01T00:00:00", "long_running_hint": False},
        "device_health": {"healthy": True, "status": "online"},
        "log_connected": True,
        "heartbeat_at": "2026-01-01T00:01:00",
    }
    stall = {"stalled": True, "reason": so.STALL_REASON_HEARTBEAT_ONLY,
             "effective_silent_sec": 720, "threshold_sec": 600, "signal": "ok"}
    task = {"id": "t1", "repo_key": "gitcode:o/r", "issue_id": "#5453",
            "agent_type": "coding", "status": "running"}
    monkeypatch.setattr(so, "stall_observe_enabled", lambda cfg=None: True)
    monkeypatch.setattr(so, "_load_running_tasks", lambda limit=200: [task])
    monkeypatch.setattr(so, "stall_threshold_sec", lambda t, cfg=None: (600.0, "default"))
    monkeypatch.setattr(so, "_load_task_messages", lambda tid, limit=200: [])
    monkeypatch.setattr(so, "compute_progress_snapshot",
                        lambda *a, **kw: snapshot)
    monkeypatch.setattr(so, "evaluate_stall", lambda *a, **kw: stall)
    monkeypatch.setattr(so, "effective_threshold", lambda s, b, task=None: b)
    monkeypatch.setattr(so, "_append_stall_diagnostic", lambda *a, **kw: True)
    monkeypatch.setattr(so, "record_observability_timeline", lambda *a, **kw: 1)
    monkeypatch.setattr(so, "build_retry_url", lambda t: "https://x/e/9")
    calls = []
    monkeypatch.setattr(so, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {})
    assert so.sweep_stall_observability(now_epoch=time.time()) == 1
    kw = calls[0]
    assert kw["kind"] == "runtime_stalled"
    assert kw["discriminator"] == "t1:2026-01-01T00:00:00"
    assert kw["stage"] == "coding"
    assert kw["stalled_minutes"] == pytest.approx(12.0)
    assert kw["reason"] == so.STALL_REASON_LABELS[so.STALL_REASON_HEARTBEAT_ONLY]
    assert kw["retry_url"] == "https://x/e/9"


def test_dispatch_forwards_episode_and_card_fields(monkeypatch):
    from src.domains.runtime.im import notify as _notify
    captured = {}

    def _owner(repo_key, issue_number, kind, text, *, event_key="", event_url="",
               issue_title="", stage="", stalled_minutes=0, reason="",
               question_text="", retry_url=""):
        # 显式签名（不用 **kw）：dispatch 传了生产契约不存在的参数会 TypeError，
        # 从而让下方 issue_owner 断言失败，避免旧桩吞掉真实契约错误。
        captured["owner"] = dict(
            repo_key=repo_key, issue_number=issue_number, kind=kind, text=text,
            event_key=event_key, event_url=event_url, issue_title=issue_title,
            stage=stage, stalled_minutes=stalled_minutes, reason=reason,
            question_text=question_text, retry_url=retry_url)

    def _group(repo_key, kind, text, **kw):
        captured["group"] = dict(kw, repo_key=repo_key, kind=kind, text=text)
        return {"queued": 1, "reason": ""}

    monkeypatch.setattr(_notify, "notify_issue_event", _owner)
    monkeypatch.setattr(_notify, "notify_repo_group", _group)
    out = so.dispatch_observability_notification(
        repo_key="gitcode:o/r", issue_number="7", kind="runtime_stalled", text="停",
        discriminator="coding:ep1", stage="coding", stalled_minutes=9,
        reason="无有效进展", question_text="选哪个？", retry_url="https://x/e/2")
    assert out["issue_owner"] and out["repo_group"]
    owner = captured["owner"]
    assert owner["event_key"] == "coding:ep1"
    assert owner["stage"] == "coding"
    assert owner["stalled_minutes"] == 9
    assert owner["reason"] == "无有效进展"
    assert owner["question_text"] == "选哪个？"
    assert owner["retry_url"] == "https://x/e/2"
    assert captured["group"]["discriminator"] == "coding:ep1"


def test_build_retry_url_empty_without_public_base(monkeypatch):
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "_public_base", lambda: "")
    task = {"repo_key": "gitcode:o/r", "event_seq": 12,
            "server_url": "http://127.0.0.1:8000"}
    assert so.build_retry_url(task) == ""

def test_notify_issue_event_accepts_issue_title_contract(monkeypatch):
    """真实契约：dispatch 传 issue_title 时 notify_issue_event 必须接收（不再 TypeError）。"""
    from src.domains.runtime.im import notify as _notify
    captured = {}

    monkeypatch.setattr(_notify, "_issue_owner",
                        lambda repo_key, issue_number: (123, "", "库里的标题"))
    monkeypatch.setattr(
        _notify, "schedule_notify",
        lambda uid, kind, text, **kw: captured.update(
            uid=uid, kind=kind, text=text, **kw) or True)

    _notify.notify_issue_event(
        "gitcode:o/r", "5453", "stalled", "停摆", issue_title="调用方标题",
        event_key="coding:ep1", stage="coding", stalled_minutes=9,
        reason="未交接", question_text="选哪个？", retry_url="https://x/e/2",
        event_url="https://x/e/2")

    assert captured["uid"] == 123
    assert captured["issue_title"] == "调用方标题"
    assert captured["event_key"] == "coding:ep1"
    assert captured["stage"] == "coding"
    assert captured["question_text"] == "选哪个？"


def test_sweep_long_running_tier_keeps_sre_window(monkeypatch):
    """Issue #6792：无显式观测配置时 sre/iac 观测基值取分档 2400s，900s 静默不报停摆。"""
    snapshot = {
        "status": "running",
        "effective_silent_sec": 900,
        "effective_progress": {"last_at": "2026-01-01T00:00:00", "long_running_hint": True},
        "device_health": {"healthy": True, "status": "online"},
        "log_connected": True,
        "heartbeat_at": "2026-01-01T00:14:00",
    }
    task = {"id": "t_sre_tier", "repo_key": "gitcode:o/r", "issue_id": "#6792",
            "agent_type": "sre", "skill": "sre", "status": "running"}
    monkeypatch.setattr(so, "stall_observe_enabled", lambda cfg=None: True)
    monkeypatch.setattr(so, "_load_running_tasks", lambda limit=200: [task])
    monkeypatch.setattr(so, "stall_threshold_sec", lambda t, cfg=None: (600.0, "default"))
    monkeypatch.setattr(so, "_load_task_messages", lambda tid, limit=200: [])
    monkeypatch.setattr(so, "compute_progress_snapshot", lambda *a, **kw: snapshot)
    monkeypatch.setattr(so, "_observe_blocked_error_stream", lambda *a, **kw: None)
    calls = []
    monkeypatch.setattr(so, "dispatch_observability_notification",
                        lambda **kw: calls.append(kw) or {})
    assert so.sweep_stall_observability(now_epoch=time.time()) == 0
    assert not calls, "sre 900s 静默低于 2400s 分档阈值，不得误报停摆"
