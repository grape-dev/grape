from datetime import datetime, timedelta, timezone
import contextlib

import pytest

from src.kernel.session_manager import db, db_lock
from src.kernel.task_states import ACTIVE_TASK_STATUSES, SLOT_OCCUPYING_TASK_STATUSES
from src.domains.runtime.engine import waiting_claim as wc
from src.domains.runtime import public as rt_public

REPO = "gitcode:grape-dev/grape"
REPO_ALERT = "gitcode:grape-dev/grape-alert-4471"
SEQ_BASE = 447101


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_4471%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_4471%'")
        c.execute(f"DELETE FROM events WHERE seq BETWEEN {SEQ_BASE} AND {SEQ_BASE + 20}")
        c.execute("DELETE FROM agent_runtimes WHERE id IN (447101, 447102, 447103, "
                  "447201, 447202)")
        c.execute("DELETE FROM runtime_credentials WHERE id IN (447201, 447202)")
        db.commit()


def _mk_task(tid: str, *, status: str = "queued", seconds_ago: float = 1000,
             started_at: str = "", runtime_session_id: str = "",
             issue_session_id: str = "", runtime_id: int = 0,
             event_seq: int = 0, repo_key: str = REPO,
             serial_wait_since: str = "", agent_session_id: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, "
            "event_seq, repo_key, agent_type, pool_tag, pool_agent_type, event_type, "
            "status, prompt, cwd, created_at, started_at, runtime_session_id, "
            "issue_session_id, serial_wait_since, errors) "
            "VALUES (?,?,?,?,?,?,?,?,'a2a_event',?,'x','',?,?,?,?,?,'')",
            (tid, agent_session_id or f"sess-{tid}", runtime_id, event_seq, repo_key,
             "coding", "coding", "coding", status, _iso(seconds_ago),
             started_at or None, runtime_session_id, issue_session_id,
             serial_wait_since or None))
        db.commit()


def _mk_event(seq: int, *, created_seconds_ago: float = 1000, status: str = "running"):
    with db_lock:
        c = db.cursor()
        _created = _iso(created_seconds_ago)
        c.execute(
            "INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, "
            "agent_type, status, created_at, started_at, duration) "
            "VALUES (?,?,?,?,?,?,?,?,NULL)",
            (seq, REPO, "#4471", "a2a_event", "coding", status, _created, _created))
        db.commit()


def _task_row(tid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, errors, completed_at, exit_code FROM agent_tasks "
                  "WHERE id=?", (tid,))
        return c.fetchone()


def _event_row(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, started_at, duration, exit_code FROM events WHERE seq=?",
                  (seq,))
        return c.fetchone()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _sweep(tids, **kw):
    kw.setdefault("min_age_seconds", 120)
    return wc.sweep_waiting_claim_once(task_ids=list(tids), **kw)



def test_sweep_emits_signal_once_and_keeps_task_queued():
    _mk_task("t_4471_a", status="queued", seconds_ago=1000)
    assert _sweep(["t_4471_a"]) == 1
    row = _task_row("t_4471_a")
    assert row[0] == "queued"
    assert wc.SIGNAL_MARKER + "waiting_claim" in (row[1] or "")
    assert "waited_seconds=1000" in row[1]
    assert _sweep(["t_4471_a"]) == 0


def test_sweep_below_threshold_no_signal():
    _mk_task("t_4471_b", status="queued", seconds_ago=500)
    assert _sweep(["t_4471_b"]) == 0
    assert wc.SIGNAL_MARKER not in (_task_row("t_4471_b")[1] or "")


def test_sweep_skips_started_tasks():
    _mk_task("t_4471_c", status="running", seconds_ago=5000, started_at=_iso(4000))
    assert _sweep(["t_4471_c"]) == 0



def test_claimed_without_session_breaches_at_600s():
    _mk_task("t_4471_d", status="dispatched", seconds_ago=700,
             runtime_session_id="", runtime_id=447101)
    assert _sweep(["t_4471_d"]) == 1
    assert (wc.SIGNAL_MARKER + "claimed_no_session") in (_task_row("t_4471_d")[1] or "")


