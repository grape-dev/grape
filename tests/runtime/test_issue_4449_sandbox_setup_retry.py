import json
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import sandbox_setup_retry as ssr

TID = "t_4449_setup"
REPO = "gitcode:grape-dev/grape"
PROVIDER = "test-platform"


class _FakeTimer:

    fired = []

    def __init__(self, delay, fn, args=None, kwargs=None):
        self.delay, self.fn, self.args = delay, fn, args or ()
        self.daemon = False

    def start(self):
        _FakeTimer.fired.append((self.delay, self.fn, self.args))

    def cancel(self):
        pass


@pytest.fixture(autouse=True)
def _fixture(monkeypatch):
    monkeypatch.setattr(ssr.threading, "Timer", _FakeTimer)
    monkeypatch.delenv("SANDBOX_SETUP_RETRY_BACKOFFS", raising=False)
    _FakeTimer.fired.clear()
    _clean()
    yield
    _clean()
    _FakeTimer.fired.clear()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM task_messages WHERE task_id=?", (TID,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()


def _seed_task(status="running", errors=None, event_seq=None, repo_key=REPO):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at, "
            "created_at) "
            "VALUES (?,?,0,?, 'qa', 'a2a_event', ?, 'x', '', '{}', '{}', '#4442', 0, "
            "1, 1, 'partial', ?, ?, NULL, '2020-01-01T00:00:00+00:00', "
            "'2020-01-01T00:00:00+00:00')",
            (TID, "sess-4449", repo_key, status, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, stream_ended, self_reported, exit_code, result_text, "
            "errors, created_at FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _task_errors():
    row = _task_row()
    if row and row[6]:
        try:
            return json.loads(row[6])
        except Exception:
            return []
    return []


def _stats_entry():
    for e in _task_errors():
        if isinstance(e, dict) and e.get("error_code") == ssr.STATS_CODE:
            return e
    return None



@pytest.mark.parametrize("text,reason,retryable", [
    ("sandbox setup failed: CubeMaster returned error code 130597: no more resource",
     ssr.REASON_NO_MORE_RESOURCE, True),
    ("CubeMaster error 130597", ssr.REASON_NO_MORE_RESOURCE, True),
    ("resource exhausted on provider", ssr.REASON_NO_MORE_RESOURCE, True),
    ("quota exceeded for tenant", ssr.REASON_QUOTA_EXCEEDED, True),
    ("insufficient quota", ssr.REASON_QUOTA_EXCEEDED, True),
    ("template tpl-qa not found", ssr.REASON_PROVIDER_TEMPLATE, True),
    ("no such template: x", ssr.REASON_PROVIDER_TEMPLATE, True),
    ("template provider template unavailable: pid=x", ssr.REASON_PROVIDER_TEMPLATE, True),
    ("invalid api key for provider", ssr.REASON_USER_CONFIG, False),
    ("401 unauthorized", ssr.REASON_USER_CONFIG, False),
    ("boom: unknown failure", ssr.REASON_OTHER, False),
    ("", ssr.REASON_OTHER, False),
])
def test_classify_setup_error(text, reason, retryable):
    cls = ssr.classify_setup_error(RuntimeError(text))
    assert cls["reason"] == reason
    assert cls["retryable"] is retryable


def test_provider_template_wins_over_capacity_words():
    cls = ssr.classify_setup_error("template not found: resource pool unknown")
    assert cls["reason"] == ssr.REASON_PROVIDER_TEMPLATE
    assert cls["reason"] not in ssr.RETRYABLE_REASONS



def test_format_and_parse_roundtrip():
    text = ssr.format_setup_error(RuntimeError("CubeMaster 130597: no more resource"),
                                  ssr.REASON_NO_MORE_RESOURCE)
    assert text.startswith("sandbox setup failed:")
    assert ssr.parse_setup_reason(text) == ssr.REASON_NO_MORE_RESOURCE
    assert ssr.is_retry_exhausted_error(text) is False
    exh = ssr.format_setup_error("x", ssr.REASON_NO_MORE_RESOURCE, retry_exhausted=True)
    assert ssr.is_retry_exhausted_error(exh) is True


def test_parse_setup_reason_ignores_non_setup_errors():
    assert ssr.parse_setup_reason("engine exit_code=1 errors: boom") == ""
    assert ssr.parse_setup_reason("") == ""



def test_default_backoffs_5_15_45():
    assert ssr.retry_backoffs() == [5, 15, 45]
    assert ssr.max_retries() == 3
    assert [ssr.backoff_for(i) for i in (1, 2, 3, 4)] == [5, 15, 45, 45]


def test_backoffs_env_override(monkeypatch):
    monkeypatch.setenv("SANDBOX_SETUP_RETRY_BACKOFFS", "1,2")
    assert ssr.retry_backoffs() == [1, 2]
    assert ssr.max_retries() == 2
    monkeypatch.setenv("SANDBOX_SETUP_RETRY_BACKOFFS", "garbage")
    assert ssr.retry_backoffs() == [5, 15, 45]



def test_fail_task_capacity_error_schedules_retry():
    _seed_task()
    svc.fail_task(TID, "sandbox setup failed: CubeMaster returned error code 130597: "
                       "no more resource [reason=no_more_resource]", exit_code=-1)
    row = _task_row()
    assert row[0] == "running"
    assert row[4] is None
    assert _FakeTimer.fired and _FakeTimer.fired[0][0] == 5
    st = _stats_entry()
    assert st and st["reason"] == ssr.REASON_NO_MORE_RESOURCE
    assert st["failed_count"] == 1 and st["retry_count"] == 1


def _set_stats_retry_count(n):
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE agent_tasks SET errors=? WHERE id=?",
            (json.dumps([{
                "error_code": ssr.STATS_CODE, "reason": ssr.REASON_NO_MORE_RESOURCE,
                "provider": PROVIDER, "retryable": True, "failed_count": n, "retry_count": n,
                "exhausted_count": 0,
                "first_seen_at": "2020-01-01T00:00:00+00:00",
                "last_seen_at": "2020-01-01T00:00:00+00:00",
            }]), TID))
        c.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (TID,))
        db.commit()


