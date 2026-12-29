"""Issue #6236：atomcode 可恢复 stop_reason 走 transient_retry requeue。

覆盖：分类（ToolLoopDetected / NoProgress 一致）、调度 requeue 与 attempts 递增、
达上限落终态时 failure_info 保留 stop_reason 与重试次数、写副作用证据闸门。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import transient_retry as tr

TID = "t_6236_recoverable"
REPO = "gitcode:issue6236/atomcode"

TOOL_LOOP_MSG = "AtomCode turn failed: ToolLoopDetected (exit=1)"
NO_PROGRESS_MSG = "AtomCode turn failed: NoProgress (exit=1)"


class _FakeTimer:
    fired = []

    def __init__(self, delay, fn, args=None, kwargs=None):
        self.delay, self.fn, self.args = delay, fn, args or ()
        self.daemon = False

    def start(self):
        _FakeTimer.fired.append((self.delay, self.args))

    def cancel(self):
        pass


@pytest.fixture(autouse=True)
def _fixture(monkeypatch):
    monkeypatch.setattr(tr.threading, "Timer", _FakeTimer)
    _FakeTimer.fired.clear()
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
            c.execute("DELETE FROM task_messages WHERE task_id=?", (TID,))
        except Exception:
            pass
        db.commit()


def _seed_task(attempts=0):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, attempts, started_at) "
            "VALUES (?,?,0,?, 'coding', 'running', 'x', '', '{}', '{}', ?, "
            "'2020-01-01T00:00:00+00:00')",
            (TID, "sess-6236", REPO, attempts))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _task_errors():
    row = _task_row()
    if row and row[2]:
        try:
            return json.loads(row[2])
        except Exception:
            return []
    return []


@pytest.mark.parametrize("txt,reason", [(TOOL_LOOP_MSG, "ToolLoopDetected"),
                                        (NO_PROGRESS_MSG, "NoProgress")])
def test_classify_recoverable_stop_reason(txt, reason):
    r = tr.classify_stream_failure(1, txt, has_output=True)
    assert r["transient"] is True
    assert r["error_class"] == tr.RECOVERABLE_STOP
    assert r["stop_reason"] == reason
    assert tr.is_retryable_error_class(r["error_class"])


def test_structured_value_uses_exact_whitelist_match():
    assert tr.is_recoverable_stop_reason_value("ToolLoopDetected") is True
    assert tr.is_recoverable_stop_reason_value("NoProgress") is True
    # 子串/大小写近似值不得被结构化精确匹配命中（QA Optional F2）。
    assert tr.is_recoverable_stop_reason_value("NoProgressDetected") is False
    assert tr.is_recoverable_stop_reason_value("toolloopedetected") is False


def test_text_fallback_whole_word_rejects_suffix_false_positive():
    r = tr.classify_stream_failure(
        1, "AtomCode turn failed: NoProgressDetected (exit=1)", has_output=True)
    assert r["transient"] is False
    assert r["error_class"] == tr.TASK_FAILURE


def test_real_error_stop_reason_still_not_retryable():
    r = tr.classify_stream_failure(1, "AtomCode turn failed: error (exit=1)", has_output=True)
    assert r["transient"] is False
    assert r["error_class"] == tr.TASK_FAILURE


@pytest.mark.parametrize("msg", [TOOL_LOOP_MSG, NO_PROGRESS_MSG])
def test_recoverable_stop_schedules_requeue_and_increments_attempts(msg):
    _seed_task(attempts=0)
    assert tr.retry_transient_task(TID, 1, msg) is True
    assert _FakeTimer.fired
    errs = _task_errors()
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.RECOVERABLE_STOP
               and e.get("stop_reason") for e in errs)
    assert _task_row()[0] == "running"
    # 退避 Timer 触发 _do_requeue → 回 queued 且 attempts+1
    tr._do_requeue(TID)
    row = _task_row()
    assert row[0] == "queued" and row[1] == 1


def test_recoverable_stop_exhausted_keeps_context_in_failure_info(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    _seed_task(attempts=3)
    assert tr.retry_transient_task(TID, 1, TOOL_LOOP_MSG) is False
    assert not _FakeTimer.fired
    errs = _task_errors()
    exhausted = next(e for e in errs if isinstance(e, dict)
                     and e.get("error_code") == "TRANSIENT_RETRY_EXHAUSTED")
    assert exhausted["error_class"] == tr.RECOVERABLE_STOP
    assert exhausted["stop_reason"] == "ToolLoopDetected"
    assert exhausted["attempts"] == 3 and exhausted["max"] == 3

    record = tr.resolve_failure_retry_record(errs)
    info = tr.attach_retry_context({}, record)
    assert info["stop_reason"] == "ToolLoopDetected"
    assert info["retry_attempts"] == 3 and info["retry_max"] == 3


def test_write_evidence_gate_blocks_recoverable_retry():
    _seed_task()
    assert tr.retry_transient_task(
        TID, 1, TOOL_LOOP_MSG,
        tool_uses=[{"cmd": "curl -X POST https://api.gitcode.com/api/v5/repos/x/y/comments"}],
        result_text="") is False
    assert not _FakeTimer.fired
    assert not any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
                   for e in _task_errors())


def test_fail_task_recoverable_stop_requeues_not_failed():
    _seed_task()
    svc.fail_task(TID, TOOL_LOOP_MSG, exit_code=1)
    row = _task_row()
    assert row[0] == "running"  # 未判死，等退避 requeue
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.RECOVERABLE_STOP
               for e in _task_errors())