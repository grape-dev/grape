import threading

import pytest

from src.domains.runtime.engine import service as svc
from src.kernel.session_manager import db, db_lock

_REPO = "claimconc/repo"
_RUNTIME = 1
_SEQ_BASE = 950000


def _reset_tasks():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE runtime_id=?", (_RUNTIME,))
        db.commit()


@pytest.fixture(autouse=True)
def _isolate_tasks():
    _reset_tasks()
    yield
    _reset_tasks()


def _enqueue(index: int, *, issue_session: str = "", session: str = ""):
    return svc.enqueue_task(
        agent_session_id=session or f"conc-sess-{index}",
        runtime_id=_RUNTIME,
        prompt="p",
        event_seq=_SEQ_BASE + index,
        issue_id=f"#conc-{index}",
        repo_key=_REPO,
        agent_type="coding",
        skill="coding",
        issue_session_id=issue_session or f"conc-issue-{index}",
    )


def test_two_claimers_single_candidate_only_one_wins():
    tid = _enqueue(1)
    barrier = threading.Barrier(2)
    results: list = []

    def _claimer():
        barrier.wait(timeout=5)
        results.append(svc.claim(_RUNTIME))

    threads = [threading.Thread(target=_claimer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    won = [r for r in results if r]
    assert len(won) == 1, f"同一候选只能被一方认领，实际 {results}"
    assert won[0]["id"] == tid


def test_concurrent_siblings_share_one_session_slot():
    a = _enqueue(1, issue_session="shared-issue")
    b = _enqueue(2, issue_session="shared-issue")
    barrier = threading.Barrier(2)
    results: list = []

    def _claimer():
        barrier.wait(timeout=5)
        results.append(svc.claim(_RUNTIME))

    threads = [threading.Thread(target=_claimer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    won = [r for r in results if r]
    assert len(won) == 1, f"同会话串行槽只能放行一个，实际 {results}"
    assert won[0]["id"] in (a, b)


def test_parked_candidate_is_not_claimed():
    cols = {r[1] for r in db.cursor().execute("PRAGMA table_info(agent_tasks)").fetchall()}
    if "queue_parked_until" not in cols:
        pytest.skip("agent_tasks 无 queue_parked_until 列")
    tid = _enqueue(1)
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET queue_parked_until='2999-01-01T00:00:00+00:00' "
            "WHERE id=?", (tid,))
        db.commit()
    assert svc.claim(_RUNTIME) is None
    row = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    assert row[0] == "queued"


def test_bound_claim_fails_closed_without_claiming_other(monkeypatch):
    bound = _enqueue(1)
    other = _enqueue(2)
    seq = db.cursor().execute(
        "SELECT event_seq FROM agent_tasks WHERE id=?", (bound,)).fetchone()[0]
    monkeypatch.setattr(svc, "_disk_guard_blocks", lambda *a, **k: True)
    assert svc.claim(_RUNTIME, expected_task_id=bound, expected_event_seq=seq) is None
    for tid in (bound, other):
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row[0] == "queued", f"{tid} 不得被认领"


def test_lock_in_recheck_blocks_empty_issue_candidate_on_agent_holder(monkeypatch):
    cand = _enqueue(1)
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET issue_session_id='', agent_session_id='shared-agent' "
            "WHERE id=?", (cand,))
        db.commit()
    holder = _enqueue(2, issue_session="holder-issue", session="shared-agent")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET status='running' WHERE id=?", (holder,))
        db.commit()

    monkeypatch.setattr(svc, "_recover_stale_dispatched", lambda: None)
    monkeypatch.setattr(svc, "_claim_runtime_candidates", lambda *a, **k: [cand])
    monkeypatch.setattr(
        svc, "_claim_prepare_candidates",
        lambda *a, **k: ([cand], {}, {"engine_uid": "", "tags": set(), "disk": None,
                                     "active_issue": set(), "active_agent": set()}))

    assert svc.claim(_RUNTIME) is None, "同 agent 会话的候选不得越锁认领"
    row = db.cursor().execute(
        "SELECT status FROM agent_tasks WHERE id=?", (cand,)).fetchone()
    assert row[0] == "queued"