def test_fail_task_backoff_ladder_5_15_45():
    for retries_done, expected in ((0, 5), (1, 15), (2, 45)):
        _FakeTimer.fired.clear()
        _clean()
        _seed_task()
        if retries_done:
            _set_stats_retry_count(retries_done)
        svc.fail_task(TID, "sandbox setup failed: no more resource [reason=no_more_resource]")
        assert _FakeTimer.fired, f"retries_done={retries_done} 未安排重试"
        assert _FakeTimer.fired[0][0] == expected


def test_fail_task_non_retryable_goes_failed_with_reason():
    _seed_task()
    svc.fail_task(TID, "sandbox setup failed: api_key invalid "
                       "[reason=user_config]", exit_code=-1)
    row = _task_row()
    assert row[0] == "failed"
    assert not _FakeTimer.fired
    st = _stats_entry()
    assert st and st["reason"] == ssr.REASON_USER_CONFIG and st["retry_count"] == 0


def test_fail_task_non_setup_error_untouched():
    _seed_task()
    svc.fail_task(TID, "engine exit_code=1, errors: boom", exit_code=1)
    assert _task_row()[0] == "failed"
    assert _stats_entry() is None and not _FakeTimer.fired



def test_retry_exhausted_writes_record_and_summary(caplog):
    _seed_task(errors=[{
        "error_code": ssr.STATS_CODE, "reason": ssr.REASON_NO_MORE_RESOURCE,
        "provider": PROVIDER, "retryable": True, "failed_count": 3, "retry_count": 3,
        "exhausted_count": 0, "first_seen_at": "2020-01-01T00:00:00+00:00",
        "last_seen_at": "2020-01-01T00:00:00+00:00",
    }])
    svc.fail_task(TID, "sandbox setup failed: no more resource [retry_exhausted] "
                       "[reason=no_more_resource]", exit_code=-1)
    row = _task_row()
    assert row[0] == "failed"
    assert not _FakeTimer.fired
    codes = [e.get("error_code") for e in _task_errors() if isinstance(e, dict)]
    assert ssr.EXHAUSTED_CODE in codes
    summary = ssr.exhausted_summary(TID)
    assert "retry_exhausted" in summary and ssr.REASON_NO_MORE_RESOURCE in summary
    assert row[5] and "retry_exhausted" in row[5]


def test_handle_task_failure_returns_states():
    _seed_task()
    assert ssr.handle_task_failure(TID, {"status": "running"}, "boom") is None
    assert ssr.handle_task_failure(
        TID, {"status": "running"},
        "sandbox setup failed: credential missing [reason=user_config]") == "classified"
    assert ssr.handle_task_failure(
        TID, {"status": "running"},
        "sandbox setup failed: no more resource [reason=no_more_resource]") == "scheduled"