def test_claimed_without_session_under_600s_no_signal():
    _mk_task("t_4471_e", status="dispatched", seconds_ago=500, runtime_session_id="")
    assert _sweep(["t_4471_e"]) == 0



def test_serial_session_holder_is_annotated_not_alerted():
    _mk_task("t_4471_holder", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-4471")
    _mk_task("t_4471_waiter", status="queued", seconds_ago=6000,
             issue_session_id="iss-4471")
    assert _sweep(["t_4471_waiter"]) == 0
    errors = _task_row("t_4471_waiter")[1] or ""
    assert wc.SERIAL_MARKER in errors
    assert wc.SIGNAL_MARKER not in errors


def test_serial_marker_not_rewritten_when_holder_unchanged():
    _mk_task("t_4471_holder", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-4471")
    _mk_task("t_4471_waiter", status="queued", seconds_ago=6000,
             issue_session_id="iss-4471")
    assert _sweep(["t_4471_waiter"], min_age_seconds=0) == 0
    before = _task_row("t_4471_waiter")[1] or ""
    assert wc.SERIAL_MARKER in before
    assert _sweep(["t_4471_waiter"], min_age_seconds=0) == 0
    assert _task_row("t_4471_waiter")[1] == before
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE id='t_4471_holder'")
        db.commit()
    _mk_task("t_4471_holder2", status="running", seconds_ago=3000,
             started_at=_iso(2000), issue_session_id="iss-4471")
    assert _sweep(["t_4471_waiter"], min_age_seconds=0) == 0
    assert _task_row("t_4471_waiter")[1] == before


def test_sweep_scan_respects_limit():
    import os
    old = os.environ.get("WAITING_CLAIM_SWEEP_LIMIT")
    os.environ["WAITING_CLAIM_SWEEP_LIMIT"] = "2"
    try:
        for i in range(4):
            _mk_task(f"t_4471_lim{i}", status="queued", seconds_ago=3600 + i)
        rows = wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120)
        assert rows == 2
        left = [f"t_4471_lim{i}" for i in range(4)
                if wc.SIGNAL_MARKER in (_task_row(f"t_4471_lim{i}")[1] or "")]
        assert len(left) == 2
        os.environ["WAITING_CLAIM_SWEEP_LIMIT"] = "200"
        rows2 = wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120)
        assert rows2 == 2
    finally:
        if old is None:
            os.environ.pop("WAITING_CLAIM_SWEEP_LIMIT", None)
        else:
            os.environ["WAITING_CLAIM_SWEEP_LIMIT"] = old


def test_sweep_scan_excludes_already_marked_rows():
    for i in range(3):
        _mk_task(f"t_4471_old{i}", status="queued", seconds_ago=3600)
    assert wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120) == 3
    assert wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120) == 0
    _mk_task("t_4471_new", status="queued", seconds_ago=3600)
    assert wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120) == 1
    assert wc.SIGNAL_MARKER in (_task_row("t_4471_new")[1] or "")


def test_serial_holder_falls_back_to_agent_session_id():
    _mk_task("t_4471_ag_holder", status="running", seconds_ago=9000,
             started_at=_iso(8000), agent_session_id="sess-shared-4471")
    _mk_task("t_4471_ag_waiter", status="queued", seconds_ago=6000,
             agent_session_id="sess-shared-4471")
    assert _sweep(["t_4471_ag_waiter"]) == 0
    errors = _task_row("t_4471_ag_waiter")[1] or ""
    assert wc.SERIAL_MARKER in errors
    assert wc.SIGNAL_MARKER not in errors


class _BrokenSerialCursor:

    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        if "FROM agent_tasks h" in sql:
            raise RuntimeError("database is locked")
        return self._cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


@contextlib.contextmanager
def _broken_serial_cursor_factory():
    with db_lock:
        yield _BrokenSerialCursor(db.cursor())


