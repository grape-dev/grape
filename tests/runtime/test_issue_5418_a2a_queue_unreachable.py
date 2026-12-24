"""Issue #5418：queue=true 且目标引擎不可达时事件入持久队列并自动续投。

覆盖验收标准：
- queue=true + 无可用引擎 → 事件原地 status=queued，响应 queued_count>0 / queue_seq；
- 显式 queue=false → 保持即时失败语义（不产生排队行；Issue #6586：未声明 queue 的直投改为排队）；
- 队列行带 TTL / dedup_key / 退避时点，超过 TTL 过期清理并留痕；
- 引擎恢复后 reconcile 自动续投并记录 queued → delivered 状态流转；
- 续投仍不可达时回 queued 并退避，不提前写终态失败。
"""
import json
from datetime import datetime, timedelta, timezone

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/repo5418"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _append_event(status="running", payload=None):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id="#5", source="a2a", agent_type="qa", actor="owner/repo5418",
        summary="A2A: → qa",
        payload=payload or {"repository": "owner/repo5418", "issue_number": "5",
                            "context": "Issue #5418 queue test"},
        status=status)


def _row(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, result, payload FROM events WHERE seq=?", (seq,)).fetchone()
    payload = {}
    if row:
        try:
            payload = json.loads(row[2] or "{}")
        except Exception:
            payload = {}
    return {"status": row[0] if row else "", "result": row[1] if row else "",
            "payload": payload}


def _iso(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _queued_payload(**qextra):
    q = {
        "queue_kind": "engine_unreachable",
        "state": "queued",
        "reason": "engine_unreachable",
        "dedup_key": "dedup-5418",
        "ttl_seconds": 3600,
        "expires_at": _iso(3600),
        "enqueued_at": _iso(-10),
        "next_attempt_at": _iso(-1),
        "attempts": 0,
        "dispatch": {"evt": {}, "runtime_id": 0, "backend": "opencode",
                     "skill_name": "qa", "skill_id": 0, "skill_path": ""},
    }
    q.update(qextra)
    return {"repository": "owner/repo5418", "issue_number": "5",
            "context": "Issue #5418 queue test", "_a2a_queue": q}


def test_queue_true_no_engine_requeues_in_place(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: None)
    seq = _append_event()
    result = a2ad.run_a2a_dispatch(
        REPO_KEY, seq, "qa", {"payload": {"issue_number": "5"}},
        runtime_id=0, issue_number="", queue_requested=True)
    assert result.get("status") == "queued", result
    assert result.get("queued") is True
    assert result.get("queue_seq") == seq
    assert int(result.get("queued_count") or 0) > 0
    row = _row(seq)
    assert row["status"] == "queued", row
    qinfo = row["payload"]["_a2a_queue"]
    assert qinfo["queue_kind"] == "engine_unreachable"
    assert qinfo["state"] == "queued"
    assert qinfo["dedup_key"]
    assert qinfo["expires_at"]
    assert qinfo["ttl_seconds"] >= 60


def test_queue_false_no_engine_still_fails(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: None)
    seq = _append_event()
    result = a2ad.run_a2a_dispatch(
        REPO_KEY, seq, "qa", {"payload": {"issue_number": "5"}},
        runtime_id=0, issue_number="", queue_requested=False,
        # Issue #6586：未声明 queue 的直投与 queue=true 同口径排队，显式 false 才即时失败。
        queue_explicit=True)
    assert result.get("status") == "failed", result
    row = _row(seq)
    assert row["status"] == "failed", row
    assert row["result"], row
    assert "_a2a_queue" not in row["payload"]


def test_reconcile_redelivers_after_engine_recovery(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    seq = _append_event(status="queued", payload=_queued_payload())
    calls = []

    def _fake_dispatch(*args, **kwargs):
        calls.append(args)
        return {"status": "ok", "seq": args[1] if len(args) > 1 else seq}

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _fake_dispatch)
    drained = ep.reconcile_queued_a2a(REPO_KEY)
    assert seq in drained, drained
    row = _row(seq)
    assert row["status"] == "running", row
    qinfo = row["payload"]["_a2a_queue"]
    assert qinfo["state"] == "delivered", qinfo
    assert qinfo["delivered_at"], qinfo
    assert any(h.get("state") == "delivered" for h in qinfo.get("history") or [])


def test_reconcile_retries_when_still_unreachable(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    seq = _append_event(status="queued", payload=_queued_payload())
    calls = []

    def _fake_dispatch(*args, **kwargs):
        calls.append(args)
        return {"status": "failed", "seq": 0, "error": "no engine available"}

    monkeypatch.setattr(a2ad, "run_a2a_dispatch", _fake_dispatch)
    ep.reconcile_queued_a2a(REPO_KEY)
    row = _row(seq)
    assert row["status"] == "queued", row
    qinfo = row["payload"]["_a2a_queue"]
    assert qinfo["attempts"] == 1, qinfo
    assert qinfo["state"] == "queued"
    assert qinfo["next_attempt_at"], qinfo
    assert len(calls) == 1


def test_reconcile_expires_over_ttl(monkeypatch):
    _clean()
    import src.domains.runtime.pipeline.event_pipeline as ep
    seq = _append_event(
        status="queued",
        payload=_queued_payload(expires_at=_iso(-1), next_attempt_at=_iso(-2)))
    ep.reconcile_queued_a2a(REPO_KEY)
    row = _row(seq)
    assert row["status"] == "failed", row
    qinfo = row["payload"]["_a2a_queue"]
    assert qinfo["state"] == "expired", qinfo
    assert qinfo["expired_at"], qinfo
    assert "a2a_queue_ttl_expired" in (row["result"] or "")


def test_queue_dedup_key_is_context_based(monkeypatch):
    _clean()
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: None)
    seq = _append_event(payload={"repository": "owner/repo5418",
                                 "issue_number": "5",
                                 "idempotency_key": "task-5418:qa",
                                 "context": "same context"})
    a2ad.run_a2a_dispatch(
        REPO_KEY, seq, "qa",
        {"payload": {"issue_number": "5", "idempotency_key": "task-5418:qa",
                     "context": "same context"}},
        runtime_id=0, issue_number="", queue_requested=True)
    qinfo = _row(seq)["payload"]["_a2a_queue"]
    assert qinfo["dedup_key"]