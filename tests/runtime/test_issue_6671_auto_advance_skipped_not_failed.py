# -*- coding: utf-8 -*-
"""Issue #6671：自动推进派发被去重跳过后不得再记 failed。

覆盖验收：
- dispatch 返回 ``skipped``（duplicate_same_source）→ 不写 failed 事件、不推进 stage；
- 真实派发异常（status 非 ok / 抛异常）→ 仍走 ``_fail_event``，失败留痕不丢；
- 同源重复派发两次 → 只落一条 skipped 事件，且保留 event_skipped 去重痕迹。
"""
from __future__ import annotations

import uuid

from src.kernel.session_manager import db, db_lock

SCENE_ID = "custom-issue6671"


def _repo(tag="6671"):
    return f"gitcode:issue6671/{tag}-{uuid.uuid4().hex[:8]}"


def _task(repo, agent_type="coding", event_seq=9001):
    return {
        "id": f"t_{uuid.uuid4().hex[:8]}",
        "repo_key": repo,
        "issue_id": "#6671",
        "agent_type": agent_type,
        "event_seq": event_seq,
        "pr_number": "",
    }


def _transition(next_role="qa"):
    return {
        "node": {"id": "coding", "skill": "coding-cli", "auto_advance": True},
        "next_node": {"id": next_role, "skill": f"{next_role}-cli"},
        "next_id": next_role,
        "next_role": next_role,
        "terminal": False,
        "handoff": "a2a",
    }


def _patch_advance(monkeypatch, *, dispatch_result):
    """把场景解析/事件落库/派发外呼替换为可控假实现，只留记账分支待验证。"""
    import src.api.a2a_dispatch as ad
    import src.api.event_store as es
    import src.api.issues_center as ic
    import src.api.session_store as session_store
    import src.domains.mgmt.pipeline_config as pipeline_config
    import src.domains.runtime.engine.qa_dispatch_recovery as qa_recovery

    events, stage_sets, fails, recoveries = [], [], [], []

    monkeypatch.setattr(
        session_store, "get_issue_stage",
        lambda repo_key, issue_id: {"stage": "coding", "owner_agent": "coding"})
    monkeypatch.setattr(
        session_store, "get_issue_scene",
        lambda repo_key, issue_id: (SCENE_ID, 0))
    monkeypatch.setattr(
        session_store, "set_issue_stage",
        lambda repo_key, issue_id, st, owner, **kw: stage_sets.append((st, owner)))
    monkeypatch.setattr(
        pipeline_config, "get_pipeline_transition", lambda *a, **kw: _transition())
    monkeypatch.setattr(es, "append_event", lambda **kw: events.append(kw) or 777)
    monkeypatch.setattr(ad, "run_a2a_dispatch", lambda *a, **kw: dispatch_result)
    monkeypatch.setattr(ic, "_get_issue_title", lambda *a, **kw: "Issue #6671 标题")
    monkeypatch.setattr(
        qa_recovery, "handle_qa_dispatch_failure",
        lambda task, reason, **kw: recoveries.append(reason))
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._fail_event",
        lambda seq, msg, **kw: fails.append((seq, msg)))
    return events, stage_sets, fails, recoveries


def test_skipped_dispatch_is_not_recorded_as_failed(monkeypatch):
    from src.domains.runtime.engine.service import _auto_advance_after_complete

    events, stage_sets, fails, recoveries = _patch_advance(
        monkeypatch,
        dispatch_result={"status": "skipped", "seq": 777,
                         "skipped": "duplicate_same_source",
                         "reason": "duplicate_same_source:9001"})

    out = _auto_advance_after_complete(_task(_repo("skip")))

    assert out["action"] == "a2a" and out["seq"] == 777, out
    assert events, "事件已创建，需保留 skipped 记账"
    assert fails == [], "去重跳过不得写 failed 事件"
    assert stage_sets == [], "未真实派发不得推进 stage"
    assert recoveries == [], "去重跳过不得触发 qa 派发失败恢复"


