import asyncio
import contextlib
import os
import re
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)



def test_terminal_ack_ok_requires_business_status():
    from src.kernel.sandbox_orphan import terminal_ack_ok

    assert terminal_ack_ok({"status": "failed"}) is True
    assert terminal_ack_ok({"status": "completed"}) is True
    assert terminal_ack_ok({"status": "ok"}) is True
    assert terminal_ack_ok({}) is True
    assert terminal_ack_ok(None) is False
    assert terminal_ack_ok({"status": "error"}) is False
    assert terminal_ack_ok({"status": "rejected"}) is False



def test_orphan_reason_task_terminal_plus_stale():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="running", task_status="failed",
        last_refresh_at="2026-11-27T08:00:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800).startswith("task_terminal")


def test_orphan_reason_task_terminal_fresh_not_orphan():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="running", task_status="failed",
        last_refresh_at="2026-11-27T09:59:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800) == ""


def test_orphan_reason_real_running_exempt():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="running", task_status="running",
        last_refresh_at="2026-11-27T08:00:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800) == ""


def test_orphan_reason_task_missing_plus_stale():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="creating", task_status="",
        last_refresh_at="",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800) != ""



def test_task_state_vocabulary_derives_from_kernel():
    from src.kernel import sandbox_orphan as so
    from src.kernel.task_states import TERMINAL_TASK_STATUSES

    assert so.TERMINAL_TASK_STATES == frozenset(TERMINAL_TASK_STATUSES)
    assert so.LIVE_TASK_STATES == so.DESYNC_TASK_STATES
    assert so.LIVE_TASK_STATES == frozenset({"dispatched", "running"})
    assert "pending_self_report" not in so.LIVE_TASK_STATES
    assert "queued" not in so.LIVE_TASK_STATES


def test_blocked_task_is_terminal_for_orphan_reclaim():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="running", task_status="blocked",
        last_refresh_at="2026-11-27T08:00:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800).startswith("task_terminal")


def test_sandbox_state_vocabulary_shared_with_worker_ledger():
    from src.domains.runtime.agents.sandbox import ledger
    from src.kernel import sandbox_states as ss

    assert set(ledger.TERMINAL_STATES) == set(ss.ABNORMAL_TERMINAL_SANDBOX_STATES)
    assert set(ledger.OPEN_STATES) == set(ss.RECLAIMABLE_SANDBOX_STATES)
    assert "kill_failed" in ss.RECLAIMABLE_SANDBOX_STATES
    assert "kill_failed" not in ss.LIVE_SANDBOX_STATES
    assert not (ss.LIVE_SANDBOX_STATES & ss.TERMINAL_SANDBOX_STATES)



def _mk_client(monkeypatch, request_result, raw_result=None):
    from src.domains.runtime.engine.client import RuntimeClient

    c = RuntimeClient("http://127.0.0.1:1", "tk_test")
    c._v2_enabled = False

    async def _req(*a, **k):
        return request_result

    monkeypatch.setattr(c, "_request", _req)
    if raw_result is not None:
        async def _raw(*a, **k):
            return raw_result
        monkeypatch.setattr(c, "_request_raw", _raw)
    return c


def test_client_fail_business_error_is_not_ack(monkeypatch):
    c = _mk_client(monkeypatch, {"status": "error"})
    assert asyncio.run(c.fail("t1", "boom")) is None


def test_client_complete_business_ok_is_ack(monkeypatch):
    c = _mk_client(monkeypatch, {"status": "completed"})
    assert asyncio.run(c.complete("t1", "ok", 0)) == {"status": "completed"}


def test_client_fail_v2_business_error_falls_through_to_v1(monkeypatch):
    c = _mk_client(monkeypatch, {"status": "failed"}, raw_result=(200, {"status": "error"}, ""))
    c._v2_enabled = True
    assert asyncio.run(c.fail("t1", "boom", engine_uid="uid1")) == {"status": "failed"}



_SB_COLS = ("id", "sandbox_id", "task_id", "state", "last_refresh_at",
            "provider_id", "created_at")


