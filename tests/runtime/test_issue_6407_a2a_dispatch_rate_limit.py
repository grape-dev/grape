# -*- coding: utf-8 -*-
"""Issue #6407：A2A 出站派发批量准入限流 + 取消回滚/可重试语义。

覆盖验收：
1. 同一 (repo, issue, agent) 窗口内超过上限 → 事件原地转持久 queued，不落 failed；
2. queued 行带批间隔 _not_before，未到期不补派、到期由巡检续投；
3. 下游返回 task_cancelled / dispatch is cancelled → 事件收敛 cancelled + retryable
   并可定位 seq 与建议重派命令（无半创建任务）；
4. 准入决策返回窗口/上限/剩余与延后建议。
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/repo6407"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "agent_tasks", "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _append_event(status="running", agent="qa", issue_id="#9", payload=None):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: rate limit",
        issue_id=issue_id, source="a2a", agent_type=agent, actor="owner/repo6407",
        summary="A2A: → qa", payload=payload or {
            "repository": "owner/repo6407", "issue_number": "9",
            "context": "Issue #6407 rate limit test"}, status=status)


def _row(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, result, failure_info, payload FROM events WHERE seq=?",
            (seq,)).fetchone()
    payload = {}
    if row:
        try:
            payload = json.loads(row[3] or "{}")
        except Exception:
            payload = {}
    return {"status": row[0] if row else "", "result": row[1] if row else "",
            "failure_info": row[2] if row else "", "payload": payload}


def _iso(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _rate_queued_payload(**qextra):
    q = {
        "queue_kind": "rate_limited",
        "state": "queued",
        "reason": "rate_limited: limit=1/60s",
        "dedup_key": "dedup-6407",
        "ttl_seconds": 3600,
        "expires_at": _iso(3600),
        "enqueued_at": _iso(-10),
        "next_attempt_at": _iso(-1),
        "attempts": 0,
        "dispatch": {"evt": {}, "runtime_id": 0, "backend": "opencode",
                     "skill_name": "qa", "skill_id": 0, "skill_path": ""},
    }
    q.update(qextra)
    return {"repository": "owner/repo6407", "issue_number": "9",
            "context": "Issue #6407 rate limit test", "_a2a_queue": q,
            "_not_before": q["next_attempt_at"]}


def _handoff_event(seq):
    from src.api.event_bus import GrapeEvent, EventDomain
    return GrapeEvent(
        domain=EventDomain.AGENT, type="agent/handoff",
        repo_key=REPO_KEY, issue_id="#9", agent_type="qa", seq=seq,
        payload={
            "target_agent": "qa", "node_id": "qa", "scene_id": "default",
            "evt": {"type": "a2a_event", "ref_seq": 0,
                    "payload": {"idempotency_key": "issue6407-idem",
                                "context": "c"}},
        },
    )


def test_admission_boundary_and_defer(monkeypatch):
    import src.api.a2a_dispatch_rate_limit as rl
    monkeypatch.setenv("A2A_DISPATCH_MAX_PER_WINDOW", "2")
    monkeypatch.setenv("A2A_DISPATCH_WINDOW_SEC", "60")
    monkeypatch.setenv("A2A_DISPATCH_BATCH_INTERVAL_MS", "500")
    rl.reset()

    first = rl.admit(REPO_KEY, "#9", "qa", now=1000.0)
    second = rl.admit(REPO_KEY, "#9", "qa", now=1000.1)
    third = rl.admit(REPO_KEY, "#9", "qa", now=1000.2)
    assert first["allowed"] and second["allowed"], (first, second)
    assert not third["allowed"], third
    assert third["retry_after_ms"] >= 500, third
    assert third["limit"] == 2 and third["window_sec"] == 60

    # 窗口滑过后重新放开（不依赖批间隔本身）。
    later = rl.admit(REPO_KEY, "#9", "qa", now=1061.0)
    assert later["allowed"], later
    rl.reset()


def test_run_dispatch_over_limit_requeues_in_place(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.api.a2a_dispatch_rate_limit as rl
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setenv("A2A_DISPATCH_MAX_PER_WINDOW", "1")
    monkeypatch.setenv("A2A_DISPATCH_WINDOW_SEC", "60")
    monkeypatch.setenv("A2A_DISPATCH_BATCH_INTERVAL_MS", "500")
    rl.reset()

    seq = _append_event()
    # 先占满窗口，令本次派发超限。
    assert rl.admit(REPO_KEY, "#9", "qa")["allowed"]

    result = a2ad.run_a2a_dispatch(
        REPO_KEY, seq, "qa", {"issue_id": "#9", "payload": {"issue_number": "9"}},
        runtime_id=0, issue_number="")

    assert result.get("status") == "queued", result
    assert result.get("queued") is True
    assert result.get("queue_seq") == seq
    assert result.get("retryable") is True
    assert result.get("summary", {}).get("queued") == 1, result
    assert result.get("items", [{}])[0].get("seq") == seq, result

    row = _row(seq)
    assert row["status"] == "queued", row
    qinfo = row["payload"]["_a2a_queue"]
    assert qinfo["queue_kind"] == "rate_limited", qinfo
    assert qinfo["state"] == "queued"
    assert qinfo["next_attempt_at"], qinfo
    assert row["payload"].get("_not_before"), row["payload"]
    rl.reset()


def test_reconcile_redelivers_rate_limited_when_due(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    seq = _append_event(status="queued", payload=_rate_queued_payload())
    calls = []

    def _fake_dispatch(*args, **kwargs):
        calls.append((args, kwargs))
        return {"status": "ok", "seq": args[1] if len(args) > 1 else seq}

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _fake_dispatch)
    drained = ep.reconcile_queued_a2a(REPO_KEY)

    assert seq in drained, drained
    assert len(calls) == 1
    assert calls[0][1].get("admit") is True, calls[0][1]
    row = _row(seq)
    assert row["status"] == "running", row


def test_reconcile_keeps_rate_limited_before_due(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    future = _iso(60)
    seq = _append_event(
        status="queued",
        payload=_rate_queued_payload(next_attempt_at=future, _not_before=future))
    calls = []

    def _fake_dispatch(*args, **kwargs):
        calls.append(args)
        return {"status": "ok", "seq": seq}

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _fake_dispatch)
    drained = ep.reconcile_queued_a2a(REPO_KEY)

    assert seq not in drained, drained
    assert calls == []
    assert _row(seq)["status"] == "queued"


def test_downstream_cancel_converges_to_cancelled_retryable(monkeypatch):
    _clean()
    from unittest.mock import patch
    from src.domains.runtime.a2a_dispatch import _on_handoff_dispatch
    seq = _append_event()

    async def _fake_dispatch(**kwargs):
        return {"status": "failed", "node": "qa",
                "error": "dispatch is cancelled by downstream scheduler"}

    with patch("src.api.pipeline_executor.dispatch_node", side_effect=_fake_dispatch):
        asyncio.run(_on_handoff_dispatch(_handoff_event(seq)))

    row = _row(seq)
    assert row["status"] == "cancelled", row
    marker = row["payload"].get("_a2a_dispatch_cancelled") or {}
    assert marker.get("retryable") is True, marker
    assert marker.get("compensation") == "retryable", marker
    assert marker.get("suggested_command"), marker
    assert f"/api/events/{seq}/redispatch" in (row["result"] or ""), row


def test_cancelled_status_does_not_write_failed(monkeypatch):
    _clean()
    from unittest.mock import patch
    from src.domains.runtime.a2a_dispatch import _on_handoff_dispatch
    seq = _append_event()

    async def _fake_dispatch(**kwargs):
        return {"status": "task_cancelled", "node": "qa", "error": "task_cancelled"}

    with patch("src.api.pipeline_executor.dispatch_node", side_effect=_fake_dispatch):
        asyncio.run(_on_handoff_dispatch(_handoff_event(seq)))

    row = _row(seq)
    assert row["status"] == "cancelled", row
    assert row["status"] != "failed"
    assert (row["payload"].get("_a2a_dispatch_cancelled") or {}).get("retryable") is True

def test_burst_of_318_is_bounded_by_window(monkeypatch):
    """同规模回归：318 次同键突发，窗口内只放行上限，其余全部可续投，取消/失败为 0。"""
    import src.api.a2a_dispatch_rate_limit as rl
    monkeypatch.setenv("A2A_DISPATCH_MAX_PER_WINDOW", "50")
    monkeypatch.setenv("A2A_DISPATCH_WINDOW_SEC", "60")
    monkeypatch.setenv("A2A_DISPATCH_BATCH_INTERVAL_MS", "500")
    rl.reset()

    limit = rl.admission_config()["max_per_window"]
    items = []
    admitted = 0
    for i in range(318):
        decision = rl.admit(REPO_KEY, "#9", "qa", now=1000.0 + i * 0.001)
        if decision["allowed"]:
            admitted += 1
            items.append({"seq": i + 1, "status": "dispatched"})
        else:
            # 超限必须带非零延后，事件转 queued（可重试、可定位 seq）。
            assert decision["retry_after_ms"] > 0, decision
            items.append({"seq": i + 1, "status": "queued",
                          "reason": "rate_limited"})

    assert admitted == limit, admitted
    summary = rl.build_summary(items)
    assert summary["dispatched"] == limit, summary
    assert summary["queued"] == 318 - limit, summary
    assert summary["cancelled"] == 0 and summary["failed"] == 0, summary

    # 窗口滑过一个 window_sec 后重新放行一批，突发被逐窗约束而非集中放行。
    next_admit = rl.admit(REPO_KEY, "#9", "qa", now=1000.0 + 60.0 + 318 * 0.001)
    assert next_admit["allowed"], next_admit
    rl.reset()


def test_burst_of_318_events_end_to_end(monkeypatch):
    """端到端回归：318 条真实排队事件经 reconcile → run_a2a_dispatch 准入续投。

    覆盖 admit()/build_summary() 之外的 claim → 准入 → 原地回 queued 路径：窗口内只
    放行上限，其余保持 rate_limited queued 可重试可定位，取消/失败为 0。
    """
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.api.a2a_dispatch_rate_limit as rl
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setenv("A2A_DISPATCH_MAX_PER_WINDOW", "50")
    monkeypatch.setenv("A2A_DISPATCH_WINDOW_SEC", "60")
    monkeypatch.setenv("A2A_DISPATCH_BATCH_INTERVAL_MS", "500")
    rl.reset()
    limit = rl.admission_config()["max_per_window"]

    due = _iso(-1)
    seqs = [_append_event(status="queued", payload=_rate_queued_payload(
        next_attempt_at=due, _not_before=due)) for _ in range(318)]

    # 同键突发会先被阶段守卫串行化；本用例隔离守卫，验证准入窗口对突发的约束。
    monkeypatch.setattr(ep, "_rt_claim_stage_guard", lambda *a, **k: (True, 0))

    def _dispatch(repo_key, qseq, agent, evt, **kwargs):
        decision = rl.admit(repo_key, "#9", agent or "qa")
        if decision["allowed"]:
            return {"status": "ok", "seq": qseq}
        return a2ad.requeue_a2a_on_rate_limited(
            repo_key, qseq, agent, evt, decision)

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _dispatch)
    drained = ep.reconcile_queued_a2a(REPO_KEY)

    statuses = [_row(s)["status"] for s in seqs]
    assert statuses.count("failed") == 0, statuses
    assert statuses.count("cancelled") == 0, statuses
    assert statuses.count("running") == limit, statuses
    assert statuses.count("queued") == 318 - limit, statuses
    assert len(drained) == limit, (len(drained), limit)
    for s in seqs:
        if _row(s)["status"] == "queued":
            qinfo = _row(s)["payload"]["_a2a_queue"]
            assert qinfo["queue_kind"] == "rate_limited", qinfo
            assert qinfo["state"] == "queued"
            assert qinfo["next_attempt_at"], qinfo
    rl.reset()


def test_reconcile_drains_multiple_due_rows(monkeypatch):
    """多行 drain：多个不同 (repo,issue,agent) 到期行在同一轮被补派，全部成功、无 failed。"""
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    due = _iso(-1)
    seqs = []
    for i in range(20):
        payload = _rate_queued_payload(next_attempt_at=due, _not_before=due)
        payload["issue_number"] = str(i)
        seqs.append(_append_event(status="queued", agent=f"qa{i}", issue_id=f"#{i}",
                                  payload=payload))

    def _fake_dispatch(repo_key, seq, agent, evt, **kwargs):
        return {"status": "ok", "seq": seq}

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _fake_dispatch)
    drained = ep.reconcile_queued_a2a(REPO_KEY)

    assert set(drained) == set(seqs), (drained, seqs)
    assert all(_row(s)["status"] == "running" for s in seqs)
    assert sum(1 for s in seqs if _row(s)["status"] == "failed") == 0


def test_reconcile_keeps_rejected_rate_limited_queued(monkeypatch):
    """drain 被准入拒绝 → 行回 queued（不落 running/failed），不计入已派发。"""
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.api.a2a_dispatch_rate_limit as rl
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setenv("A2A_DISPATCH_MAX_PER_WINDOW", "1")
    monkeypatch.setenv("A2A_DISPATCH_WINDOW_SEC", "60")
    monkeypatch.setenv("A2A_DISPATCH_BATCH_INTERVAL_MS", "500")
    rl.reset()
    assert rl.admit(REPO_KEY, "#9", "qa")["allowed"]
    seq = _append_event(status="queued", payload=_rate_queued_payload())

    def _fake_dispatch(repo_key, qseq, agent, evt, **kwargs):
        # admit=True 且窗口已满 → 复刻真实契约：原地回 queued。
        if kwargs.get("admit") and not rl.admit(repo_key, "#9", agent)["allowed"]:
            return a2ad.requeue_a2a_on_rate_limited(
                repo_key, qseq, agent, evt, {"retry_after_ms": 500})
        return {"status": "ok", "seq": qseq}

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _fake_dispatch)
    drained = ep.reconcile_queued_a2a(REPO_KEY)

    assert drained == [], drained
    row = _row(seq)
    assert row["status"] == "queued", row
    assert row["payload"]["_a2a_queue"]["queue_kind"] == "rate_limited"
    rl.reset()


def _requeue_dispatch(repo_key, seq, agent, evt, **kwargs):
    import src.domains.runtime.a2a_dispatch as a2ad
    return a2ad.requeue_a2a_on_rate_limited(
        repo_key, seq, agent, evt, {"retry_after_ms": 500})


def test_auto_advance_preserves_queued(monkeypatch):
    """内部自动推进：限流回 queued 不得被覆盖为 failed，事件保留排队。"""
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _requeue_dispatch)
    failed = []
    monkeypatch.setattr(ep, "_fail_event", lambda *a, **k: failed.append(a))

    task = {"repo_key": REPO_KEY, "issue_id": "#9",
            "agent_type": "coding", "event_seq": 0}
    got = svc._create_auto_advance_a2a(
        task, "qa", "default", {"node": {}, "next_node": {}})

    assert got > 0, got
    assert _row(got)["status"] == "queued", _row(got)
    assert failed == [], failed


def test_terminal_replay_preserves_queued(monkeypatch):
    """终态追补：限流回 queued 不得标 failed，源消息保持待补投。"""
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.engine.terminal_replay as tr
    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _requeue_dispatch)
    failed = []
    monkeypatch.setattr(tr, "_mark_event_failed", lambda *a, **k: failed.append(a))

    out = tr._replay_batch(REPO_KEY, "9", "qa", "", [{"seq": 1, "note": "hi"}])

    assert out.get("ok") is False, out
    assert out.get("reason") == "queued", out
    assert int(out.get("replay_seq") or 0) > 0, out
    assert _row(out["replay_seq"])["status"] == "queued"
    assert failed == [], failed


def test_clarify_continuation_preserves_queued(monkeypatch):
    """clarify 续跑：限流回 queued 不得落失败分支。"""
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.api.a2a_dispatch_guard as guard
    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "get_issue_lifecycle_status",
                        lambda *a, **k: "awaiting_input")
    monkeypatch.setattr(ic, "_get_issue_title", lambda *a, **k: "")
    monkeypatch.setattr(a2ad, "_resolve_continuation_target", lambda *a, **k: {
        "agent": "qa", "scene_id": "default", "scene_uid": 0,
        "skill_name": "", "skill_id": 0, "skill_path": ""})
    monkeypatch.setattr(guard, "append_guarded_a2a_event",
                        lambda *a, **k: ("ok", 77))
    monkeypatch.setattr(a2ad, "run_a2a_dispatch",
                        lambda *a, **k: {"status": "queued", "seq": 77})
    failed = []
    monkeypatch.setattr(a2ad, "_fail_continuation_event",
                        lambda *a, **k: failed.append(a))

    out = a2ad.dispatch_issue_continuation(REPO_KEY, "9", context="hi")

    assert out["status"] == "queued", out
    assert out["event_seq"] == 77, out
    assert failed == [], failed
