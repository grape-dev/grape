"""Issue #5361：Issue 级 stalled/stall_state 终态前置门 + 口径统一回归。

覆盖三类验收：
1. 终态短路：Issue closed（内含 VCS state=closed）时顶层 stalled/stall_state/
   mismatch_reasons 与 observability.stall 均不再报停滞；
2. 运行中真卡死不漏报：非终态 + 末段 completed 超阈值仍 stalled=True；
3. 读侧字段契约：stall_state/stalled_minutes/mismatch/mismatch_reasons 结构与
   类型不变（stalled_minutes 保留原算值）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime import pipeline_status as ps


def _old(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _seg(seq=1, status="completed", minutes=30, agent="coding",
         event_type="a2a_event"):
    return {
        "seq": seq, "status": status, "agent_type": agent,
        "event_type": event_type,
        "created_at": _old(minutes), "completed_at": _old(minutes),
        "output": {"conclusion": "done", "artifacts": ["PR #1"]},
    }


# ---------- 1. 终态短路 ----------

def test_closed_issue_top_level_stall_short_circuited():
    out = ps.compute_stall_state(
        [_seg(minutes=30)], "coding", "processing",
        confirm_minutes=10, issue_state="closed")
    assert out["stalled"] is False
    assert out["stall_state"] != ps.STALL_STATE_STALLED
    # stalled_minutes 保留原算值（读侧契约不变，不归零要求）
    assert out["stalled_minutes"] >= 29


def test_closed_issue_mismatch_reasons_without_stage_not_advanced():
    pipeline = {"status": "completed", "segments": [_seg(minutes=30)]}
    ps.enrich_pipeline_business_status(
        pipeline, "coding", "processing", issue_state="closed")
    assert pipeline["stalled"] is False
    assert pipeline["stall_state"] != ps.STALL_STATE_STALLED
    assert "stage_not_advanced" not in pipeline["mismatch_reasons"]


def test_stage_not_advanced_is_diagnostic_not_stalled_semantics():
    """Issue #5361：stage_not_advanced 不得再借 stalled 语义置位 stalled。"""
    pipeline = {"status": "completed", "segments": [_seg(minutes=0)]}
    # 末段 completed_at 为空 → compute_stall_state 不判停滞（unknown）
    pipeline["segments"][0]["completed_at"] = ""
    ps.enrich_pipeline_business_status(
        pipeline, "coding", "processing", issue_state="")
    assert "stage_not_advanced" in pipeline["mismatch_reasons"]
    assert pipeline["mismatch"] is True
    assert pipeline["stalled"] is False
    assert pipeline["stall_state"] != ps.STALL_STATE_STALLED


def test_observability_stall_short_circuited_for_closed_issue(monkeypatch):
    import src.domains.runtime.public as pub

    monkeypatch.setattr(pub, "latest_task_progress_rows_any",
                        lambda repo_keys, seqs=None: [
                            ("t1", 1, "running", None, _old(1), None, "rt1")])
    monkeypatch.setattr(pub, "latest_task_messages", lambda task_id, limit=200: [])
    monkeypatch.setattr(pub, "runtime_snapshot", lambda runtime_id: {})
    monkeypatch.setattr(pub, "stall_observe_enabled", lambda: True)
    monkeypatch.setattr(pub, "stall_compute_progress_snapshot",
                        lambda task, messages, snapshot: {"status": "running"})
    monkeypatch.setattr(pub, "stall_threshold_sec", lambda task: (600, "default"))
    monkeypatch.setattr(pub, "stall_effective_threshold", lambda snap, t: t)
    monkeypatch.setattr(pub, "stall_evaluate",
                        lambda snap, threshold_sec: {
                            "stalled": True, "reason": "heartbeat",
                            "effective_silent_sec": 9999,
                            "threshold_sec": threshold_sec, "signal": ""})

    closed = {}
    ps.attach_observability(closed, ["r"], [{"seq": 1}],
                           issue_state="closed", stage="coding",
                           task_status="processing")
    assert closed["observability"]["stalled"] is False
    assert closed["observability"]["stall"]["stalled"] is False

    open_ = {}
    ps.attach_observability(open_, ["r"], [{"seq": 1}],
                           issue_state="open", stage="coding",
                           task_status="processing")
    assert open_["observability"]["stalled"] is True
    assert open_["observability"]["stall"]["stalled"] is True