class _SweepDb:

    def __init__(self, sandbox_rows, task_rows, activity_rows, last_error="",
                 runtime_info=None):
        self.sandbox = [dict(zip(_SB_COLS, r)) for r in sandbox_rows]
        self.tasks = {str(t[0]): {"status": str(t[1] or ""),
                                  "event_seq": (t[2] if len(t) > 2 else 0),
                                  "runtime_id": (t[3] if len(t) > 3 else 0)}
                      for t in task_rows}
        self.activity = list(activity_rows or [])
        self.runtime_info = dict(runtime_info or {})
        self.last_error = last_error
        self.log = []
        self.cursor_open = False
        self.event_updates = []
        self._rows = []
        self.rowcount = 1
        self.on_recheck = None

    @staticmethod
    def _state_set(sql: str):
        m = re.search(r"state in \(([^)]*)\)", sql.lower())
        return set(re.findall(r"'([a-z_]+)'", m.group(1))) if m else None

    def _scan(self, sql, args):
        s = sql.lower()
        args = list(args or ())
        rows = list(self.sandbox)
        states = self._state_set(s)
        if states:
            rows = [r for r in rows if r["state"] in states]
        if "coalesce(last_refresh_at" in s:
            cutoff = str(args[-1])
            rows = [r for r in rows if str(r.get("last_refresh_at") or "") >= cutoff]
        if "order by created_at asc" in s:
            rows.sort(key=lambda r: str(r.get("created_at") or ""))
        elif "order by last_refresh_at desc" in s:
            rows.sort(key=lambda r: str(r.get("last_refresh_at") or ""), reverse=True)
        m = re.search(r"limit (\d+)", s)
        if m:
            rows = rows[:int(m.group(1))]
        return [tuple(r.get(c) for c in _SB_COLS) for r in rows]

    def execute(self, sql, args=None):
        args = list(args or ())
        self.log.append((" ".join(sql.split()), args))
        s = sql.lower()
        self.rowcount = 1
        if s.startswith("select last_error from grape_t_cloud_sandboxes"):
            self._rows = [(self.last_error,)]
        elif s.startswith("select state, last_refresh_at from grape_t_cloud_sandboxes"):
            if self.on_recheck:
                self.on_recheck(self)
            rid = args[0] if args else None
            self._rows = [(r["state"], r["last_refresh_at"])
                          for r in self.sandbox if r["id"] == rid]
        elif s.startswith("select") and "from grape_t_cloud_sandboxes" in s:
            self._rows = self._scan(sql, args or ())
        elif "from task_messages" in s:
            ids = set(args or ())
            self._rows = [(tid, ts) for tid, ts in self.activity if tid in ids]
        elif "from agent_runtimes" in s:
            ids = set(args or ())
            self._rows = [(rid, self.runtime_info[rid])
                          for rid in ids if rid in self.runtime_info]
        elif "from agent_tasks" in s and s.startswith("select"):
            ids = set(args or ())
            self._rows = [(tid, v["status"], v["event_seq"], v["runtime_id"])
                          for tid, v in self.tasks.items() if tid in ids]
        elif s.startswith("update agent_tasks"):
            allowed = set(str(x) for x in (args[4:] if len(args) > 4 else ()))
            tid = str(args[3])
            cur = self.tasks.get(tid, {}).get("status")
            if cur in allowed:
                self.tasks[tid]["status"] = "failed"
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif s.startswith("update events"):
            self.event_updates.append(args)
            self.rowcount = 1
        elif s.startswith("update grape_t_cloud_sandboxes set provider_id="):
            hit = 0
            for r in self.sandbox:
                if r["id"] == args[1] and not r.get("provider_id"):
                    r["provider_id"] = args[0]
                    hit += 1
            self.rowcount = hit
            self._rows = []
        elif s.startswith("update grape_t_cloud_sandboxes"):
            allowed = set(str(x) for x in (args[3:] if len(args) > 3 else ()))
            rid = args[2]
            hit = 0
            for r in self.sandbox:
                if r["id"] == rid and (not allowed or r["state"] in allowed):
                    r["state"] = "kill_failed" if "kill_failed" in s else "killed"
                    r["last_refresh_at"] = args[0]
                    if "kill_attempts=coalesce" in s:
                        r["kill_attempts"] = int(r.get("kill_attempts") or 0) + 1
                    hit += 1
            self.rowcount = hit
            self._rows = []
        else:
            self._rows = []
        return self.rowcount

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


def _run_sweep(db, kill_fn=None, window_s=1800, max_rows=None, lookback_s=86400,
               grace_s=None, now="2026-11-27T10:00:00+00:00"):
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    @contextlib.contextmanager
    def _cf():
        db.cursor_open = True
        try:
            yield db
        finally:
            db.cursor_open = False

    out = sw.sweep_sandbox_orphans_once(
        cursor_factory=_cf, commit=lambda: None, kill_fn=kill_fn,
        window_s=window_s, now=now,
        max_rows=max_rows, lookback_s=lookback_s, grace_s=grace_s)
    return out, db.log


def _mk(sandbox_rows, task_rows, activity_rows=None, last_error="",
        runtime_info=None):
    return _SweepDb(sandbox_rows, task_rows, activity_rows or [], last_error,
                    runtime_info=runtime_info)


def _task_updates(log):
    return [(s, a) for s, a in log if s.upper().startswith("UPDATE AGENT_TASKS")]


def _counts(out):
    return {k: out[k] for k in ("task_desync", "orphan_sandbox", "slot_leaked")}


def test_sweep_converges_task_desync_when_sandbox_terminal():
    sandbox_rows = [("row1", "sbx1", "t1", "killed", "2026-11-27T08:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t1", "running", 0)])
    out, log = _run_sweep(db)
    assert out["task_desync"] == 1
    updates = _task_updates(log)
    assert updates, "必须收敛 agent_tasks 终态"
    assert db.tasks["t1"]["status"] == "failed"


def test_sweep_desync_waits_for_settle_grace_after_sandbox_killed():
    sandbox_rows = [("row_g1", "sbx_g", "t_grace", "killed",
                     "2026-11-27T10:00:00+00:00", "p1", "")]
    activity_rows = [("t_grace", "2026-11-27T09:59:55+00:00")]
    db = _mk(sandbox_rows, [("t_grace", "running", 0)], activity_rows)
    out, log = _run_sweep(db, grace_s=120)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert not _task_updates(log), "收尾瞬时态不得改写任务"
    assert db.tasks["t_grace"]["status"] == "running"

    out2, log2 = _run_sweep(db, grace_s=120, now="2026-11-27T10:02:30+00:00")
    assert out2["task_desync"] == 1
    assert _task_updates(log2)
    assert db.tasks["t_grace"]["status"] == "failed"


