import json
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.agents.executor import (
    ENGINE_ANOMALY_ERROR_CODE,
    ENGINE_FAILURE_ACTION_FAIL_FAST,
    ENGINE_FAILURE_ACTION_REDISPATCH,
    ENGINE_FAILURE_ACTION_RETRY_ONCE,
    ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
    ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
    ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
    classify_engine_failure,
)
from src.domains.runtime.agents.failure_info import (
    build_failure_info,
    engine_failure_category,
    engine_failure_secondary,
    failure_info_for_exit,
    parse_failure_info,
)
from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _restore_event_columns_cache():
    from src.domains.runtime import event_store
    previous = event_store._EVENTS_COLUMNS_CACHE
    yield
    event_store._EVENTS_COLUMNS_CACHE = previous


class _FakePipe:
    def __init__(self, data=b""):
        self._data = data

    def readline(self, chunk=b""):
        if self._data:
            line, self._data = self._data.split(b"\n", 1)
            return line + b"\n"
        return b""

    def read(self, *a, **k):
        return self._data

    def close(self):
        pass


def _make_popen(calls):
    class FakePopen:
        call_count = 0
        engine_calls = 0

        def __init__(self, *args, **kwargs):
            self.__class__.call_count += 1
            cmd = args[0] if args else kwargs.get("args") or []
            is_engine = (isinstance(cmd, list) and cmd
                         and str(cmd[0]) == "/usr/bin/opencode")
            if is_engine:
                idx = self.__class__.engine_calls
                self.__class__.engine_calls += 1
                spec = calls[min(idx, len(calls) - 1)]
            else:
                idx = self.__class__.call_count - 1
                spec = {"returncode": 0, "stdout": "", "stderr": ""}
            self.returncode = spec.get("returncode", 0)
            self._stdout = spec.get("stdout", "")
            self._stderr = spec.get("stderr", "")
            self.pid = 800000 + idx
            self.__class__.last_args = args

        @property
        def stdout(self):
            return _FakePipe(self._stdout.encode("utf-8"))

        @property
        def stderr(self):
            return _FakePipe(self._stderr.encode("utf-8"))

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def terminate(self):
            pass

        def kill(self):
            pass

    FakePopen.call_count = 0
    FakePopen.engine_calls = 0
    return FakePopen


def _stream(calls, *, session_id="", backend_name="opencode"):
    from unittest.mock import patch
    from src.domains.runtime.engine import stream_runtime

    FakePopen = _make_popen(calls)
    with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
         patch("src.domains.runtime.engine.os_adapter.find_cli",
               return_value="/usr/bin/opencode"):
        events = list(stream_runtime("p", os.getcwd(), session_id=session_id,
                                     backend_name=backend_name))
    done = [d for et, d in events if et == "done"][0]
    return done, FakePopen.engine_calls


def _anomaly_records(done):
    return [e for e in (done.get("diagnostics") or [])
            if isinstance(e, dict)
            and e.get("error_code") == ENGINE_ANOMALY_ERROR_CODE]


TOOL_EVENT = '{"type":"tool_use","part":{"tool":"git","state":{"input":{}}}}\n'
TEXT_EVENT = '{"type":"text","part":{"type":"text","text":"PARTIAL"}}\n'


def test_rc1_empty_stderr_records_engine_crash_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES", "1024")
    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS", "0.5")
    done, calls = _stream([
        {"returncode": 1, "stdout": "", "stderr": ""},
    ])
    assert calls == 1
    records = _anomaly_records(done)
    assert records, done.get("diagnostics")
    rec = records[-1]
    assert rec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    assert rec["engine_failure_action"] == ENGINE_FAILURE_ACTION_REDISPATCH
    assert rec["exit_code"] == 1
    assert rec.get("stderr_tail") == ""
    assert "stdout_tail" in rec
    probe = rec.get("state_db_probe")
    assert isinstance(probe, dict) and "db_exists" in probe

    info = failure_info_for_exit(
        [rec], "opencode exited rc=1", 1, error_frames=[rec])
    sec = info.get("secondary") or {}
    assert sec.get("exit_code") == 1
    assert sec.get("engine_failure_category") == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    assert sec.get("engine_failure_action") == ENGINE_FAILURE_ACTION_REDISPATCH
    assert "stderr_tail" in sec and "stdout_tail" in sec
    assert "signal" in sec
    assert isinstance(sec.get("state_db_probe"), dict)


