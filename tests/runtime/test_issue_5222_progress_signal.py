import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import liveness as lv
from src.domains.runtime.engine import no_progress_policy as npp
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import task_activity as ta

RK = "gitcode:issue5222/progress"
SEQ_BASE = 95222
RT = 52221
WINDOW = float(lv.PENDING_STREAM_ACTIVE_WINDOW_SECONDS)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
              "PENDING_STREAM_ACTIVE_WINDOW_SECONDS",
              "GRAPE_TASK_TIMEOUT_CONFIG",
              "RUNTIME_HEARTBEAT_INTERVAL", "RUNTIME_STALE_WINDOW"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i5222_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i5222_%'", ()),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 100)),
        ):
            c.execute(sql, args)
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(tid, seq, started_secs_ago=831, status="running", errors=None,
               env_extra="{}", skill="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, skill, event_seq, started_at, errors) "
            "VALUES (?,?,?,?, 'coding', ?, 'x', '', '{}', ?, ?, ?, ?, ?)",
            (tid, "sess-" + tid, RT, RK, status, env_extra, skill, seq,
             _iso_ago(started_secs_ago),
             json.dumps(errors) if errors is not None else None))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'coding','running','A2A: → coding','')",
            (seq, RK, "a2a_event"))
        db.commit()


def _seed_messages(tid, specs):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, "
                "created_at) VALUES (?,?,?,?,?, 'x', ?)",
                (tid, i, typ, "bash" if typ == "tool_use" else "", "{}", _iso_ago(ago)))
        db.commit()


def _task_row(tid):
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT status, started_at, errors FROM agent_tasks WHERE id=?",
                         (tid,)).fetchone()


def _diag(raw, code):
    for e in json.loads(raw or "[]"):
        if isinstance(e, dict) and e.get("error_code") == code:
            return e
    return None


def _codes(raw):
    return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]



class TestClassifyProgress:
    def test_effective_progress_within_window(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 5000, threshold=600,
                                 last_activity_at=now - 100, last_tool_call_at=now - 100,
                                 last_effective_progress_at=now - 100)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_PROGRESS
        assert r["last_effective_progress_sec"] == 100

    def test_reasoning_idle_is_exempted_within_cap(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 5000, threshold=600,
                                 last_activity_at=now - 30, last_reasoning_at=now - 30,
                                 last_effective_progress_at=now - 700)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_REASONING_IDLE
        assert r["reasoning_active"] is True
        assert r["last_tool_call_sec"] is None
        assert r["reasoning_exemption_max_sec"] == 1800

    def test_reasoning_exhausted_past_cap_is_stalled(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 5000, threshold=600,
                                 last_activity_at=now - 30, last_reasoning_at=now - 30,
                                 last_effective_progress_at=now - 2000)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_REASONING_EXHAUSTED

    def test_stream_silent_when_nothing_streams(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 831, threshold=600,
                                 last_activity_at=now - 616, last_reasoning_at=now - 616)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_STREAM_SILENT
        assert r["last_tool_call_sec"] is None
        assert r["last_effective_progress_sec"] == 831

    def test_engine_heartbeat_without_progress(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 900, threshold=600,
                                 last_activity_at=now - 10, last_effective_progress_at=now - 900)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_ENGINE_IDLE

    def test_no_data_at_all(self):
        r = lv.classify_progress(now_epoch=1_000_000.0, since_epoch=None, threshold=600)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_NO_DATA
        assert r["last_effective_progress_sec"] is None

    def test_exemption_cap_env_override_and_floor(self, monkeypatch):
        monkeypatch.setenv("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS", "2400")
        assert lv.reasoning_exemption_max(600) == 2400
        monkeypatch.setenv("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS", "120")
        assert lv.reasoning_exemption_max(600) == 600

    def test_diagnostic_fields_are_stable(self):
        r = lv.classify_progress(now_epoch=1_000_000.0, since_epoch=999_000.0, threshold=600)
        d = lv.diagnostic_fields(r)
        assert set(d) == set(lv.DIAGNOSTIC_FIELD_NAMES)
        assert "silent_sec" not in d and "threshold" not in d and "reason" not in d



