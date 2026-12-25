"""Issue #7169：引擎空输出/零文本完成的结构化归因、重试结论与 ERROR 收口。

覆盖：
- 空 stderr 异常退出写结构化记录（exit_code/parsed_count/stdout 尾）；
- abrupt 重试记录首跑退出码与重试结果；
- 0 text/0 tool 与 tool>0 零文本两条 invalid completion 分支各自重试一次，
  二次仍无效落 terminal failed 并带 side_effects=unknown；
- -15/-9/143 归因注入 error_frames 且来源可区分。
"""
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.agents.executor import ENGINE_ANOMALY_ERROR_CODE
from src.kernel.session_manager import db, db_lock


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
            self.pid = 700000 + idx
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
         patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
        events = list(stream_runtime("p", os.getcwd(), session_id=session_id,
                                     backend_name=backend_name))
    done = [d for et, d in events if et == "done"][0]
    return done, FakePopen.engine_calls


def _anomaly_records(done):
    return [e for e in (done.get("diagnostics") or [])
            if isinstance(e, dict) and e.get("error_code") == ENGINE_ANOMALY_ERROR_CODE]


TOOL_EVENT = ('{"type":"tool_use","part":{"tool":"git","state":{"input":{}}}}\n')


def test_empty_stderr_positive_exit_records_structured_tail():
    """空 stderr 且无解析事件：不重试，但落结构化记录（退出码/解析数/stdout 尾）。"""
    done, calls = _stream([
        {"returncode": 1, "stdout": "Error: permission denied\n", "stderr": ""},
    ])
    assert calls == 1
    records = _anomaly_records(done)
    assert records, done.get("diagnostics")
    rec = records[-1]
    assert rec["exit_code"] == 1
    assert rec["parsed_count"] == 0
    assert rec["stdout_tail"]
    assert rec["retry_outcome"] == "no-retry"


def test_abrupt_retry_records_outcome_still_failed():
    """abrupt exit（parsed>=1 空 stderr）重试一次；二次仍失败记录重试结论。"""
    truncated = '{"type":"text","part":{"type":"text","text":"PARTIAL"}}\n'
    done, calls = _stream([
        {"returncode": 1, "stdout": truncated, "stderr": ""},
        {"returncode": 1, "stdout": truncated, "stderr": ""},
    ])
    assert calls == 2
    records = _anomaly_records(done)
    retry = [r for r in records if r.get("retry_attempt") == 1]
    assert retry, records
    assert retry[-1]["retry_outcome"] == "still_failed"
    assert any("auto-retry after abrupt exit still_failed" in str(e)
               for e in done.get("errors") or [])


def test_invalid_completion_zero_text_zero_tool_retries_then_terminal_failed():
    """codearts 家族 0 text/0 tool：重试一次，二次仍空 → terminal failed + 记录。"""
    done, calls = _stream([
        {"returncode": 0, "stdout": "", "stderr": ""},
        {"returncode": 0, "stdout": "", "stderr": ""},
    ])
    assert calls == 2
    assert done["exit_code"] == 1, done
    records = _anomaly_records(done)
    retry = [r for r in records if r.get("retry_attempt") == 1]
    assert retry and retry[-1]["retry_outcome"] == "still_invalid"
    assert retry[-1]["side_effects"] == "none"
    assert any("after one auto-retry" in str(e) for e in done.get("errors") or [])


def test_invalid_completion_tool_calls_without_text_retries_side_effects_unknown():
    """tool_calls>0 && text==0：判 invalid completion 自动重试，标注 side_effects=unknown。"""
    done, calls = _stream([
        {"returncode": 0, "stdout": TOOL_EVENT, "stderr": ""},
        {"returncode": 0, "stdout": TOOL_EVENT, "stderr": ""},
    ])
    assert calls == 2
    assert done["exit_code"] == 1, done
    records = _anomaly_records(done)
    retry = [r for r in records if r.get("retry_attempt") == 1]
    assert retry, records
    assert retry[-1]["tool_count"] == 1
    assert retry[-1]["side_effects"] == "unknown"
    assert retry[-1]["retry_outcome"] == "still_invalid"
    assert not any("no auto-retry" in str(e) for e in done.get("errors") or [])