def test_rc1_empty_stderr_with_bad_state_db_records_probe_and_recent_tool(
        tmp_path, monkeypatch):
    data = tmp_path / "data"
    db_dir = data / "opencode"
    db_dir.mkdir(parents=True)
    (db_dir / "opencode.db").write_bytes(b"not a sqlite database file")
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES", "1024")
    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS", "0.5")

    done, calls = _stream([
        {"returncode": 1, "stdout": TOOL_EVENT, "stderr": ""},
    ])
    assert calls == 1
    rec = _anomaly_records(done)[-1]
    assert rec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    probe = rec.get("state_db_probe") or {}
    assert probe.get("db_exists") is True
    assert str(probe.get("integrity") or "").startswith("error:")
    recent = rec.get("recent_tool_call") or {}
    assert recent.get("tool") == "git"

    info = failure_info_for_exit(
        [rec], "opencode exited rc=1", 1, error_frames=[rec])
    sec = info.get("secondary") or {}
    assert sec["state_db_probe"]["db_exists"] is True
    assert sec["recent_tool_call"]["tool"] == "git"


def test_abrupt_retry_still_failed_preserves_first_attempt():
    done, calls = _stream([
        {"returncode": 1, "stdout": TEXT_EVENT, "stderr": ""},
        {"returncode": 1, "stdout": TEXT_EVENT, "stderr": ""},
    ])
    assert calls == 2
    records = _anomaly_records(done)
    retry = [r for r in records if r.get("retry_attempt") == 1]
    assert retry, records
    rec = retry[-1]
    assert rec["retry_outcome"] == "still_failed"
    assert rec["exit_code"] == 1
    assert rec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
    assert rec["engine_failure_action"] == ENGINE_FAILURE_ACTION_RETRY_ONCE

    info = failure_info_for_exit(
        [rec], "auto-retry after abrupt exit still_failed", 1,
        error_frames=[rec])
    sec = info.get("secondary") or {}
    assert sec.get("retry_outcome") == "still_failed"
    assert sec.get("exit_code") == 1
    first = sec.get("first_attempt") or {}
    assert first.get("exit_code") == 1
    assert first.get("engine_failure_category") == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY


def test_prompt_param_error_fails_fast_without_retry():
    done, calls = _stream([
        {"returncode": 2, "stdout": "",
         "stderr": "error: unknown option '--bad-flag'\n"},
    ])
    assert calls == 1
    records = _anomaly_records(done)
    assert records, done.get("diagnostics")
    rec = records[-1]
    assert rec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR
    assert rec["engine_failure_action"] == ENGINE_FAILURE_ACTION_FAIL_FAST

    info = failure_info_for_exit(
        [rec], "opencode exited rc=2", 2, error_frames=[rec])
    sec = info.get("secondary") or {}
    assert sec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR
    assert "unknown option" in sec.get("stderr_tail", "")