class _RaisingCursor:
    """按 SQL 子串选择性抛错的游标包装（模拟某一类语句瞬时失败）。"""

    def __init__(self, cur, needle: str):
        self._cur = cur
        self._needle = needle

    def execute(self, sql, params=()):
        if self._needle in sql:
            raise RuntimeError("database is locked")
        return self._cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


def _raising_cursor_factory(needle: str):
    @contextlib.contextmanager
    def _factory():
        with db_lock:
            yield _RaisingCursor(db.cursor(), needle)
    return _factory


def test_serial_holders_batch_matches_single_probe():
    """R1 批量取占槽兄弟与逐行探测同口径（空集合/单行/跨槽/回退 agent_session_id）。"""
    _mk_task("t_4471_bh", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-b-4471")
    _mk_task("t_4471_bw1", status="queued", seconds_ago=6000,
             issue_session_id="iss-b-4471")
    _mk_task("t_4471_bw2", status="queued", seconds_ago=5000,
             issue_session_id="iss-b-4471")
    _mk_task("t_4471_solo", status="queued", seconds_ago=4000)
    _mk_task("t_4471_agh", status="running", seconds_ago=9000,
             started_at=_iso(8000), agent_session_id="as-b-4471")
    _mk_task("t_4471_agw", status="queued", seconds_ago=6000,
             agent_session_id="as-b-4471")
    ids = ["t_4471_bw1", "t_4471_bw2", "t_4471_solo", "t_4471_agw", "t_missing_4471"]
    with db_lock:
        c = db.cursor()
        batch = wc.serial_holders(c, ids)
        single = {t: wc.serial_holder(c, t) for t in ids}
    assert batch == single
    assert batch["t_4471_bw1"] == "t_4471_bh"
    assert batch["t_4471_bw2"] == "t_4471_bh"
    assert batch["t_4471_solo"] == ""
    assert batch["t_4471_agw"] == "t_4471_agh"
    assert batch["t_missing_4471"] == ""


def test_converge_read_failure_skips_terminal_write():
    """R2 回归②：读失败放弃本轮、不产终态写（不写 event_seq=0 的 failed）。"""
    _mk_event(SEQ_BASE + 5, created_seconds_ago=1000)
    _mk_task("t_4471_rf", status="queued", seconds_ago=1000, event_seq=SEQ_BASE + 5)
    assert wc.sweep_waiting_claim_once(
        task_ids=["t_4471_rf"], fail_enabled_override=True, min_age_seconds=120,
        cursor_factory=_raising_cursor_factory(
            "SELECT errors, event_seq FROM agent_tasks WHERE id=?")) == 0
    row = _task_row("t_4471_rf")
    assert row[0] == "queued"          # 未判死
    assert row[2] is None              # 无 completed_at 终态写
    assert _event_row(SEQ_BASE + 5)[0] == "running"   # 事件未被误收敛


def test_column_probe_failure_does_not_abort_round_writes():
    """R2 回归①：列探测失败被吸收为「缺列」，同轮写照常落库、不被中止。"""
    _mk_task("t_4471_pb", status="queued", seconds_ago=1000)
    assert wc.sweep_waiting_claim_once(
        task_ids=["t_4471_pb"], min_age_seconds=120,
        cursor_factory=_raising_cursor_factory(
            "SELECT * FROM agent_tasks LIMIT 0")) == 1
    assert wc.SIGNAL_MARKER in (_task_row("t_4471_pb")[1] or "")


def test_serial_probe_error_skips_round_instead_of_failing_task():
    _mk_task("t_4471_dbdown", status="queued", seconds_ago=1000)
    assert wc.sweep_waiting_claim_once(
        task_ids=["t_4471_dbdown"], cursor_factory=_broken_serial_cursor_factory,
        fail_enabled_override=True, min_age_seconds=120) == 0
    row = _task_row("t_4471_dbdown")
    assert row[0] == "queued"
    assert wc.SIGNAL_MARKER not in (row[1] or "")



def test_fail_switch_converges_task_and_event():
    _mk_event(SEQ_BASE + 1, created_seconds_ago=1000)
    _mk_task("t_4471_f", status="queued", seconds_ago=1000, event_seq=SEQ_BASE + 1)
    assert _sweep(["t_4471_f"], fail_enabled_override=True) == 1
    row = _task_row("t_4471_f")
    assert row[0] == "failed"
    assert "Issue #4471" in (row[1] or "")
    ev = _event_row(SEQ_BASE + 1)
    assert ev[0] == "failed"
    assert ev[3] == 1


def test_fail_switch_default_off(monkeypatch):
    monkeypatch.delenv("WAITING_CLAIM_FAIL_ENABLED", raising=False)
    assert wc.fail_enabled() is False
    _mk_task("t_4471_g", status="queued", seconds_ago=1000)
    assert _sweep(["t_4471_g"]) == 1
    assert _task_row("t_4471_g")[0] == "queued"



def test_terminal_complete_corrects_event_started_at_to_task_started():
    started = _iso(900)
    _mk_event(SEQ_BASE + 2, created_seconds_ago=1000)
    _mk_task("t_4471_h", status="running", seconds_ago=1000, started_at=started,
             event_seq=SEQ_BASE + 2)
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(SEQ_BASE + 2, "completed", exit_code=0, duration=900,
                          completed_at=_iso(0), result="done", task_id="t_4471_h")
    ev = _event_row(SEQ_BASE + 2)
    assert ev[0] == "completed"
    assert ev[1] == started
    assert ev[2] == 900


def test_terminal_complete_corrects_dispatch_started_at_in_production_formats():
    dispatch_naive = (datetime.now(timezone.utc) - timedelta(seconds=1000)
                      ).strftime("%Y-%m-%d %H:%M:%S")
    dispatch_iso = _iso(1000)
    task_started = _iso(900)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, "
            "agent_type, status, created_at, started_at, duration) "
            "VALUES (?,?,?,?,?,?,?,?,NULL)",
            (SEQ_BASE + 4, REPO, "#4471", "a2a_event", "coding", "running",
             dispatch_naive, dispatch_iso))
        db.commit()
    _mk_task("t_4471_j", status="running", seconds_ago=1000, started_at=task_started,
             event_seq=SEQ_BASE + 4)
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(SEQ_BASE + 4, "completed", exit_code=0, duration=900,
                          completed_at=_iso(0), result="done", task_id="t_4471_j")
    ev = _event_row(SEQ_BASE + 4)
    assert ev[1] == task_started
    assert ev[2] == 900