def test_invalid_completion_second_run_text_events_without_text_fails():
    """二次仍空文本但 text_count>0（空 text 事件）：复用 _invalid_done 口径落 failed。"""
    done, calls = _stream([
        {"returncode": 0, "stdout": "", "stderr": ""},
        {"returncode": 0,
         "stdout": ('{"type":"text","part":{"type":"text","text":" "}}\n'
                    '{"type":"error","error":{"data":{"message":"stream stalled"}}}\n'),
         "stderr": ""},
    ])
    assert calls == 2
    assert done["exit_code"] == 1, done
    assert done["text_count"] == 1, done
    retry = [r for r in _anomaly_records(done) if r.get("retry_attempt") == 1]
    assert retry, _anomaly_records(done)
    assert retry[-1]["retry_outcome"] == "still_invalid"
    assert any("after one auto-retry" in str(e) for e in done.get("errors") or [])


def test_invalid_completion_second_run_blank_text_without_error_fails():
    """二次空白文本（text_count>0，无 error 帧）：仍判 invalid 并落 terminal failed。"""
    done, calls = _stream([
        {"returncode": 0, "stdout": "", "stderr": ""},
        {"returncode": 0,
         "stdout": (TOOL_EVENT
                    + '{"type":"text","part":{"type":"text","text":" "}}\n'),
         "stderr": ""},
    ])
    assert calls == 2
    assert done["exit_code"] == 1, done
    assert done["text_count"] == 1, done
    retry = [r for r in _anomaly_records(done) if r.get("retry_attempt") == 1]
    assert retry, _anomaly_records(done)
    assert retry[-1]["retry_outcome"] == "still_invalid"
    assert any("after one auto-retry" in str(e) for e in done.get("errors") or [])


def test_sigkill_empty_stderr_record_carries_termination_attr():
    """-9 parsed=0 空 stderr：结构化记录带 termination_signal/source。"""
    done, calls = _stream([
        {"returncode": -9, "stdout": "", "stderr": ""},
    ])
    assert calls == 1
    records = _anomaly_records(done)
    assert records, done.get("diagnostics")
    rec = records[-1]
    assert rec.get("termination_signal") == "SIGKILL", rec
    assert rec.get("termination_source") == "external_kill", rec


def test_sigkill_attribution_injected_into_error_frames():
    """-9：归因条目进入 error_frames，termination_source 可区分为 external_kill。"""
    partial = '{"type":"text","part":{"type":"text","text":"PARTIAL"}}\n'
    done, calls = _stream([
        {"returncode": -9, "stdout": partial, "stderr": ""},
        {"returncode": -9, "stdout": partial, "stderr": ""},
    ])
    assert calls == 2
    sources = [e.get("termination_source") for e in (done.get("error_frames") or [])
               if isinstance(e, dict) and e.get("termination_source")]
    assert "external_kill" in sources, done.get("error_frames")


def test_exit_143_mapped_to_sigterm_attribution():
    """143 = 128+SIGTERM：折回信号终止并给出 SIGTERM 归因。"""
    done, calls = _stream([
        {"returncode": 143, "stdout": "Error: permission denied\n", "stderr": ""},
    ])
    assert calls == 1
    attr = done.get("termination_attribution") or {}
    assert attr.get("termination_signal") == "SIGTERM", attr
    assert attr.get("termination_source") in ("unknown", "silent_timeout_sigterm",
                                               "upgrade_restart"), attr


def test_exit_143_reaches_termination_redispatch():
    """143 归一为 -15 后专链读到归因，不再在符号判定处提前返回 None。"""
    from src.domains.runtime.engine import termination_redispatch as trd

    entry = {"error_code": "TERMINATION_ATTRIBUTION",
             "termination_signal": "SIGTERM",
             "termination_source": "external_kill",
             "recoverable": False}
    out = trd.handle_task_failure(
        "t_7169_143", {"status": "running", "attempts": 0},
        exit_code=143, task_errors=[entry])
    assert out is not None, "143 must not skip attribution extraction"
    assert out["action"] == trd.ACTION_NOT_RECOVERABLE