def test_real_dispatch_failure_still_records_failed(monkeypatch):
    from src.domains.runtime.engine.service import _auto_advance_after_complete

    events, stage_sets, fails, recoveries = _patch_advance(
        monkeypatch,
        dispatch_result={"status": "failed", "seq": 0, "error": "no available engine"})

    out = _auto_advance_after_complete(_task(_repo("fail")))

    assert out["action"] == "none" and out["reason"] == "dispatch_failed", out
    assert events, "事件已创建，失败需留痕"
    assert fails and fails[0][0] == 777 and "no available engine" in fails[0][1], fails
    assert stage_sets == [], "派发失败不得推进 stage"
    assert recoveries == ["dispatch_failed"], recoveries


def test_same_source_dispatched_twice_leaves_single_skipped(monkeypatch):
    """同源派发两次：首条获派发权，第二条 skipped，全程零 failed 事件。"""
    _patch_dispatch(monkeypatch)
    import src.api.session_store as session_store
    import src.api.issues_center as ic
    from src.domains.runtime.engine.service import _create_auto_advance_a2a

    repo = _repo("dup")
    stage_sets = []
    monkeypatch.setattr(
        session_store, "set_issue_stage",
        lambda repo_key, issue_id, st, owner, **kw: stage_sets.append((st, owner)))
    monkeypatch.setattr(ic, "_get_issue_title", lambda *a, **kw: "Issue #6671 标题")
    fails = []
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._fail_event",
        lambda seq, msg, **kw: fails.append((seq, msg)))

    task = _task(repo)
    transition = _transition()
    first = _create_auto_advance_a2a(task, "qa", SCENE_ID, transition, idem_suffix="a")
    second = _create_auto_advance_a2a(task, "qa", SCENE_ID, transition, idem_suffix="b")

    assert first > 0 and second > 0 and first != second, (first, second)
    statuses = _event_statuses(repo, first, second)
    assert statuses[first] == "running", statuses
    assert statuses[second] == "skipped", statuses
    assert "failed" not in statuses.values(), statuses
    assert not fails, fails
    assert _count_events(repo, "skipped") == 1, "同源重复两次只落一条 skipped"
    assert len(stage_sets) == 1, "仅真实派发成功推进一次 stage"

    skips = _skipped_rows(repo)
    assert len(skips) == 1, skips
    assert "target=qa" in skips[0] and "dedup_reason=" in skips[0], skips


def _patch_dispatch(monkeypatch):
    """替换 run_a2a_dispatch 的引擎/入队重活，保留同源去重与事件记账真实路径。"""
    import src.api.a2a_dispatch as ad
    monkeypatch.setattr(ad, "apply_a2a_sha_authority", lambda *a, **k: None)
    monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
    monkeypatch.setattr("src.api.event_store.find_terminal_event_replay",
                        lambda *a, **k: {})
    monkeypatch.setattr("src.api.event_store.is_event_reissue", lambda *a, **k: False)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.resolve_directive_engine",
        lambda *a, **k: {"hit": False})
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "",
                                  "pool_explicit": 0}, None))
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine", lambda *a, **k: 1)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.engine_name", lambda *a, **k: "opencode")
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.runtime_execution_kind",
        lambda *a, **k: "queue_remote")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
        lambda *a, **k: "t_fake_6671")


def _event_statuses(repo, *seqs):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT seq, status FROM events WHERE repo_key=? AND seq IN (?,?)",
            (repo, seqs[0], seqs[1])).fetchall()
    return {int(row[0]): str(row[1]) for row in rows}


def _count_events(repo, status):
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=? AND status=?",
            (repo, status)).fetchone()
    return int(row[0] or 0) if row else 0


def _skipped_rows(repo):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=? "
            "AND reason='duplicate_same_source' ORDER BY id", (repo,)).fetchall()
    return [f"{row[0]}|{row[1]}" for row in rows]