def test_requeue_for_retry_resets_and_event_pending():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "a2a_event", title="issue4449")
    _seed_task(event_seq=seq)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        c.execute("UPDATE agent_tasks SET attempts=2 WHERE id=?", (TID,))
        db.commit()
    ssr._requeue_for_retry(TID, ssr.REASON_NO_MORE_RESOURCE, 1)
    row = _task_row()
    assert row[0] == "queued"
    assert row[2] == 0 and row[3] == 0
    assert row[4] is None and row[5] == ""
    assert row[1] == 2
    assert row[7] > "2020-01-01"
    with db_lock:
        ev = db.cursor().execute("SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()
    assert ev and ev[0] == "pending" and "自动重试" in (ev[1] or "")


def test_requeue_for_retry_skips_terminal_task():
    _seed_task(status="cancelled")
    ssr._requeue_for_retry(TID, ssr.REASON_NO_MORE_RESOURCE, 1)
    assert _task_row()[0] == "cancelled"



def test_requeue_task_force_bypasses_activity_guard():
    _seed_task()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, created_at) "
            "VALUES (?, 1, 'log', '', 'claim', '', '', "
            "strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))", (TID,))
        db.commit()
    assert svc.requeue_task(TID) is False
    assert _task_row()[0] == "running"
    assert svc.requeue_task(TID, force=True) is True
    row = _task_row()
    assert row[0] == "queued" and row[7] > "2020-01-01"


def test_requeue_task_force_run_token_guard():
    _seed_task(event_seq=None)
    gen = "2020-01-01T00:00:00+00:00"
    assert svc.requeue_task(TID, force=True, expect_started_at="2026-11-26T12:00:00+00:00") is False
    assert _task_row()[0] == "running"
    assert svc.requeue_task(TID, force=True, expect_started_at=gen) is True
    assert _task_row()[0] == "queued"



def test_alerts_sandbox_setup_metrics_by_reason_provider():
    from src.domains.runtime import public as rt_public
    _seed_task(errors=[{
        "error_code": ssr.STATS_CODE, "reason": ssr.REASON_NO_MORE_RESOURCE,
        "provider": PROVIDER, "failed_count": 2, "retry_count": 1, "exhausted_count": 1,
        "last_seen_at": "2099-01-01T00:00:00+00:00",
    }])
    rows = rt_public.alerts_sandbox_setup_metrics("2000-01-01T00:00:00+00:00")
    hit = [r for r in rows if r[0] == REPO]
    assert hit and hit[0][1] == ssr.REASON_NO_MORE_RESOURCE and hit[0][2] == PROVIDER
    assert hit[0][3:] == (2, 1, 1)


def test_alerts_sandbox_setup_metrics_window_excludes_old():
    from src.domains.runtime import public as rt_public
    _seed_task(errors=[{
        "error_code": ssr.STATS_CODE, "reason": ssr.REASON_NO_MORE_RESOURCE,
        "provider": PROVIDER, "failed_count": 9, "retry_count": 0, "exhausted_count": 0,
        "last_seen_at": "2020-01-01T00:00:00+00:00",
    }])
    assert [r for r in rt_public.alerts_sandbox_setup_metrics(
        "2099-01-01T00:00:00+00:00") if r[0] == REPO] == []


def test_seed_rule_sandbox_setup_failed_threshold_2_and_triggers():
    from src.domains.insight.observability import alerts as obs_alerts
    rule = next(r for r in obs_alerts.SEED_RULES if r["name"] == "sandbox_setup_failed")
    assert rule["metric"] == "sandbox_setup_failed"
    assert rule["threshold"] == 2 and rule["window_sec"] == 300
    assert rule["comparator"] == "gte"
    _cmp = obs_alerts._COMPARATORS[rule["comparator"]]
    assert _cmp(1, rule["threshold"]) is False
    assert _cmp(2, rule["threshold"]) is True
    exh = next(r for r in obs_alerts.SEED_RULES
               if r["name"] == "sandbox_setup_retry_exhausted")
    assert exh["metric"] == "sandbox_setup_retry_exhausted"



def test_duplicate_setup_failure_reports_schedule_single_retry():
    _seed_task()
    err = ("sandbox setup failed: CubeMaster returned error code 130597: "
           "no more resource [reason=no_more_resource]")
    svc.fail_task(TID, err, exit_code=-1)
    svc.fail_task(TID, err, exit_code=-1)
    svc.fail_task(TID, err, exit_code=-1)
    assert len(_FakeTimer.fired) == 1, f"重复上报排了多个 Timer: {_FakeTimer.fired}"
    row = _task_row()
    assert row[0] == "running" and row[4] is None
    st = _stats_entry()
    assert st["retry_count"] == 1 and st["failed_count"] == 3
    assert st["retry_pending"] is True and st["retry_gen"] == "2020-01-01T00:00:00+00:00"