def test_terminal_complete_keeps_existing_started_at_when_already_distinct():
    task_started = _iso(500)
    event_started = _iso(900)
    _mk_event(SEQ_BASE + 3, created_seconds_ago=1000)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET started_at=? WHERE seq=?", (event_started, SEQ_BASE + 3))
        db.commit()
    _mk_task("t_4471_i", status="running", seconds_ago=1000, started_at=task_started,
             event_seq=SEQ_BASE + 3)
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(SEQ_BASE + 3, "completed", exit_code=0, duration=500,
                          completed_at=_iso(0), result="done", task_id="t_4471_i")
    assert _event_row(SEQ_BASE + 3)[1] == event_started



def test_queue_triage_reports_waiting_and_idle_runtime():
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, repo_key) VALUES (447101, 'eng-4471', 'eng-4471', 0, "
            "'online', 1, '')")
        db.commit()
    _mk_task("t_4471_done", status="completed", seconds_ago=7200, runtime_id=447101)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET completed_at=? WHERE id='t_4471_done'",
                  (_iso(7200),))
        db.commit()
    _mk_task("t_4471_wait", status="queued", seconds_ago=1200, runtime_id=447101)

    out = rt_public.queue_triage(repo_keys=[REPO], now=now,
                                 wait_threshold_seconds=900, idle_threshold_seconds=900)
    assert out["summary"]["waiting_total"] >= 1
    ids = {w["task_id"] for w in out["waiting"]}
    assert "t_4471_wait" in ids
    wait = next(w for w in out["waiting"] if w["task_id"] == "t_4471_wait")
    assert wait["breached"] is True
    assert wait["queue_wait_seconds"] >= 1100
    assert out["summary"]["idle_runtimes"] >= 1
    assert "t_4471_wait" in out["waiting_while_idle"]


