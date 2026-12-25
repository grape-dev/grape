"""Issue #6924：容量排队态口径（queue_reason / STALL 豁免 / 容量一致性）。

覆盖 Spec 验收中可由服务端判定的三项：
- 因 no_more_resource 排队/退避的任务在事件结果上携带 `queue_reason=no_more_resource`；
- 等容量的 running 任务不再被判 STALL_DETECTED（退避占位有效期豁免，过期照常暴露）；
- provider 声明 max_sandboxes 尚有余量却仍 no_more_resource → 记录容量不一致审计。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import sandbox_setup_retry as ssr

TID = "t_6924_capacity"
REPO = "gitcode:grape-dev/grape"


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()


def _seed_task(status="running", errors=None, event_seq=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at, "
            "created_at) "
            "VALUES (?,?,0,?, 'qa', 'a2a_event', ?, 'x', '', '{}', '{}', '#6924', 0, "
            "1, 1, 'partial', ?, ?, NULL, '2020-01-01T00:00:00+00:00', "
            "'2020-01-01T00:00:00+00:00')",
            (TID, "sess-6924", REPO, status, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()


def _read_errors():
    with db_lock:
        row = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    if row and row[0]:
        try:
            return json.loads(row[0])
        except Exception:
            return []
    return []


# ── capacity_wait_reason ─────────────────────────────────────

_HOUR = 3600


def _pending_entry(reason="no_more_resource", minutes=5, pending=True):
    from datetime import datetime, timedelta, timezone
    until = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
    return {"error_code": ssr.STATS_CODE, "reason": reason, "provider": "88-sandbox",
            "retryable": True, "failed_count": 1, "retry_count": 1, "exhausted_count": 0,
            "retry_pending": pending, "retry_pending_until": until}


def test_capacity_wait_reason_pending_retry():
    assert ssr.capacity_wait_reason({"errors": [_pending_entry()]}) == "no_more_resource"


def test_capacity_wait_reason_expired_placeholder_not_exempt():
    entry = _pending_entry(minutes=-5)
    assert ssr.capacity_wait_reason({"errors": [entry]}) == ""


def test_capacity_wait_reason_queue_state():
    entry = {"error_code": ssr.QUEUE_STATE_CODE, "reason": "sandbox_capacity_queue",
             "throttle_streak": 2}
    assert ssr.capacity_wait_reason({"errors": [entry]}) == "sandbox_capacity_queue"


def test_capacity_wait_reason_none():
    assert ssr.capacity_wait_reason({"errors": []}) == ""
    assert ssr.capacity_wait_reason({}) == ""


# ── 事件结果携带 queue_reason ─────────────────────────────────

def test_requeue_for_retry_event_carries_queue_reason():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "a2a_event", title="issue6924")
    _seed_task(event_seq=seq)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    ssr._requeue_for_retry(TID, ssr.REASON_NO_MORE_RESOURCE, 1)
    with db_lock:
        ev = db.cursor().execute(
            "SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()
    assert ev and ev[0] == "pending"
    assert "queue_reason=no_more_resource" in (ev[1] or "")


# ── 容量一致性审计 ───────────────────────────────────────────

def test_note_capacity_inconsistency_when_declared_exceeds_real():
    _seed_task()
    hit = ssr.note_capacity_inconsistency(
        TID, provider="88-sandbox", active=0, max_sandboxes=1,
        error="CubeMaster 130597 no more resource")
    assert hit is True
    entry = next(e for e in _read_errors()
                 if isinstance(e, dict) and e.get("error_code") == ssr.INCONSISTENT_CODE)
    assert entry["active_count"] == 0 and entry["max_sandboxes"] == 1
    assert entry["inconsistent_count"] == 1


def test_note_capacity_inconsistency_skips_when_full():
    _seed_task()
    assert ssr.note_capacity_inconsistency(
        TID, provider="88-sandbox", active=1, max_sandboxes=1) is False
    assert not any(isinstance(e, dict) and e.get("error_code") == ssr.INCONSISTENT_CODE
                   for e in _read_errors())


def test_alerts_capacity_inconsistent_aggregates():
    from datetime import datetime, timezone

    from src.domains.runtime import public as rt_public
    cutoff = "2020-01-01T00:00:00+00:00"
    _seed_task(errors=[{
        "error_code": ssr.INCONSISTENT_CODE, "provider": "88-sandbox",
        "inconsistent_count": 3,
        "last_seen_at": datetime.now(timezone.utc).isoformat(),
    }])
    rows = rt_public.alerts_sandbox_capacity_inconsistent(cutoff)
    assert (REPO, "88-sandbox", 3) in rows


# ── STALL 豁免 ───────────────────────────────────────────────

def test_stall_sweep_skips_capacity_waiting_task(monkeypatch):
    from src.domains.runtime.engine import stall_observe as so
    task = {"id": TID, "status": "running", "repo_key": REPO, "event_seq": 1,
            "agent_type": "qa", "started_at": "2020-01-01T00:00:00+00:00",
            "errors": [_pending_entry(minutes=30)]}
    monkeypatch.setattr(so, "_load_running_tasks", lambda limit=200: [task])
    monkeypatch.setattr(so, "_load_task_messages", lambda tid, limit=200: [])
    monkeypatch.setattr(so, "_runtime_for", lambda rid: {})
    monkeypatch.setattr(so, "stall_observe_enabled", lambda *a, **k: True)
    appended = []
    monkeypatch.setattr(so, "_append_stall_diagnostic",
                        lambda *a, **k: appended.append(a) or True)
    found = so.sweep_stall_observability()
    assert found == 0
    assert appended == []