class TestProgressTimestamps:
    def test_four_timestamps_by_event_type(self):
        tid = "t_i5222_ts"
        _seed_messages(tid, [("text", 900), ("tool_use", 700), ("reasoning", 30)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        _now = time.time()

        def _age(key):
            return _now - ts[key]

        assert 25 <= _age("last_activity_at") <= 35
        assert 695 <= _age("last_tool_call_at") <= 705
        assert ts["last_tool_call_at"] == ts["last_effective_progress_at"]
        assert 25 <= _age("last_reasoning_at") <= 35

    def test_reasoning_never_counts_as_effective_progress(self):
        tid = "t_i5222_ts_reasoning"
        _seed_messages(tid, [("reasoning", 30), ("reasoning", 60)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        assert ts["last_reasoning_at"] is not None
        assert ts["last_effective_progress_at"] is None
        assert ts["last_tool_call_at"] is None

    def test_step_finish_is_activity_not_progress(self):
        tid = "t_i5222_ts_step"
        _seed_messages(tid, [("step_start", 40), ("step_finish", 20)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        assert ts["last_activity_at"] is not None
        assert ts["last_effective_progress_at"] is None

    def test_event_classification_single_source(self):
        assert lv.classify_event("tool_use") == "tool_call"
        assert lv.classify_event("tool_result") == "tool_call"
        assert lv.classify_event("text") == "progress"
        assert lv.classify_event("reasoning") == "reasoning"
        assert lv.classify_event("step_finish") == "activity"
        assert lv.classify_event("from-the-future") == "unknown"


class TestStreamActive:
    def test_window_boundaries(self):
        assert lv.stream_active(10) is True
        assert lv.stream_active(WINDOW - 1) is True
        assert lv.stream_active(WINDOW) is False
        assert lv.stream_active(None) is False
        assert lv.stream_active(150, window_seconds=200) is True



class TestSweepJudge:
    def test_original_no_activity_case_still_requeues(self):
        tid, seq = "t_i5222_stall", SEQ_BASE + 1
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1
        row = _task_row(tid)
        assert row[0] == "queued"
        diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert diag["threshold"] == npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC
        assert diag["progress_verdict"] == "stalled"
        assert diag["stall_kind"] == lv.STALL_STREAM_SILENT

    def test_continuous_reasoning_is_not_requeued(self):
        tid, seq = "t_i5222_reasoning_idle", SEQ_BASE + 2
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900), ("reasoning", 30), ("reasoning", 10)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        diag = _diag(row[2], "NO_PROGRESS_REASONING_IDLE")
        assert diag is not None
        assert diag["progress_verdict"] == "reasoning_idle"
        assert diag["last_effective_progress_sec"] >= 900
        assert diag["last_tool_call_sec"] is None
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        assert _codes(_task_row(tid)[2]).count("NO_PROGRESS_REASONING_IDLE") == 1

    def test_reasoning_beyond_exemption_is_held_not_requeued(self):
        tid, seq = "t_i5222_reasoning_exhausted", SEQ_BASE + 3
        _seed_task(tid, seq, started_secs_ago=2400)
        _seed_messages(tid, [("text", 2400), ("reasoning", 20)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        codes = _codes(row[2])
        assert "NO_PROGRESS_REQUEUE" not in codes
        assert "NO_PROGRESS_FAILED" not in codes
        diag = _diag(row[2], "NO_PROGRESS_REASONING_HELD")
        assert diag["stall_kind"] == lv.STALL_REASONING_EXHAUSTED
        assert diag["reasoning_exemption_max_sec"] == lv.reasoning_exemption_max(
            npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC)

    def test_tool_heartbeat_is_progress(self):
        tid, seq = "t_i5222_tool_heartbeat", SEQ_BASE + 4
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("tool_use", 120), ("tool_result", 60)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        assert _task_row(tid)[0] == "running"

    def test_disabled_switch_still_diagnostic_only(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_ENABLED", "0")
        tid, seq = "t_i5222_disabled", SEQ_BASE + 5
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900), ("reasoning", 10)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _task_row(tid)
        assert row[0] == "running"
        codes = _codes(row[2])
        assert "NO_PROGRESS_REQUEUE" not in codes
        assert "NO_PROGRESS_REASONING_IDLE" not in codes
        assert codes.count("NO_PROGRESS_DISABLED") == 1



class TestReplay151404:

    def test_replay_real_silence_still_detected_with_refined_diagnosis(self):
        tid, seq = "t_i5222_replay_silent", SEQ_BASE + 10
        _seed_task(tid, seq, started_secs_ago=831,
                   env_extra='{"RUNTIME_NO_PROGRESS_TIMEOUT": "600"}')
        _seed_messages(tid, [("reasoning", 616), ("reasoning", 618)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1
        row = _task_row(tid)
        assert row[0] == "queued"
        diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert diag["reason"] == "no_activity"
        assert diag["progress_verdict"] == "stalled"
        assert diag["stall_kind"] == lv.STALL_STREAM_SILENT
        assert diag["last_tool_call_sec"] is None
        assert abs(diag["last_reasoning_sec"] - 616) <= 5
        assert abs(diag["last_activity_sec"] - 616) <= 5
        assert diag["silent_sec"] >= 831

    def test_replay_at_new_default_window_is_held_not_requeued(self):
        tid, seq = "t_i5222_replay_silent_660", SEQ_BASE + 12
        _seed_task(tid, seq, started_secs_ago=831)
        _seed_messages(tid, [("reasoning", 616), ("reasoning", 618)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])
        diag = _diag(row[2], "NO_PROGRESS_REASONING_HELD") or _diag(row[2], "NO_PROGRESS_REASONING_IDLE")
        assert diag is not None
        assert diag["reasoning_exemption_max_sec"] == lv.reasoning_exemption_max(
            npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC)

    def test_replay_counterfactual_streaming_reasoning_not_requeued(self):
        tid, seq = "t_i5222_replay_reasoning", SEQ_BASE + 11
        _seed_task(tid, seq, started_secs_ago=831)
        _seed_messages(tid, [("reasoning", 616), ("reasoning", 5)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])
        assert "NO_PROGRESS_REASONING_IDLE" in _codes(row[2])



class TestEventSideSharesJudge:
    def _seed_pending(self, tid, seq, started_secs_ago, msg_specs):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
                "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
                "started_at) VALUES (?,?,?,?, 'issue', 'a2a_event', 'pending_self_report', "
                "'x', '', '{}', '{}', ?, 'issue', ?)",
                (tid, "sess-" + tid, RT, RK, seq, _iso_ago(started_secs_ago)))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result) VALUES (?,?,?,'issue','running','A2A: → issue','')",
                (seq, RK, "a2a_event"))
            db.commit()
        _seed_messages(tid, msg_specs)

    def test_reasoning_only_stream_is_live_within_exemption(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 20
        self._seed_pending("t_i5222_ev_reasoning", seq, 900, [("text", 900), ("reasoning", 20)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == {seq}

    def test_reasoning_beyond_exemption_is_not_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 21
        self._seed_pending("t_i5222_ev_exhausted", seq, 2400, [("text", 2400), ("reasoning", 20)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == set()

    def test_stale_stream_is_not_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 22
        self._seed_pending("t_i5222_ev_stale", seq, 900, [("text", 900), ("reasoning", 700)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == set()

    def test_recent_output_is_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 23
        self._seed_pending("t_i5222_ev_recent", seq, 900, [("text", 60), ("reasoning", 50)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == {seq}
    def test_heartbeat_only_stream_is_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 24
        self._seed_pending("t_i5222_ev_hbonly", seq, 900, [("text", 900), ("heartbeat", 30)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == {seq}




class TestProgressProbe:
    def test_probe_distinguishes_reasoning_idle_from_stream_silence(self, caplog):
        import logging
        t0 = 1_000_000.0
        probe = lv.ProgressProbe(label="[test]", window_seconds=600)
        probe.started_at = t0
        for i in range(0, 700, 50):
            probe.feed("reasoning", now=t0 + i)
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            snap = probe.check(now=t0 + 700)
        assert snap is not None
        assert snap["progress_verdict"] == lv.PROGRESS_VERDICT_REASONING_IDLE
        assert snap["last_tool_call_sec"] is None
        assert any("[progress][test]" in r.message for r in caplog.records)

        silent = lv.ProgressProbe(label="[test2]", window_seconds=600)
        silent.started_at = t0
        silent.feed("reasoning", now=t0 + 10)
        snap2 = silent.snapshot(now=t0 + 2000)
        assert snap2["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert snap2["stall_kind"] == lv.STALL_STREAM_SILENT

    def test_probe_tool_call_keeps_progress(self):
        t0 = 1_000_000.0
        probe = lv.ProgressProbe(label="[t]", window_seconds=600)
        probe.started_at = t0
        probe.feed("reasoning", now=t0 + 100)
        probe.feed("tool_use", now=t0 + 500)
        probe.feed("tool_finish", now=t0 + 520)
        snap = probe.snapshot(now=t0 + 600)
        assert snap["progress_verdict"] == lv.PROGRESS_VERDICT_PROGRESS
        assert snap["tool_calls"] == 2
        assert snap["last_tool_call_sec"] == 80

    def test_probe_never_raises_on_bad_event_type(self):
        probe = lv.ProgressProbe(label="[t]")
        probe.feed(None)
        probe.feed(object())
        assert probe.snapshot()["progress_verdict"] in (
            lv.PROGRESS_VERDICT_PROGRESS, lv.PROGRESS_VERDICT_STALLED,
            lv.PROGRESS_VERDICT_REASONING_IDLE)

    def test_heartbeat_is_activity_not_progress(self):
        lv2 = lv
        assert lv2.classify_event("heartbeat") == "activity"
        assert "heartbeat" not in lv2.EFFECTIVE_PROGRESS_EVENT_TYPES
        probe = lv2.ProgressProbe(label="t")
        probe.started_at = 100.0
        probe.feed("heartbeat", now=770.0)
        snap = probe.snapshot(now=800.0)
        assert snap["progress_verdict"] == "stalled"
        assert snap["stall_kind"] == lv2.STALL_ENGINE_IDLE
        probe2 = lv2.ProgressProbe(label="t")
        probe2.started_at = 100.0
        probe2.feed("heartbeat", now=100.0)
        snap2 = probe2.snapshot(now=800.0)
        assert snap2["stall_kind"] == lv2.STALL_STREAM_SILENT


class TestEventSideHeartbeatWindowSource:

    def test_default_window_is_90s(self):
        from src.domains.runtime.engine.timeout_policy import (
            DEFAULT_SILENT_WINDOW_SECONDS, derive_heartbeat_interval, derive_stale_window)
        iv = derive_heartbeat_interval(DEFAULT_SILENT_WINDOW_SECONDS, None)
        assert derive_stale_window(iv) == 90.0

    def test_env_interval_scales_event_side_window(self, monkeypatch):
        from src.domains.runtime.engine import cleanup as _cleanup_mod
        from src.domains.runtime.engine import timeout_policy as tp
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "120")
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 25
        with db_lock:
            c = db.cursor()
            tid = "t_i5222_ev_hbenv"
            c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
                "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
                "started_at) VALUES (?,?,?,?, 'issue','a2a_event','pending_self_report',"
                "'x','','{}','{}',?,'issue',?)",
                (tid, "sess-" + tid, RT, RK, seq, _iso_ago(900)))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result) VALUES (?,?,?,'issue','running','A2A: → issue','')",
                (seq, RK, "a2a_event"))
            for i, (typ, ago) in enumerate([("text", 900), ("heartbeat", 150)], 1):
                c.execute(
                    "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, "
                    "created_at) VALUES (?,?,?, '', '{}','x',?)", (tid, i, typ, _iso_ago(ago)))
            db.commit()
        try:
            with db_lock:
                live = _pending_self_report_live_seqs(db.cursor(), [seq])
            _win = tp.derive_stale_window(tp.derive_heartbeat_interval(600.0, "120"))
            assert _win == 180.0
            assert live == {seq}, (
                "事件侧 stale 窗未随 env 缩放（90s 写死）→ 心跳 150s 前的存活任务被误回收")
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
                c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
                c.execute("DELETE FROM events WHERE seq=?", (seq,))
                db.commit()

    def test_explicit_stale_env_overrides_derivation(self, monkeypatch):
        from src.domains.runtime.engine import timeout_policy as tp
        monkeypatch.setenv("RUNTIME_STALE_WINDOW", "300")
        p = tp.resolve_policy(env=None)
        assert p["stale_window"] == 300.0