def test_session_missing_retry_records_recovered_outcome():
    """opencode session 失效重跑成功：记录重试结果，不再静默。"""
    success = '{"type":"text","part":{"type":"text","text":"RECOVERED"}}\n'
    done, calls = _stream([
        {"returncode": 1, "stdout": "", "stderr": "session not found\n"},
        {"returncode": 0, "stdout": success, "stderr": ""},
    ], session_id="ses_dead")
    assert calls == 2
    assert done["exit_code"] == 0
    records = _anomaly_records(done)
    retry = [r for r in records if r.get("retry_outcome") == "recovered"]
    assert retry, records


def test_engine_anomaly_dedup_window_key_ignores_kind(monkeypatch, caplog):
    """同 worker/引擎/分支/退出码在窗口内只发一条 ERROR，kind 不参与去重。"""
    from src.domains.runtime.agents import executor as ex

    monkeypatch.setenv("GRAPE_WORKER_ID", "w7169")
    monkeypatch.setenv("GRAPE_WORK_BRANCH", "weekly-mys")
    ex._engine_anomaly_dedup_seen.clear()
    caplog.set_level(logging.DEBUG, logger=ex.log.name)
    try:
        ex.log_engine_anomaly("empty stderr", backend_name="opencode",
                              exit_code=-15, kind="empty_stderr")
        ex.log_engine_anomaly("termination", backend_name="opencode",
                              exit_code=-15, kind="termination")
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["empty stderr"]
    finally:
        ex._engine_anomaly_dedup_seen.clear()


REPO = "gitcode:test/issue7169"


def _clean_task_row(tid, seq):
    with db_lock:
        c = db.cursor()
        for sql, args in (("DELETE FROM agent_tasks WHERE id=?", (tid,)),
                          ("DELETE FROM events WHERE seq=?", (seq,))):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed_task_row(tid, seq, *, result_text="engine partial"):
    _clean_task_row(tid, seq)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, status) "
            "VALUES (?, ?, '#7169', 'a2a_event', 'running')", (seq, REPO))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?, 'sess-7169', 0, ?, 'coding', 'a2a_event', 'running', 'x', '', '{}', "
            "'{}', '#7169', 0, 0, 0, ?, ?, NULL, 1, "
            "'2029-01-01T00:00:00+00:00', '2029-01-01T00:00:00+00:00', '')",
            (tid, REPO, result_text, seq))
        db.commit()


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, attempts FROM agent_tasks WHERE id=?", (tid,)).fetchone()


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


def test_complete_task_requeues_on_143_signal_exit(_service):
    """143 经 complete_task 收口进入重派专链：任务回队、事件回到 pending。"""
    from src.domains.runtime.agents.termination_attribution import attribution_entry
    from src.domains.runtime.agents import termination_attribution as ta

    tid, seq = "t_7169_143_e2e", 7169011
    _seed_task_row(tid, seq)
    attr = {"termination_signal": "SIGTERM",
            "termination_source": "silent_timeout_sigterm",
            "recoverable": True}
    entry = attribution_entry(attr)
    assert entry and entry["error_code"] == ta.ATTRIBUTION_ERROR_CODE
    try:
        _service.complete_task(tid, "engine partial", exit_code=143,
                               task_errors=[entry])
        assert _task_row(tid) == ("queued", 1)
        assert _event_row(seq)[0] == "pending"
    finally:
        _clean_task_row(tid, seq)


def test_fail_task_merges_engine_anomaly_retry_outcome(_service):
    """fail_task 收口把引擎异常记录的重试结论并入 failure_info，结论不为空。"""
    tid, seq = "t_7169_merge_e2e", 7169012
    _seed_task_row(tid, seq)
    record = {
        "error_code": ENGINE_ANOMALY_ERROR_CODE,
        "message": "invalid completion",
        "synthetic": True,
        "exit_code": 1,
        "parsed_count": 0,
        "text_count": 0,
        "tool_count": 1,
        "retry_outcome": "still_invalid",
        "side_effects": "unknown",
    }
    try:
        _service.fail_task(tid, "engine exited rc=1 with empty stderr",
                           exit_code=1, task_errors=[record])
        status, fi_raw = _event_row(seq)
        assert status == "failed"
        info = json.loads(fi_raw or "{}")
        message = str(info.get("message") or "")
        assert "retry_outcome=still_invalid" in message, info
        assert "side_effects=unknown" in message, info
    finally:
        _clean_task_row(tid, seq)