def test_classify_engine_failure_three_categories():
    crash = classify_engine_failure(
        exit_code=1, stderr="", errors="", parsed_count=0)
    assert crash["category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    assert crash["action"] == ENGINE_FAILURE_ACTION_REDISPATCH

    truncated = classify_engine_failure(
        exit_code=1, stderr="", errors="",
        parsed_count=1, text_count=1)
    assert truncated["category"] == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
    assert truncated["action"] == ENGINE_FAILURE_ACTION_RETRY_ONCE

    empty = classify_engine_failure(
        exit_code=0, stderr="", errors="", parsed_count=0, text_count=0)
    assert empty["category"] == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
    assert empty["action"] == ENGINE_FAILURE_ACTION_RETRY_ONCE

    param = classify_engine_failure(
        exit_code=2, stderr="error: unknown option '--x'", errors="")
    assert param["category"] == ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR
    assert param["action"] == ENGINE_FAILURE_ACTION_FAIL_FAST

    segv = classify_engine_failure(
        exit_code=-11, stderr="", errors="", signal_name="SIGSEGV")
    assert segv["category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    killed = classify_engine_failure(
        exit_code=-9, stderr="", errors="", signal_name="SIGKILL")
    assert killed["category"] == ""


def test_classify_engine_failure_structured_facts_beat_incidental_text():
    incidental_param = classify_engine_failure(
        exit_code=1, stderr="usage: foo\nerror: unknown option '--x'",
        parsed_count=1, text_count=1)
    assert incidental_param["category"] not in (
        ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
        ENGINE_FAILURE_CATEGORY_ENGINE_CRASH)

    incidental_crash = classify_engine_failure(
        exit_code=1, stderr="corrupted data\nTraceback (most recent call last)",
        parsed_count=1, text_count=1)
    assert incidental_crash["category"] != ENGINE_FAILURE_CATEGORY_ENGINE_CRASH

    no_param_text = classify_engine_failure(exit_code=2, stderr="boom")
    assert no_param_text["category"] != ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR

    param_after_output = classify_engine_failure(
        exit_code=2, stderr="usage: foo", parsed_count=1, text_count=1)
    assert param_after_output["category"] != ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR

    probe_env_error = classify_engine_failure(
        exit_code=1, stderr="", parsed_count=1, text_count=1,
        state_db_probe={"db_exists": True,
                        "probe_error": "unavailable: OperationalError: locked"})
    assert probe_env_error["category"] == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY

    probe_corrupt = classify_engine_failure(
        exit_code=1, stderr="", parsed_count=0, text_count=0,
        state_db_probe={"db_exists": True, "integrity": "error: corrupt"})
    assert probe_corrupt["category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH


def test_probe_env_error_does_not_mark_db_corrupt(tmp_path, monkeypatch):
    import sqlite3
    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine import opencode_state_maintenance as oc

    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES", "1024")

    db_path = tmp_path / "opencode.db"
    db_path.write_bytes(b"placeholder")
    monkeypatch.setattr(oc, "opencode_db_path", lambda: str(db_path))
    monkeypatch.setattr(oc, "backup_dir_default", lambda: str(tmp_path / "bk"))
    def _locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(sqlite3, "connect", _locked)
    probe = executor._probe_opencode_state_db()
    assert probe.get("probe_error", "").startswith("unavailable:")
    assert not str(probe.get("integrity") or "").startswith("error")
    assert probe["db_exists"] is True


def test_engine_failure_secondary_first_attempt_uses_earliest_record():
    first = _engine_crash_record(ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
                                 ENGINE_FAILURE_ACTION_RETRY_ONCE)
    first["exit_code"] = 7
    first["stderr_tail"] = "first"
    second = _engine_crash_record()
    second["exit_code"] = 9
    second["stderr_tail"] = "second"
    second["retry_attempt"] = 2
    sec = engine_failure_secondary(errors=[first, second])
    assert sec["exit_code"] == 9
    assert sec["stderr_tail"] == "second"
    first_attempt = sec.get("first_attempt") or {}
    assert first_attempt["exit_code"] == 7
    assert first_attempt["stderr_tail"] == "first"


def test_engine_failure_category_single_source_mixed_records(monkeypatch):
    from src.domains.runtime.engine import backend_failover, service

    crash = _engine_crash_record()
    no_cat = _engine_crash_record("", "")
    no_cat["exit_code"] = 5
    mixed = [crash, no_cat]
    assert engine_failure_category(mixed) == ""
    info = failure_info_for_exit(mixed, "opencode exited rc=5", 5,
                                 error_frames=mixed)
    assert (info.get("secondary") or {}).get("engine_failure_category") is None
    merged = service._merge_engine_anomaly_summary({}, mixed)
    assert merged.get("exit_code") == 5
    cid = _insert_credential()
    bad = _insert_runtime(cid, "opencode-cred0")
    try:
        tid = _insert_task(bad)
        task = service.get_task(tid)
        out = backend_failover.handle_task_failure(
            tid, task, "engine exit_code=5", 5, task_errors=mixed)
        assert out == "not_backend"
    finally:
        _cleanup_runtime(cid)

    crash_first = _engine_crash_record()
    crash_first["exit_code"] = 6
    reversed_mixed = [no_cat, crash_first]
    assert engine_failure_category(reversed_mixed) == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    info2 = failure_info_for_exit(reversed_mixed, "opencode exited rc=6", 6,
                                  error_frames=reversed_mixed)
    assert (info2.get("secondary") or {}).get("engine_failure_category") \
        == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    merged2 = service._merge_engine_anomaly_summary({}, reversed_mixed)
    assert merged2.get("exit_code") == 6


def test_sigkill_record_keeps_signal_without_crash_failover(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    done, calls = _stream([
        {"returncode": -9, "stdout": "", "stderr": ""},
    ])
    assert calls == 1
    rec = _anomaly_records(done)[-1]
    assert rec["signal"] == "SIGKILL"
    assert rec["exit_code"] == -9
    assert rec.get("engine_failure_category") != ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    info = failure_info_for_exit(
        [rec], "engine exit_code=-9", -9, error_frames=[rec])
    sec = info.get("secondary") or {}
    assert sec.get("signal") == "SIGKILL"


def test_failure_info_secondary_sanitized_and_roundtripped():
    long_text = "x" * 5000
    info = build_failure_info(
        error_type="ProcessExitError", phase="execution",
        message="opencode exited rc=1",
        secondary={
            "engine_failure_category": ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
            "engine_failure_action": ENGINE_FAILURE_ACTION_REDISPATCH,
            "exit_code": 1,
            "signal": "SIGSEGV",
            "stderr_tail": long_text,
            "stdout_tail": long_text,
            "unknown_key": "drop",
            "state_db_probe": {"db_exists": True, "integrity": "error: corrupt",
                               "unexpected": "x"},
            "recent_tool_call": {"tool": "git", "input": long_text},
            "retry_outcome": "still_failed",
            "first_attempt": {
                "exit_code": 1,
                "engine_failure_category": ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
                "stderr_tail": long_text,
                "unknown": 1,
            },
        })
    sec = info.get("secondary") or {}
    assert sec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    assert "unknown_key" not in sec
    assert len(sec["stderr_tail"]) <= 800
    assert len(sec["stdout_tail"]) <= 800
    assert "unexpected" not in sec["state_db_probe"]
    assert len(sec["recent_tool_call"]["input"]) <= 300
    assert len(sec["first_attempt"]["stderr_tail"]) <= 800
    assert "unknown" not in sec["first_attempt"]

    parsed = parse_failure_info(json.dumps(info))
    assert parsed["secondary"]["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
    assert parsed["secondary"]["first_attempt"]["exit_code"] == 1


def _engine_crash_record(category=ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
                         action=ENGINE_FAILURE_ACTION_REDISPATCH):
    return {
        "error_code": ENGINE_ANOMALY_ERROR_CODE,
        "message": "opencode exited rc=1 with empty stderr (no engine last words)",
        "synthetic": True,
        "engine": "opencode",
        "exit_code": 1,
        "parsed_count": 0,
        "text_count": 0,
        "tool_count": 0,
        "engine_failure_category": category,
        "engine_failure_action": action,
        "stderr_tail": "",
        "stdout_tail": "",
        "state_db_probe": {"db_exists": False},
        "signal": "",
    }


def _insert_credential():
    name = f"cred-8330-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at) "
            "VALUES (?, ?, ?, 'global', '', 'active', ?)",
            (f"h_{name}", name, f"dev-{name}",
             datetime.now(timezone.utc).isoformat()))
        cid = c.lastrowid
        db.commit()
    return cid


def _insert_runtime(cid, name, healthy=1, probe_status="ok",
                    backend_status="available"):
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, "
            "scope, last_seen_at, probe_status, worker_version, backend_status) "
            "VALUES (?, ?, 'online', ?, 1, 'global', ?, ?, 'w-8330', ?)",
            (cid, name, healthy, now, probe_status, backend_status))
        rid = c.lastrowid
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled) "
            "VALUES (?, 'all', 5, 50, 1)", (rid,))
        db.commit()
    return rid