def test_queue_triage_idle_threshold_defaults_to_env_sourced_value():
    import src.domains.runtime.engine.waiting_claim as wc

    assert wc.idle_threshold_seconds() == 900
    assert rt_public.idle_engine_threshold() == 900

    out = rt_public.queue_triage(repo_keys=[], now=1.0)
    assert out["idle_threshold_seconds"] == 900

    import os
    old = os.environ.get("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS")
    os.environ["WAITING_CLAIM_IDLE_THRESHOLD_SECONDS"] = "45"
    try:
        assert wc.idle_threshold_seconds() == 45
        out2 = rt_public.queue_triage(repo_keys=[], now=1.0)
        assert out2["idle_threshold_seconds"] == 45
    finally:
        if old is None:
            os.environ.pop("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS", None)
        else:
            os.environ["WAITING_CLAIM_IDLE_THRESHOLD_SECONDS"] = old


@pytest.mark.parametrize("terminal_status", ["timeout_failed", "blocked"])
def test_queue_triage_counts_terminal_vocabulary_for_idle(terminal_status):
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, repo_key) VALUES (447102, 'eng-4471-t', 'eng-4471-t', 0, "
            "'online', 1, '')")
        db.commit()
    _mk_task(f"t_4471_{terminal_status}_done", status=terminal_status,
             seconds_ago=7200, runtime_id=447102)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET completed_at=? WHERE id=?",
                  (_iso(7200), f"t_4471_{terminal_status}_done"))
        db.commit()
    _mk_task(f"t_4471_{terminal_status}_wait", status="queued",
             seconds_ago=1200, runtime_id=447102)

    out = rt_public.queue_triage(repo_keys=[REPO], now=now,
                                 wait_threshold_seconds=900, idle_threshold_seconds=900)
    assert 447102 in {r["runtime_id"] for r in out["idle_runtimes"]}
    assert f"t_4471_{terminal_status}_wait" in out["waiting_while_idle"]


@pytest.mark.parametrize("active_status", list(ACTIVE_TASK_STATUSES))
def test_queue_triage_inflight_follows_shared_slot_vocabulary(active_status):
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, repo_key) VALUES (447103, 'eng-4471-slot', 'eng-4471-slot', 0, "
            "'online', 1, '')")
        db.commit()
    _mk_task("t_4471_slot_done", status="completed", seconds_ago=7200, runtime_id=447103)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET completed_at=? WHERE id='t_4471_slot_done'",
                  (_iso(7200),))
        db.commit()
    _mk_task(f"t_4471_slot_{active_status}", status=active_status,
             seconds_ago=600, runtime_id=447103)

    out = rt_public.queue_triage(repo_keys=[REPO], now=now,
                                 wait_threshold_seconds=900, idle_threshold_seconds=900)
    _idle = {r["runtime_id"] for r in out["idle_runtimes"]}
    if active_status in SLOT_OCCUPYING_TASK_STATUSES:
        assert 447103 not in _idle
    else:
        assert 447103 in _idle


def test_queue_triage_empty_repo_keys_returns_empty():
    out = rt_public.queue_triage(repo_keys=[])
    assert out["waiting"] == [] and out["idle_runtimes"] == []
    assert out["summary"]["waiting_total"] == 0