def test_sweep_desync_grace_also_requires_quiet_task_activity():
    sandbox_rows = [("row_g2", "sbx_g2", "t_grace2", "killed",
                     "2026-11-27T09:59:30+00:00", "p1", "")]
    activity_rows = [("t_grace2", "2026-11-27T06:00:00+00:00")]
    db = _mk(sandbox_rows, [("t_grace2", "running", 0)], activity_rows)
    out, log = _run_sweep(db, grace_s=120)
    assert out["task_desync"] == 0, "终态行未过宽限不得收敛"
    assert not _task_updates(log)


def test_sweep_ignores_stale_row_when_task_requeued_with_new_box():
    sandbox_rows = [
        ("row_s1", "sbx_old", "t_s", "stale", "2026-11-27T08:00:00+00:00", "p1", "2026-11-27T07:00:00+00:00"),
        ("row_s2", "sbx_new", "t_s", "running", "2026-11-27T09:59:00+00:00", "p1", "2026-11-27T08:30:00+00:00"),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_s", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert killed == []
    assert not _task_updates(log)


def test_sweep_ignores_stale_row_even_without_open_box():
    sandbox_rows = [("row_s3", "sbx_x", "t_s3", "stale", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_s3", "queued", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert not _task_updates(log)


def test_sweep_kill_failed_row_with_live_task_retries_kill_not_desync():
    sandbox_rows = [("row_s4", "sbx_kf", "t_kf", "kill_failed", "2026-11-27T06:00:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t_kf", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert out["task_desync"] == 0
    assert killed == ["sbx_kf"]
    assert not _task_updates(log)


def test_sweep_desync_exempts_task_with_newer_open_box():
    sandbox_rows = [
        ("row_d1", "sbx_d_old", "t_d", "killed", "2026-11-27T06:00:00+00:00", "p1", "2026-11-27T05:00:00+00:00"),
        ("row_d2", "sbx_d_new", "t_d", "running", "2026-11-27T09:59:00+00:00", "p1", "2026-11-27T08:00:00+00:00"),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_d", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert killed == []
    assert not _task_updates(log)


def test_sweep_desync_still_fires_for_lost_state():
    sandbox_rows = [("row_l1", "sbx_l", "t_l", "lost", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_l", "dispatched", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert out["task_desync"] == 1
    assert _task_updates(log)


def test_sweep_scan_splits_live_and_terminal_windows():
    sandbox_rows = [("row_q", "sbx_q", "t_q", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_q", "running", 0)])
    _, log = _run_sweep(db, kill_fn=lambda r: True)
    scans = [(s, a) for s, a in log if s.upper().startswith("SELECT ID, SANDBOX_ID")
             and "FROM GRAPE_T_CLOUD_SANDBOXES" in s.upper()]
    assert len(scans) == 2, f"live/终态必须分窗扫描，实际 {len(scans)} 条"
    live_sql, live_args = scans[0]
    term_sql, term_args = scans[1]
    live_sql, term_sql = live_sql.upper(), term_sql.upper()
    assert tuple(live_args) == ("creating", "running")
    assert "ORDER BY CREATED_AT ASC" in live_sql
    assert "COALESCE(LAST_REFRESH_AT" not in live_sql
    assert set(term_args[:-1]) == {"kill_failed", "killed", "lost"}
    assert "COALESCE(LAST_REFRESH_AT" not in term_sql
    assert "AND LAST_REFRESH_AT >= ?" in term_sql
    assert "ORDER BY LAST_REFRESH_AT DESC" in term_sql
    assert "<=" not in term_sql
    assert term_args[-1] == "2026-11-26T10:00:00+00:00"


def test_sweep_oldest_open_orphan_survives_terminal_row_accumulation():
    old = "2026-11-01T00:00:00+00:00"
    sandbox_rows = [("row_open", "sbx_orphan", "t_orphan", "running", old, "p1", old)]
    sandbox_rows += [(f"row_k{i}", f"sbx_k{i}", f"t_k{i}", "killed",
                      "2026-11-27T06:00:00+00:00", "p1", "2026-11-27T05:00:00+00:00")
                     for i in range(6000)]
    db = _mk(sandbox_rows, [("t_orphan", "failed", 0)])
    killed = []
    out, _ = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True,
                        max_rows=5000)
    assert killed == ["sbx_orphan"], "最老 open 孤儿不得被累积终态行挤出窗口"
    assert out["orphan_sandbox"] == 1


def test_sweep_kills_orphan_sandbox_and_returns_slot():
    sandbox_rows = [("row2", "sbx2", "t2", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t2", "failed", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == ["sbx2"]
    assert out["orphan_sandbox"] == 1
    sb_updates = [s for s, _ in log
                  if s.upper().startswith("UPDATE GRAPE_T_CLOUD_SANDBOXES")]
    assert sb_updates, "必须把孤儿行置非 live（归还槽位）"
    assert db.sandbox[0]["state"] == "killed"


def test_sweep_kill_failure_counts_slot_leaked():
    sandbox_rows = [("row3", "sbx3", "t3", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t3", "failed", 0)])
    out, _ = _run_sweep(db, kill_fn=lambda r: False)
    assert out["slot_leaked"] == 1
    assert db.sandbox[0]["state"] == "kill_failed"


def test_sweep_does_not_touch_real_running():
    sandbox_rows = [("row4", "sbx4", "t4", "running", "2026-11-27T09:59:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t4", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r) or True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert killed == []


def test_sweep_exempts_pending_self_report_task():
    sandbox_rows = [("row_p", "sbx_p", "t_p", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t_p", "2026-11-27T06:00:00+00:00")]
    killed = []
    db = _mk(sandbox_rows, [("t_p", "pending_self_report", 0)], activity_rows)
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == [], "等自报的任务不得被杀箱"
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert db.tasks["t_p"]["status"] == "pending_self_report"
    assert not _task_updates(log)


def test_sweep_reclaims_silent_timeout_stuck_running():
    sandbox_rows = [("row5", "sbx5", "t5", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t5", "2026-11-27T06:00:00+00:00")]
    killed = []
    db = _mk(sandbox_rows, [("t5", "running", 0)], activity_rows)
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == ["sbx5"]
    assert out["orphan_sandbox"] == 1 and out["task_desync"] == 1
    assert _task_updates(log)


def test_sweep_exempts_running_task_with_fresh_activity():
    sandbox_rows = [("row6", "sbx6", "t6", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t6", "2026-11-27T09:59:00+00:00")]
    killed = []
    db = _mk(sandbox_rows, [("t6", "running", 0)], activity_rows)
    out, _ = _run_sweep(db, kill_fn=lambda r: killed.append(r) or True)
    assert killed == []
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}


def test_sweep_does_not_converge_queued_task_with_killed_box():
    sandbox_rows = [("row_qk", "sbx_qk", "t_qk", "killed", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_qk", "queued", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert not _task_updates(log)


def test_sweep_desync_write_restricted_to_dispatched_running():
    sandbox_rows = [
        ("row_f2_orphan", "sbx_other", "t_other", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_f2", "sbx_f2", "t_f2", "killed", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]

    def _requeue_during_kill(row):
        db.tasks["t_f2"]["status"] = "queued"
        return True

    db = _mk(sandbox_rows, [("t_f2", "running", 0), ("t_other", "failed", 0)])
    out, log = _run_sweep(db, kill_fn=_requeue_during_kill)
    updates = _task_updates(log)
    assert updates, "读后回队仍会尝试收敛"
    _sql, _args = updates[0]
    assert set(_args[4:]) == {"dispatched", "running"}, "写入集合必须排除 queued"
    assert "queued" not in _sql.lower().replace("?", "")
    assert out["task_desync"] == 0, "回队任务不得计入 desync"
    assert db.tasks["t_f2"]["status"] == "queued", "写入不得命中 queued 任务"


def test_sweep_event_not_converged_when_task_update_misses():
    sandbox_rows = [
        ("row_f8_orphan", "sbx_f8_other", "t_f8_other", "running",
         "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_f8", "sbx_f8", "t_f8", "killed", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]

    def _requeue_during_kill(row):
        db.tasks["t_f8"]["status"] = "queued"
        return True

    db = _mk(sandbox_rows,
             [("t_f8", "running", 51), ("t_f8_other", "failed", 52)])
    out, log = _run_sweep(db, kill_fn=_requeue_during_kill)
    assert _task_updates(log), "读后回队仍会尝试收敛任务"
    assert db.tasks["t_f8"]["status"] == "queued", "任务命中 0 行不得被改写"
    assert not db.event_updates, "任务命中 0 行时事件不得被单侧置 failed"
    assert out["task_desync"] == 0


def test_sweep_kills_outside_lock_scope():
    sandbox_rows = [
        ("row_f3a", "sbx_f3a", "t_f3a", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_f3b", "sbx_f3b", "t_f3b", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]
    db = _mk(sandbox_rows, [("t_f3a", "failed", 0), ("t_f3b", "failed", 0)])
    inside = []

    def _kill(row):
        inside.append(db.cursor_open)
        return True

    out, _ = _run_sweep(db, kill_fn=_kill)
    assert out["orphan_sandbox"] == 2
    assert inside == [False, False], f"杀箱时游标仍打开：{inside}"


def test_sweep_skips_kill_when_box_was_renewed_after_decision():
    sandbox_rows = [("row_rn", "sbx_rn", "t_rn", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t_rn", "failed", 0)])

    def _renew(state):
        state.sandbox[0]["last_refresh_at"] = "2026-11-27T09:58:00+00:00"

    db.on_recheck = _renew
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == [], "续租过的活箱不得被杀"
    assert out["renewed_skipped"] == 1
    assert out["orphan_sandbox"] == 0
    assert not [s for s, _ in log if s.upper().startswith("UPDATE GRAPE_T_CLOUD_SANDBOXES")], \
        "放弃的行不得写台账（否则活箱被记账成 killed）"
    assert db.sandbox[0]["state"] == "running"


def test_sweep_rechecks_each_box_right_before_killing():
    sandbox_rows = [
        ("row_a", "sbx_a", "t_a", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_b", "sbx_b", "t_b", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_a", "failed", 0), ("t_b", "failed", 0)])

    def _kill(row):
        killed.append(row.get("sandbox_id"))
        if row.get("id") == "row_a":
            db.sandbox[1]["last_refresh_at"] = "2026-11-27T09:58:00+00:00"
        return True

    out, log = _run_sweep(db, kill_fn=_kill)
    assert killed == ["sbx_a"], "第二箱在复核时已续租，不得杀"
    assert out["renewed_skipped"] == 1
    assert out["orphan_sandbox"] == 1
    assert db.sandbox[1]["state"] == "running"


def test_sweep_orphan_task_renewal_keeps_task_running():
    sandbox_rows = [("row_ot", "sbx_ot", "t_ot", "running",
                     "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t_ot", "2026-11-27T06:00:00+00:00")]
    killed = []
    db = _mk(sandbox_rows, [("t_ot", "running", 0)], activity_rows)

    def _renew(state):
        state.sandbox[0]["last_refresh_at"] = "2026-11-27T09:58:00+00:00"

    db.on_recheck = _renew
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == []
    assert out["renewed_skipped"] == 1
    assert out["task_desync"] == 0
    assert db.tasks["t_ot"]["status"] == "running", "已续租的活任务不得被判 failed"
    assert not _task_updates(log), "续租放弃时不得写 agent_tasks"
    assert not db.event_updates


def test_sweep_persists_killed_ledger_when_recheck_read_fails():
    sandbox_rows = [
        ("row_a", "sbx_a", "t_a", "running", "2026-11-27T06:00:00+00:00", "p1",
         "2026-11-27T05:00:00+00:00"),
        ("row_b", "sbx_b", "t_b", "running", "2026-11-27T06:00:00+00:00", "p1",
         "2026-11-27T06:00:00+00:00"),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_a", "failed", 0), ("t_b", "failed", 0)])
    calls = {"n": 0}

    def _fail_on_second(state):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("recheck read down")

    db.on_recheck = _fail_on_second
    out, _ = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == ["sbx_a"], "第一箱复核通过后被杀；第二箱复核读失败不得动手"
    assert db.sandbox[0]["state"] == "killed", "已杀箱的台账必须落账"
    assert db.sandbox[1]["state"] == "running", "复核读失败的第二箱本轮不动"
    assert out["orphan_sandbox"] == 1
    assert out["failed"].get("recheck") == 1


def test_sweep_segment_failure_differs_from_empty_round():
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    @contextlib.contextmanager
    def _broken_cf():
        raise RuntimeError("db down")
        yield

    out = sw.sweep_sandbox_orphans_once(
        cursor_factory=_broken_cf, commit=lambda: None, kill_fn=lambda r: True,
        window_s=1800, now="2026-11-27T10:00:00+00:00", max_rows=10, lookback_s=86400)
    assert out["failed"] == {"sandbox_read": 1}
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}


def test_sweep_writes_audit_rows_for_converge_and_reclaim(monkeypatch):
    from src.domains.mgmt import public as mg

    events = []
    monkeypatch.setattr(mg, "log_audit",
                        lambda et, **kw: events.append((et, kw)))
    sandbox_rows = [
        ("row_au1", "sbx_au1", "t_au1", "killed", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_au2", "sbx_au2", "t_au2", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_au3", "sbx_au3", "t_au3", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]
    db = _mk(sandbox_rows, [("t_au1", "running", 0), ("t_au2", "failed", 0), ("t_au3", "failed", 0)])

    def _kill(row):
        return row["sandbox_id"] != "sbx_au3"

    out, _ = _run_sweep(db, kill_fn=_kill)
    assert out["task_desync"] == 1 and out["orphan_sandbox"] == 2 and out["slot_leaked"] == 1

    by_event = {}
    for et, kw in events:
        by_event.setdefault(et, []).append(kw)
    desync = by_event["task_state_desync_converged"][0]["detail"]
    assert desync["task_id"] == "t_au1"
    assert desync["sandbox_id"] == "sbx_au1"
    assert desync["reason"] == "sandbox_terminal_task_nonterminal"
    assert (desync["from"], desync["to"]) == ("running", "failed")

    reclaimed = by_event["sandbox_orphan_reclaimed"][0]["detail"]
    assert reclaimed["sandbox_id"] == "sbx_au2" and reclaimed["task_id"] == "t_au2"
    assert (reclaimed["from"], reclaimed["to"]) == ("running", "killed")
    assert reclaimed["reason"].startswith("task_terminal")

    leaked = by_event["sandbox_slot_leaked"][0]["detail"]
    assert leaked["sandbox_id"] == "sbx_au3"
    assert (leaked["from"], leaked["to"]) == ("running", "kill_failed")


def test_sweep_desync_releases_busy_slot():
    sandbox_rows = [("row_rel", "sbx_rel", "t_rel", "killed", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_rel", "running", 0, 77)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert out["task_desync"] == 1
    release = [s for s, _ in log if "BUSY_SLOTS" in s.upper()]
    assert release, "收敛写必须调用 release_busy_slot 归还引擎槽"


def test_sweep_kill_failure_keeps_single_bounded_reason():
    sandbox_rows = [("row_b1", "sbx_b1", "t_b1", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_b1", "failed", 0)], last_error="previous")
    out, log = _run_sweep(db, kill_fn=lambda r: False)
    assert out["slot_leaked"] == 1
    assert not [s for s, _ in log if "||" in s], "SQL 不得使用 `||` 拼接"
    appends = [(s, a) for s, a in log
               if s.upper().startswith("UPDATE GRAPE_T_CLOUD_SANDBOXES") and "KILL_FAILED" in s.upper()]
    assert appends, "杀失败必须写 kill_failed/lost"
    _sql, args = appends[0]
    assert "last_refresh_at" not in _sql, "杀失败不是续租，不能刷新 last_refresh_at"
    assert "kill failed" in str(args)
    assert "previous" not in str(args), "错误只保留最新一次，不能无限追加"



class _FakeProvider:
    def __init__(self, config, result):
        self.config = config
        self.result = result
        self.killed = []

    def kill_sandbox(self, sandbox_id):
        self.killed.append(sandbox_id)
        return self.result


class _FakeAdapter:

    def __init__(self, result=True):
        self.result = result
        self.normalized = None
        self.provider = None

    def normalize_db_config(self, db_row):
        self.normalized = db_row
        cfg = {
            "platform": db_row.get("platform"),
            "name": db_row.get("name") or "cube",
            "api_url": db_row.get("endpoint", ""),
            "api_key": db_row.get("api_key", ""),
            "max_sandboxes": db_row.get("max_sandboxes", 10),
            "provider_id": db_row.get("provider_id"),
        }
        cfg.update(db_row.get("extra_config") or {})
        return cfg

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config):
        self.provider = _FakeProvider(config, self.result)
        return self.provider


def _patch_kill_env(monkeypatch, adapter):
    from src.domains.mgmt import public as mg
    from src.domains.runtime.agents.sandbox import backends

    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {
        "platform": "cubesandbox",
        "endpoint": "https://cube.example",
        "api_key": "k",
        "provider_id": pid,
        "max_sandboxes": 4,
        "extra_config": {"sandbox_domain": "s.example", "timeout": 30},
    })
    monkeypatch.setattr(backends, "get_adapter",
                        lambda p: adapter if p == "cubesandbox" else None)


def test_default_kill_fn_normalizes_db_config_and_honors_provider_false(monkeypatch):
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    ad = _FakeAdapter(result=False)
    _patch_kill_env(monkeypatch, ad)

    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx1"}) == (
        False, "provider_returned_false")
    assert ad.normalized["endpoint"] == "https://cube.example"
    assert "name" not in ad.normalized, "生产侧不返回 name，不得伪造空串覆盖 adapter 默认"
    assert ad.provider.config["api_url"] == "https://cube.example"
    assert ad.provider.config["name"] == "cube"
    assert ad.provider.config["max_sandboxes"] == 4
    assert ad.provider.config["provider_id"] == "p1"
    assert ad.provider.config["sandbox_domain"] == "s.example"
    assert ad.provider.config["timeout"] == 30
    assert "extra_config" not in ad.provider.config
    assert ad.provider.killed == ["sbx1"]


def test_default_kill_fn_returns_true_only_when_provider_kill_succeeds(monkeypatch):
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    ad = _FakeAdapter(result=True)
    _patch_kill_env(monkeypatch, ad)
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx2"}) == (True, "")
    assert ad.provider.config["api_url"] == "https://cube.example"


def test_default_kill_fn_missing_config_or_adapter_is_false(monkeypatch):
    from src.domains.mgmt import public as mg
    from src.domains.runtime.agents.sandbox import backends
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {})
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx3"}) == (
        False, "provider_config_missing")

    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {
        "platform": "unknown", "endpoint": "x", "api_key": "k", "extra_config": {}})
    monkeypatch.setattr(backends, "get_adapter", lambda p: None)
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx3"}) == (
        False, "adapter_unavailable")



def test_sandbox_refresh_reports_lease_to_control_plane():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase

    seen = []

    class _Sandbox(CloudSandboxBase):
        def _do_refresh(self, duration=None):
            seen.append(("refresh", duration))

    sb = _Sandbox(issue_id="4809", repo_key="grape-dev/grape", provider_name="cube",
                  state_reporter=lambda **kw: seen.append(
                      ("report", kw["state"], kw.get("agent_installed"))))
    sb._sandbox_id = "sbx_lease"
    sb.refresh(600)
    assert seen[0] == ("refresh", 600)
    assert ("report", "running", 1) in seen, \
        "续租上报须带 running 与已安装态，否则会覆盖 agent_installed"



def test_cleanup_running_with_null_started_at_uses_created_at():
    from datetime import datetime, timedelta, timezone
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine import cleanup

    rt = 9809
    tid = "t_4809cleanup"
    old = (datetime.now(timezone.utc) - timedelta(minutes=180)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, "
                  "healthy, installed, busy_slots, max_concurrent) "
                  "VALUES (?,?,0,'online',1,1,1,4)", (rt, "4809-engine"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, created_at) "
            "VALUES (?, 'sess4809', ?, '4809/repo', 'coding', 'issue_opened', 'running', "
            "'x','','{}','{}','#4809','sess-rt',NULL,?)",
            (tid, rt, old))
        db.commit()
    try:
        cleanup.sweep_stuck_agent_tasks_once(queued_stale_minutes=180,
                                            dead_runtime_minutes=30,
                                            long_running_minutes=360,
                                            idle_running_minutes=120)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
            assert c.fetchone()[0] == "failed"
            c.execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (rt,))
            assert c.fetchone()[0] == 0
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (rt,))
            db.commit()



def test_orphan_metrics_install_and_record():
    from prometheus_client import CollectorRegistry
    from src.kernel import sandbox_orphan_metrics as m

    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False
    m.record_orphan_sandbox_running("running")
    m.record_task_state_desync("sandbox_terminal_task_running")
    m.record_sandbox_slot_leaked("kill_failed")
    m.record_sweep_failure("sandbox_read")



def test_default_kill_fn_config_errors_become_kill_reason(monkeypatch):
    from src.domains.mgmt import public as mg
    from src.domains.runtime.agents.sandbox import backends
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    ad = _FakeAdapter(result=False)
    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {
        "platform": "cubesandbox", "endpoint": "https://cube.example",
        "api_key": "", "provider_id": pid, "max_sandboxes": 4,
        "extra_config": {}, "config_errors": ["api_key_decrypt_failed"]})
    monkeypatch.setattr(backends, "get_adapter",
                        lambda p: ad if p == "cubesandbox" else None)
    rv = sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx1"})
    assert rv == (False, "api_key_decrypt_failed")
    assert ad.provider.killed == ["sbx1"], "配置降级不阻断 kill 尝试（可能仍可用）"

    ad2 = _FakeAdapter(result=True)
    monkeypatch.setattr(backends, "get_adapter",
                        lambda p: ad2 if p == "cubesandbox" else None)
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx2"}) == (True, "")


def test_sweep_slot_leaked_label_carries_kill_reason(monkeypatch):
    from src.kernel import sandbox_orphan_metrics as metrics

    labels = []
    monkeypatch.setattr(metrics, "record_sandbox_slot_leaked",
                        lambda reason="": labels.append(reason))
    sandbox_rows = [("row_k", "sbx_k", "t_k", "running",
                     "2026-11-27T08:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_k", "running", 0)])
    out, _ = _run_sweep(
        db, kill_fn=lambda r: (False, "provider_config_error:extra_config_parse_failed"))
    assert out["slot_leaked"] == 1
    assert labels == ["provider_config_error:extra_config_parse_failed"]


def test_kill_config_flags_and_logs_provider_faults(monkeypatch, caplog):
    import logging
    import sqlite3 as _sqlite3

    caplog.set_level(logging.WARNING, logger="devops-bot")
    from src.domains.mgmt import public as mg

    conn = _sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_sandbox_provider_config (platform TEXT, "
                  "endpoint TEXT, api_key_enc TEXT, extra_config TEXT, id TEXT, "
                  "max_sandboxes INTEGER)")
    conn.execute("INSERT INTO grape_t_sandbox_provider_config VALUES "
                 "('cubesandbox', 'https://e', 'not!a!token', '{bad json', 'p1', 4)")

    class _Cur:
        def __init__(self, c):
            self._c = c

        def execute(self, sql, args=None):
            sql = sql.replace("%s", "?")
            self._rows = self._c.execute(sql, args or ()).fetchall()

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _Registry:
        def cursor(self, domain):
            class _Ctx:
                def __enter__(self):
                    return _Cur(conn)

                def __exit__(self, *a):
                    return False
            return _Ctx()

    monkeypatch.setattr(mg, "db_registry", _Registry())
    out = mg.sandbox_provider_kill_config("p1")
    assert out["config_errors"] == ["api_key_decrypt_failed",
                                    "extra_config_parse_failed"]
    assert out["api_key"] == "" and out["extra_config"] == {}
    warnings = " | ".join(r.getMessage() for r in caplog.records)
    assert "decrypt api_key failed" in warnings
    assert "parse extra_config failed" in warnings


def test_state_refresh_index_migration_creates_and_verifies(monkeypatch):
    import sqlite3 as _sqlite3

    from src.domains.runtime.migrations import cloud_sandboxes_state_refresh_index as mig

    conn = _sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_cloud_sandboxes (id TEXT, state TEXT, "
                  "last_refresh_at TEXT)")

    class _Lock:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    class _Db:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda domain: (_Db(), _Lock()))
    monkeypatch.setattr("src.kernel.table_ownership.should_skip", lambda t: False)

    mig.ensure_cloud_sandboxes_state_refresh_index()
    mig.ensure_cloud_sandboxes_state_refresh_index()
    idx = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name='idx_cloud_sandboxes_state_refresh'").fetchone()
    assert idx, "复合索引 (state, last_refresh_at) 必须建出"
    mig.verify_cloud_sandboxes_state_refresh_index()


def test_orphan_window_defaults_from_sweep_interval(monkeypatch):
    from src.kernel import sandbox_orphan as so

    cases = [
        (None, None, 1800),
        ("3600", None, 7200),
        ("60", None, 900),
        ("bad", None, 1800),
        (None, "999", 999),
        ("3600", "900", 900),
    ]
    for iv, wv, expected in cases:
        monkeypatch.delenv("SWEEPER_INTERVAL_SECONDS", raising=False)
        monkeypatch.delenv("CLOUD_SANDBOX_ORPHAN_WINDOW_S", raising=False)
        if iv is not None:
            monkeypatch.setenv("SWEEPER_INTERVAL_SECONDS", iv)
        if wv is not None:
            monkeypatch.setenv("CLOUD_SANDBOX_ORPHAN_WINDOW_S", wv)
        assert so.orphan_window_s() == expected, (iv, wv, so.orphan_window_s())


def test_orphan_reason_window_default_derives_from_interval(monkeypatch):
    from src.kernel import sandbox_orphan as so

    now = "2026-11-27T10:00:00+00:00"
    three_hours_ago = "2026-11-27T07:00:00+00:00"
    monkeypatch.delenv("CLOUD_SANDBOX_ORPHAN_WINDOW_S", raising=False)

    monkeypatch.setenv("SWEEPER_INTERVAL_SECONDS", "7200")
    assert so.sandbox_orphan_reason(
        state="running", task_status="completed",
        last_refresh_at=three_hours_ago, now_iso=now) == ""

    monkeypatch.delenv("SWEEPER_INTERVAL_SECONDS", raising=False)
    assert so.sandbox_orphan_reason(
        state="running", task_status="completed",
        last_refresh_at=three_hours_ago, now_iso=now) != ""

    monkeypatch.setenv("SWEEPER_INTERVAL_SECONDS", "7200")
    assert so.stale_running_orphan_reason(
        task_status="running", last_refresh_at=three_hours_ago,
        last_activity_at=three_hours_ago, now_iso=now) == ""
    monkeypatch.delenv("SWEEPER_INTERVAL_SECONDS", raising=False)
    assert so.stale_running_orphan_reason(
        task_status="running", last_refresh_at=three_hours_ago,
        last_activity_at=three_hours_ago, now_iso=now) != ""



def test_sweep_resolves_missing_provider_id_from_task_runtime_info():
    import json

    sandbox_rows = [("row_pid", "sbx_pid", "t_pid", "running",
                     "2026-11-27T06:00:00+00:00", "", "")]
    db = _mk(sandbox_rows, [("t_pid", "failed", 0, 42)],
             runtime_info={42: json.dumps({"provider_id": "prov-7484",
                                           "platform": "devbox-demo"})})
    seen = []
    out, _log = _run_sweep(
        db, kill_fn=lambda r: seen.append(r.get("provider_id")) or True)
    assert seen == ["prov-7484"], "解析出的 provider_id 必须传给 kill"
    assert db.sandbox[0]["provider_id"] == "prov-7484", "解析结果必须回写台账"
    assert db.sandbox[0]["state"] == "killed"
    assert db.sandbox[0]["kill_attempts"] == 1, "成功回收也要留下尝试计数"
    assert out["orphan_sandbox"] == 1


def test_sweep_resolves_missing_provider_id_from_runtime_info_platform(monkeypatch):
    import json

    from src.domains.mgmt import public as mgmt_public

    seen = []

    def _by_platform(platform):
        seen.append(platform)
        return "prov-platform" if platform == "cubesandbox" else ""

    monkeypatch.setattr(mgmt_public, "sandbox_provider_id_by_platform", _by_platform)
    sandbox_rows = [("row_plat", "sbx_plat", "t_plat", "running",
                     "2026-11-27T06:00:00+00:00", "", "")]
    db = _mk(sandbox_rows, [("t_plat", "failed", 0, 42)],
             runtime_info={42: json.dumps({"platform": "cubesandbox"})})
    killed = []
    out, _log = _run_sweep(
        db, kill_fn=lambda r: killed.append(r.get("provider_id")) or True)
    assert seen == ["cubesandbox"]
    assert killed == ["prov-platform"], "平台兜底解析结果必须传给 kill"
    assert db.sandbox[0]["provider_id"] == "prov-platform"
    assert out["orphan_sandbox"] == 1


def test_resolve_empty_provider_ids_ignores_ledger_provider_name(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    seen = []
    monkeypatch.setattr(mgmt_public, "sandbox_provider_id_by_platform",
                        lambda platform: seen.append(platform) or "prov-wrong")
    monkeypatch.setattr(sw, "_runtime_info_anchors", lambda *a, **k: {})
    rows = [{"id": "r1", "task_id": "t1", "provider_id": "",
             "provider": "cubesandbox-cred"}]
    resolved = sw._resolve_empty_provider_ids(rows, {"t1": {"runtime_id": 7}}, None)
    assert resolved == []
    assert seen == [], "无 runtime_info 平台名时不得用台账凭据名兜底"


def test_sweep_unresolvable_provider_id_still_counts_kill_attempt():
    sandbox_rows = [("row_nop", "sbx_nop", "t_nop", "running",
                     "2026-11-27T06:00:00+00:00", "", "")]
    db = _mk(sandbox_rows, [("t_nop", "failed", 0)])

    def _kill(row):
        assert row.get("provider_id") == "", "无锚时不得凭空填 provider_id"
        return False, "missing_provider_or_sandbox_id"

    out, _log = _run_sweep(db, kill_fn=_kill)
    assert db.sandbox[0]["state"] == "kill_failed"
    assert db.sandbox[0]["kill_attempts"] == 1
    assert out["slot_leaked"] == 1


def test_default_kill_fn_empty_provider_reports_missing_without_db():
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    assert sw._default_kill_fn({"provider_id": "", "sandbox_id": "sbx"}) == (
        False, "missing_provider_or_sandbox_id")