def test_requeue_for_retry_generation_guard_skips_reclaimed_attempt():
    _seed_task()
    svc.fail_task(TID, "sandbox setup failed: no more resource [reason=no_more_resource]")
    assert len(_FakeTimer.fired) == 1
    _delay, _fn, _args = _FakeTimer.fired[0]
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='running', started_at=? WHERE id=?",
                  ("2026-11-26T12:00:00+00:00", TID))
        db.commit()
    _fn(*_args)
    assert _task_row()[0] == "running"


def test_requeue_for_retry_same_generation_requeues_and_releases_reservation():
    _seed_task()
    err = "sandbox setup failed: no more resource [reason=no_more_resource]"
    svc.fail_task(TID, err)
    _delay, _fn, _args = _FakeTimer.fired[0]
    _fn(*_args)
    assert _task_row()[0] == "queued"
    st = _stats_entry()
    assert st["retry_pending"] is False and st["retry_pending_until"] == ""
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='running', started_at=? WHERE id=?",
                  ("2026-11-26T12:00:00+00:00", TID))
        db.commit()
    svc.fail_task(TID, err)
    assert len(_FakeTimer.fired) == 2 and _FakeTimer.fired[1][0] == 15
    assert _stats_entry()["retry_count"] == 2


def test_requeue_for_retry_accepts_dispatched_status():
    _seed_task(status="dispatched")
    ssr._requeue_for_retry(TID, ssr.REASON_NO_MORE_RESOURCE, 1,
                           "2020-01-01T00:00:00+00:00")
    assert _task_row()[0] == "queued"



@pytest.mark.parametrize("active,max_sandboxes,expect", [
    (10, 10, True),
    (11, 10, True),
    (9, 10, False),
    (3, 0, False),
    (10, 0, True),
    (10, None, True),
    ("garbage", 10, False),
])
def test_precheck_should_queue(active, max_sandboxes, expect):
    assert ssr.precheck_should_queue(active, max_sandboxes) is expect


def test_precheck_effective_max_fallback():
    assert ssr.precheck_effective_max(0) == ssr.PRECHECK_DEFAULT_MAX
    assert ssr.precheck_effective_max(None) == ssr.PRECHECK_DEFAULT_MAX
    assert ssr.precheck_effective_max("bad") == ssr.PRECHECK_DEFAULT_MAX
    assert ssr.precheck_effective_max(4) == 4


def test_precheck_default_max_env_overridable(monkeypatch):
    import importlib
    import src.domains.runtime.engine.sandbox_setup_retry as _m
    monkeypatch.delenv("SANDBOX_PRECHECK_DEFAULT_MAX", raising=False)
    assert _m.PRECHECK_DEFAULT_MAX == 10, "临时默认应为 10"
    monkeypatch.setenv("SANDBOX_PRECHECK_DEFAULT_MAX", "3")
    _m2 = importlib.reload(_m)
    assert _m2.PRECHECK_DEFAULT_MAX == 3, "env 应可覆盖临时默认"
    monkeypatch.setenv("SANDBOX_PRECHECK_DEFAULT_MAX", "bad")
    _m3 = importlib.reload(_m)
    assert _m3.PRECHECK_DEFAULT_MAX == 10, "脏值应回落默认 10"
    importlib.reload(_m)


def test_cloud_worker_precheck_uses_helper_and_honest_log():
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw
    cw_src = inspect.getsource(cw._cloud_execute_task)
    assert "precheck_should_queue(" in cw_src
    assert "precheck_effective_max(" in cw_src
    assert "reporting failure instead of hanging" not in cw_src
    assert "continue fail-open" in cw_src



def test_engine_probe_retry_stays_separate_from_setup_backoff():
    from src.domains.runtime.engine import cloud_worker as cw
    assert ssr.DEFAULT_BACKOFFS == (5, 15, 45)
    calls = []
    sleeps = []

    def attempt():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("130597 resource busy")
        return ["engine"]

    assert cw.run_probe_attempts(
        attempt, max_attempts=3, backoffs=[0.5], sleep_fn=sleeps.append
    ) == ["engine"]
    assert calls == [1, 1]
    assert sleeps == [0.5]


def test_cloud_worker_and_agent_wire_skip_terminal():
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw
    from src.domains.runtime.engine import agent as ag
    cw_src = inspect.getsource(cw._cloud_execute_task)
    assert "sandbox_setup_failed" in cw_src and "classify_setup_error" in cw_src
    assert "_skip_terminal" in cw_src and "requeue(tid, force=True," in cw_src
    assert "run_token=str(task.get(\"started_at\") or \"\")" in cw_src
    ag_src = inspect.getsource(ag)
    assert 'if _result.get("_skip_terminal"):' in ag_src