def test_obs_queue_triage_route_echoes_repo_keys_truncation(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.insight.observability import overview as ovw
    from src.domains.insight.observability.overview import _scope_keys
    from src.domains.runtime.engine import waiting_claim as wc

    user = {"id": "u-4471", "username": "u", "org_id": 0, "org_role": "owner"}
    many = [f"gitcode:org/repo-{i}" for i in range(wc.REPO_KEYS_CAP + 3)]
    app.dependency_overrides[require_org_member] = lambda: user
    try:
        monkeypatch.setattr(ovw, "_scope_keys", lambda u, r: many)
        with TestClient(app) as cli:
            resp = cli.get("/api/obs/queue-triage")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["repo_keys_truncated"] is True
            assert body["repo_keys_total"] == wc.REPO_KEYS_CAP + 3
        monkeypatch.setattr(ovw, "_scope_keys",
                            lambda u, r: many[: wc.REPO_KEYS_CAP])
        with TestClient(app) as cli:
            body = cli.get("/api/obs/queue-triage").json()
            assert body["repo_keys_truncated"] is False
            assert body["repo_keys_total"] == wc.REPO_KEYS_CAP
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        monkeypatch.setattr(ovw, "_scope_keys", _scope_keys)


def test_queue_triage_idle_runtime_visible_only_within_caller_credentials():
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        for cid, owner in ((447201, "other-user-4471"), (447202, "me-4471")):
            c.execute(
                "INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, "
                "device_name, scope, owner_name, status) VALUES (?,?,?,?,'user',?,'active')",
                (cid, f"tok-{cid}", f"eng-{cid}", f"eng-{cid}", owner))
            c.execute(
                "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
                "status, healthy, repo_key, last_seen_at) VALUES (?,?,?,?,'online',1,'',?)",
                (cid, f"eng-{cid}", f"eng-{cid}", cid, _iso(0)))
        db.commit()
    for cid in (447201, 447202):
        _mk_task(f"t_4471_done_{cid}", status="completed", seconds_ago=7200, runtime_id=cid)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET completed_at=? WHERE id=?",
                      (_iso(7200), f"t_4471_done_{cid}"))
            db.commit()

    out = rt_public.queue_triage(repo_keys=[REPO], now=now, uname="me-4471",
                                 personal_org=True, wait_threshold_seconds=900,
                                 idle_threshold_seconds=900)
    ids = {r["runtime_id"] for r in out["idle_runtimes"]}
    assert 447201 not in ids
    assert 447202 in ids



def _alert_counts(wait_seconds: int = 900, no_session_seconds: int = 600) -> dict:
    return dict(rt_public.alerts_task_waiting_claim(
        _iso(wait_seconds), _iso(no_session_seconds)))


def test_alert_counts_genuine_waiting_claim_breach():
    _mk_task("t_4471_al1", status="queued", seconds_ago=1000, repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) == 1


def test_alert_exempts_serial_session_sibling():
    _mk_task("t_4471_alh", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-al-4471", repo_key=REPO_ALERT)
    _mk_task("t_4471_alw", status="queued", seconds_ago=6000,
             issue_session_id="iss-al-4471", repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) is None


def test_alert_uses_refreshed_serial_baseline_not_created_at():
    _mk_task("t_4471_alr", status="queued", seconds_ago=6000,
             serial_wait_since=_iso(100), repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) is None


def test_alert_claimed_no_session_uses_600s_branch_only():
    _mk_task("t_4471_ald", status="dispatched", seconds_ago=700,
             runtime_session_id="", repo_key=REPO_ALERT)
    _mk_task("t_4471_alq", status="queued", seconds_ago=700, repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) == 1


def test_waiting_claim_thresholds_share_sweeper_env(monkeypatch):
    monkeypatch.setenv("WAITING_CLAIM_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS", "200")
    assert rt_public.waiting_claim_thresholds() == (300, 200)
    monkeypatch.delenv("WAITING_CLAIM_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS", raising=False)
    assert rt_public.waiting_claim_thresholds() == (900, 600)


def test_alert_metric_follows_sweeper_env(monkeypatch):
    from src.domains.insight.observability import alerts as al
    _mk_task("t_4471_alm", status="queued", seconds_ago=400, repo_key=REPO_ALERT)
    monkeypatch.delenv("WAITING_CLAIM_TIMEOUT_SECONDS", raising=False)
    assert al._repo_metrics().get(REPO_ALERT, {}).get("task_waiting_claim", 0.0) == 0.0
    monkeypatch.setenv("WAITING_CLAIM_TIMEOUT_SECONDS", "300")
    assert al._repo_metrics().get(REPO_ALERT, {}).get("task_waiting_claim", 0.0) == 1.0