# ---------- 2. 运行中真卡死不漏报 ----------

def test_running_stall_not_missed_when_not_terminal():
    out = ps.compute_stall_state(
        [_seg(minutes=30)], "coding", "processing",
        confirm_minutes=10, issue_state="open")
    assert out["stalled"] is True
    assert out["stall_state"] == ps.STALL_STATE_STALLED

    pipeline = {"status": "completed", "segments": [_seg(minutes=30)]}
    ps.enrich_pipeline_business_status(
        pipeline, "coding", "processing", issue_state="open")
    assert pipeline["stalled"] is True
    assert "stage_not_advanced" in pipeline["mismatch_reasons"]


def test_running_segment_still_not_stalled():
    events = [_seg(seq=1, minutes=30), _seg(seq=2, status="running", minutes=1)]
    out = ps.compute_stall_state(events, "coding", "processing", confirm_minutes=10)
    assert out["stalled"] is False
    assert out["stall_state"] == ps.STALL_STATE_RUNNING


# ---------- 3. 读侧字段契约 ----------

def test_stall_field_contract_types_unchanged():
    pipeline = {"status": "completed", "segments": [_seg(minutes=30)]}
    ps.enrich_pipeline_business_status(
        pipeline, "coding", "processing", issue_state="closed")
    assert isinstance(pipeline["stalled"], bool)
    assert isinstance(pipeline["stall_state"], str)
    assert isinstance(pipeline["stalled_minutes"], int)
    assert isinstance(pipeline["mismatch"], bool)
    assert isinstance(pipeline["mismatch_reasons"], list)
    assert all(isinstance(r, str) for r in pipeline["mismatch_reasons"])


def test_terminal_gate_helper_matches_stage_and_state():
    assert ps.is_issue_terminal(issue_state="closed") is True
    assert ps.is_issue_terminal(issue_state="cancelled") is True
    assert ps.is_issue_terminal(stage="done") is True
    assert ps.is_issue_terminal(task_status="completed") is True
    assert ps.is_issue_terminal(stage="coding", task_status="processing",
                                issue_state="open") is False


# ---------- 4. 同一响应内顶层停滞与 observability 同口径（QA P2 回归） ----------

def _patch_dashboard_observability(monkeypatch):
    import src.domains.runtime.public as pub

    monkeypatch.setattr(pub, "latest_task_progress_rows_any",
                        lambda repo_keys, seqs=None: [
                            ("t1", 1, "running", None, _old(1), None, "rt1")])
    monkeypatch.setattr(pub, "latest_task_messages", lambda task_id, limit=200: [])
    monkeypatch.setattr(pub, "runtime_snapshot", lambda runtime_id: {})
    monkeypatch.setattr(pub, "stall_observe_enabled", lambda: True)
    monkeypatch.setattr(pub, "stall_compute_progress_snapshot",
                        lambda task, messages, snapshot: {"status": "running"})
    monkeypatch.setattr(pub, "stall_threshold_sec", lambda task: (600, "default"))
    monkeypatch.setattr(pub, "stall_effective_threshold", lambda snap, t: t)
    monkeypatch.setattr(pub, "stall_evaluate",
                        lambda snap, threshold_sec: {
                            "stalled": True, "reason": "heartbeat",
                            "effective_silent_sec": 9999,
                            "threshold_sec": threshold_sec, "signal": ""})


@pytest.mark.parametrize("issue_status", ["closed", "completed"])
def test_dashboard_top_level_and_observability_not_stalled_for_terminal(
        monkeypatch, issue_status):
    """终态 Issue（stage 非终态）下，同一 pipeline 响应两处均不得报 stalled。"""
    from src.domains.runtime.routes.pipeline import _get_issue_pipeline

    _patch_dashboard_observability(monkeypatch)
    seg = _seg(minutes=30)
    seg.update({"issue_id": "#1", "title": "done", "repo_key": "owner/repo"})
    pipeline = _get_issue_pipeline(
        "owner/repo", "#1", [seg],
        title_map={"#1": "done"},
        stage_map={"#1": {"stage": "coding", "status": issue_status}},
        bot_usernames=set(), feishu_name_cache={}, confirm_minutes=10)

    assert pipeline["stalled"] is False
    assert pipeline["stall_state"] != ps.STALL_STATE_STALLED
    assert pipeline["observability"]["stalled"] is False
    assert pipeline["observability"]["stall"]["stalled"] is False