def _insert_task(runtime_id, status="running", attempts=0):
    tid = f"t_8330_{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "skill, prompt, status, pool_tag, pool_agent_type, attempts, started_at, created_at) "
            "VALUES (?, ?, ?, 'gitcode:issue8330/repo', 'coding', 'device-coding', 'p', ?, "
            "'all', 'coding', ?, ?, ?)",
            (tid, f"sess-{tid}", runtime_id, status, attempts,
             datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        db.commit()
    return tid


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, runtime_id, attempts, errors FROM agent_tasks WHERE id=?",
            (tid,)).fetchone()


def _cleanup_runtime(cid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:issue8330/%'")
        c.execute(
            "DELETE FROM engine_capabilities WHERE runtime_id IN "
            "(SELECT id FROM agent_runtimes WHERE credential_id=?)", (cid,))
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def test_engine_crash_failover_requeues_to_other_runtime(monkeypatch, public_repo_privacy):
    from src.domains.runtime.engine import backend_failover, backend_health, service

    monkeypatch.setenv("GRAPE_BACKEND_FAILOVER_MAX", "2")
    cid = _insert_credential()
    bad = _insert_runtime(cid, "opencode-cred0")
    good = _insert_runtime(cid, "opencode-cred1")
    try:
        tid = _insert_task(bad)
        task = service.get_task(tid)
        out = backend_failover.handle_task_failure(
            tid, task,
            "engine exit_code=1, errors: opencode exited rc=1", 1,
            task_errors=[_engine_crash_record()])
        assert out == "requeued"
        st, rid, attempts, errors = _task_row(tid)
        assert st == "queued" and rid == 0 and attempts == 1
        assert "ENGINE_CRASH_FAILOVER" in (errors or "")
        assert not backend_health.claim_allowed(bad)
        assert service.claim_by_tag("all", bad) is None
        claimed = service.claim_by_tag("all", good)
        assert claimed and claimed["id"] == tid
        assert service.get_task(tid)["runtime_id"] == good
    finally:
        _cleanup_runtime(cid)


def test_complete_path_engine_crash_triggers_failover(monkeypatch, public_repo_privacy):
    from src.domains.runtime.engine import backend_failover, service

    monkeypatch.setenv("GRAPE_BACKEND_FAILOVER_MAX", "2")
    cid = _insert_credential()
    bad = _insert_runtime(cid, "opencode-cred0")
    good = _insert_runtime(cid, "opencode-cred1")
    try:
        tid = _insert_task(bad)
        task = service.get_task(tid)
        out = backend_failover.recover_provider_empty_on_complete(
            tid, task, 1, [_engine_crash_record()])
        assert out == "requeued"
        assert _task_row(tid)[0] == "queued"
        claimed = service.claim_by_tag("all", good)
        assert claimed and claimed["id"] == tid
    finally:
        _cleanup_runtime(cid)


def test_prompt_param_and_model_stream_records_do_not_failover(monkeypatch):
    from src.domains.runtime.engine import backend_failover, service

    cid = _insert_credential()
    bad = _insert_runtime(cid, "opencode-cred0")
    try:
        tid = _insert_task(bad)
        task = service.get_task(tid)
        for cat, act in (
            (ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
             ENGINE_FAILURE_ACTION_FAIL_FAST),
            (ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
             ENGINE_FAILURE_ACTION_RETRY_ONCE),
        ):
            rec = _engine_crash_record(cat, act)
            out = backend_failover.handle_task_failure(
                tid, task, "engine exit_code=1, errors: opencode exited rc=1",
                1, task_errors=[rec])
            assert out == "not_backend"
            assert _task_row(tid)[0] == "running"
    finally:
        _cleanup_runtime(cid)


def _clean_task_row(tid, seq):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        db.commit()


def _seed_task_row(tid, seq, *, result_text="engine partial", runtime_id=0):
    _clean_task_row(tid, seq)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, status) "
            "VALUES (?, ?, '#8330', 'a2a_event', 'running')",
            (seq, "gitcode:test/issue8330"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?, 'sess-8330', ?, ?, 'coding', 'a2a_event', 'running', 'x', '', '{}', "
            "'{}', '#8330', 0, 0, 0, ?, ?, NULL, 1, "
            "'2029-01-01T00:00:00+00:00', '2029-01-01T00:00:00+00:00', '')",
            (tid, runtime_id, "gitcode:test/issue8330", result_text, seq))
        db.commit()


def _event_row(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, failure_info FROM events WHERE seq=?", (seq,)).fetchone()


@pytest.fixture
def _service(monkeypatch):
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.engine.backend_failover as bf
    import src.domains.runtime.engine.session_guard as sg
    import src.domains.runtime.engine.sandbox_resource as sr
    import src.domains.runtime.engine.sandbox_setup_retry as ssr
    import src.domains.runtime.engine.transient_retry as tr
    monkeypatch.setattr(tr, "retry_transient_task", lambda *a, **k: False)
    monkeypatch.setattr(bf, "recover_provider_empty_on_complete",
                        lambda *a, **k: "not_backend")
    monkeypatch.setattr(bf, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(sg, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(sr, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(ssr, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete",
                        lambda *a, **k: None)
    monkeypatch.setattr(svc, "_notify_terminal_failure", lambda *a, **k: None)
    return svc


def test_fail_task_engine_crash_requeues_to_other_runtime(monkeypatch, public_repo_privacy):
    from src.domains.runtime.engine import service

    monkeypatch.setenv("GRAPE_BACKEND_FAILOVER_MAX", "2")
    cid = _insert_credential()
    bad = _insert_runtime(cid, "opencode-cred0")
    good = _insert_runtime(cid, "opencode-cred1")
    tid, seq = "t_8330_failover_e2e", 8330913
    _seed_task_row(tid, seq, runtime_id=bad)
    rec = _engine_crash_record()
    rec["stderr_tail"] = "fatal crash tail"
    rec["state_db_probe"] = {"db_exists": True, "integrity": "error: corrupt"}
    rec["recent_tool_call"] = {"tool": "bash", "input": "ls"}
    try:
        service.fail_task(
            tid, "engine exit_code=1, errors: opencode exited rc=1",
            exit_code=1, task_errors=[rec])
        st, rid, attempts, errors = _task_row(tid)
        assert st == "queued" and rid == 0 and attempts >= 1
        assert _event_row(seq)[0] == "pending"
        entries = json.loads(errors or "[]")
        anomaly = [e for e in entries if isinstance(e, dict)
                   and e.get("error_code") == ENGINE_ANOMALY_ERROR_CODE]
        assert anomaly, entries
        assert anomaly[-1]["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
        assert anomaly[-1]["stderr_tail"] == "fatal crash tail"
        assert anomaly[-1]["state_db_probe"]["integrity"] == "error: corrupt"
        assert anomaly[-1]["recent_tool_call"] == {"tool": "bash", "input": "ls"}
        assert "ENGINE_CRASH_FAILOVER" in (errors or "")
        claimed = service.claim_by_tag("all", good)
        assert claimed and claimed["id"] == tid
    finally:
        _clean_task_row(tid, seq)
        _cleanup_runtime(cid)


def test_fail_task_persists_engine_secondary_first_attempt(_service):
    tid, seq = "t_8330_secondary_e2e", 8330912
    _seed_task_row(tid, seq)
    record = {
        "error_code": ENGINE_ANOMALY_ERROR_CODE,
        "message": "opencode abrupt exit=1 with empty stderr, auto-retry still_failed",
        "synthetic": True,
        "engine": "opencode",
        "exit_code": 1,
        "parsed_count": 1,
        "text_count": 1,
        "tool_count": 0,
        "engine_failure_category": ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
        "engine_failure_action": ENGINE_FAILURE_ACTION_RETRY_ONCE,
        "retry_attempt": 1,
        "retry_outcome": "still_failed",
        "stderr_tail": "",
        "stdout_tail": "PARTIAL",
        "state_db_probe": {"db_exists": False, "wal_bytes": 0},
        "recent_tool_call": {"tool": "bash", "input": "ls"},
        "signal": "",
    }
    try:
        _service.fail_task(
            tid, "engine exit_code=1, errors: auto-retry after abrupt exit still_failed",
            exit_code=1, task_errors=[record])
        status, fi_raw = _event_row(seq)
        assert status == "failed"
        info = json.loads(fi_raw or "{}")
        sec = info.get("secondary") or {}
        assert sec["engine_failure_category"] == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
        assert sec["retry_outcome"] == "still_failed"
        assert sec["exit_code"] == 1
        first = sec.get("first_attempt") or {}
        assert first.get("exit_code") == 1
        assert first.get("engine_failure_category") == ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
        entries = json.loads(_task_row(tid)[3] or "[]")
        anomaly = [e for e in entries if isinstance(e, dict)
                   and e.get("error_code") == ENGINE_ANOMALY_ERROR_CODE]
        assert anomaly, entries
        assert anomaly[-1]["engine_failure_category"] == \
            ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
        assert anomaly[-1]["recent_tool_call"] == {"tool": "bash", "input": "ls"}
    finally:
        _clean_task_row(tid, seq)
