"""Issue #7827：exit 0 空输出（假完成）归入 empty_output 可重试分类并自动退避 requeue。"""
import json
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import transient_retry as tr

TID = "t_7827_empty_output"
REPO = "gitcode:issue7827/test"


class _FakeTimer:
    fired = []

    def __init__(self, delay, fn, args=None, kwargs=None):
        self.delay, self.fn, self.args = delay, fn, args or ()

    def start(self):
        _FakeTimer.fired.append((self.delay, self.args))

    def cancel(self):
        pass


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _fixture(monkeypatch):
    monkeypatch.setattr(tr.threading, "Timer", _FakeTimer)
    _FakeTimer.fired.clear()
    _clean()
    yield
    _clean()


def _seed_task(status="running", attempts=0, event_seq=None, errors=None,
               agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at) "
            "VALUES (?,?,0,?, ?, 'issue_opened', ?, 'x', '', '{}', '{}', '#7827', ?, "
            "0, 0, '', ?, ?, NULL, '2020-01-01T00:00:00+00:00')",
            (TID, "sess-7827", REPO, agent_type, status, attempts, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, attempts, errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _task_errors():
    row = _task_row()
    if row and row[2]:
        try:
            return json.loads(row[2])
        except Exception:
            return []
    return []


@pytest.mark.parametrize("txt", [
    "engine errors: invalid completion: engine exited 0 with empty output (model stream anomaly)",
    "invalid completion: engine exited 0 with empty output after one auto-retry "
    "(model stream anomaly)",
    "engine exited 0 with empty text after 1 text/0 tool events "
    "(suspected model stream anomaly, manual re-dispatch advised)",
])
def test_signature_classifies_as_empty_output_retryable(txt):
    r = tr.classify_stream_failure(1, txt, has_output=True)
    assert r["transient"] is True
    assert r["error_class"] == tr.EMPTY_OUTPUT


@pytest.mark.parametrize("txt, expected, transient", [
    ("invalid completion", tr.TASK_FAILURE, False),
    ("42901 quota exhausted: invalid completion engine exited 0 with empty output",
     tr.QUOTA_EXHAUSTED, False),
    ("Model not found: gpt-x; invalid completion engine exited 0 with empty output",
     tr.CONFIG_ERROR, False),
])
def test_signature_priority_and_negative_guards(txt, expected, transient):
    r = tr.classify_stream_failure(1, txt, has_output=True)
    assert r["error_class"] == expected
    assert r["transient"] is transient


def test_failure_info_empty_output_signature_and_frame():
    from src.domains.runtime.agents.failure_info import failure_info_for_exit
    msg = "invalid completion: engine exited 0 with empty output (model stream anomaly)"
    for code in (0, 1):
        fi = failure_info_for_exit([], msg, code)
        assert fi["error_type"] == "FakeCompletion"
        assert fi["error_class"] == tr.EMPTY_OUTPUT
        assert fi["retryable"] is True
        assert fi["suggested_action"] == tr.ACTION_REDISPATCH
    framed = failure_info_for_exit(
        [], "engine exit_code=1, errors: invalid completion", 1,
        error_frames=[{"error_class": tr.EMPTY_OUTPUT, "message": "invalid completion",
                       "synthetic": True}])
    assert framed["error_class"] == tr.EMPTY_OUTPUT
    assert framed["retryable"] is True


def test_fail_task_empty_output_requeues_and_exhausts(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    from src.domains.runtime.event_store import append_event
    msg = "engine errors: invalid completion: engine exited 0 with empty output (model stream anomaly)"
    seq = append_event(REPO, "issue_opened", title="issue7827")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    _seed_task(event_seq=seq)
    svc.fail_task(TID, msg, exit_code=0)
    assert _task_row()[0] == "running"
    rec = next(e for e in _task_errors()
               if isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY")
    assert rec["error_class"] == tr.EMPTY_OUTPUT
    assert rec["attempts"] == 1
    assert _FakeTimer.fired and _FakeTimer.fired[0][0] == 10

    _FakeTimer.fired.clear()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        db.commit()
    _seed_task(attempts=3, event_seq=seq)
    svc.fail_task(TID, msg, exit_code=0)
    assert _task_row()[0] == "failed"
    assert not _FakeTimer.fired
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY_EXHAUSTED"
               and e.get("error_class") == tr.EMPTY_OUTPUT
               and e.get("retryable") is True
               for e in _task_errors())
    with db_lock:
        row = db.cursor().execute(
            "SELECT failure_info FROM events WHERE seq=?", (seq,)).fetchone()
    fi = json.loads(row[0] or "{}")
    assert fi["error_class"] == tr.EMPTY_OUTPUT
    assert fi["retryable"] is True
    assert fi["suggested_action"] == tr.ACTION_REDISPATCH


def test_complete_task_empty_output_requeues(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    _seed_task()
    frame = {"error_class": tr.EMPTY_OUTPUT,
             "message": "invalid completion: engine exited 0 with empty output",
             "synthetic": True}
    svc.complete_task(TID, result_text="", exit_code=1, task_errors=[frame])
    assert _task_row()[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.EMPTY_OUTPUT
               for e in _task_errors())


@pytest.mark.parametrize("txt, expected", [
    ("42901 quota exhausted: invalid completion engine exited 0 with empty output",
     tr.QUOTA_EXHAUSTED),
    ("Model not found: gpt-x; invalid completion engine exited 0 with empty output",
     tr.CONFIG_ERROR),
    ("401 unauthorized: token expired; invalid completion engine exited 0 with empty output",
     tr.AUTH_CONFIG),
    ("validation error: invalid completion engine exited 0 with empty output",
     tr.TASK_FAILURE),
])
def test_empty_output_frame_cannot_override_priority_classification(txt, expected):
    _seed_task()
    frame = {"error_class": tr.EMPTY_OUTPUT, "message": txt, "synthetic": True}
    assert tr.retry_transient_task(
        TID, 1, txt, has_output=True, error_frames=[frame]) is False
    assert _task_row()[0] == "running"
    assert not _FakeTimer.fired
    assert not any(isinstance(e, dict) and e.get("error_class") == tr.EMPTY_OUTPUT
                   for e in _task_errors())


@pytest.mark.parametrize("txt, expected", [
    ("42901 quota exhausted: invalid completion engine exited 0 with empty output",
     tr.QUOTA_EXHAUSTED),
    ("Model not found: gpt-x; invalid completion engine exited 0 with empty output",
     tr.CONFIG_ERROR),
    ("401 unauthorized: token expired; invalid completion engine exited 0 with empty output",
     tr.AUTH_CONFIG),
    ("validation error: invalid completion engine exited 0 with empty output",
     tr.TASK_FAILURE),
])
def test_failure_info_empty_output_frame_respects_priority(txt, expected):
    from src.domains.runtime.agents.failure_info import failure_info_for_exit
    fi = failure_info_for_exit(
        [], txt, 1,
        error_frames=[{"error_class": tr.EMPTY_OUTPUT, "message": txt,
                       "retriable": True, "synthetic": True}])
    assert fi["error_class"] == expected
    assert fi["retryable"] is False
    assert fi["suggested_action"] == tr.ACTION_MANUAL


def test_complete_task_exit0_empty_output_requeues(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    _seed_task()
    svc.complete_task(TID, result_text="", exit_code=0)
    assert _task_row()[0] == "running"
    assert _FakeTimer.fired and _FakeTimer.fired[0][0] == 10
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.EMPTY_OUTPUT
               for e in _task_errors())


def test_complete_task_exit0_empty_output_non_delivery_agent_requeues(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    _seed_task(agent_type="review")
    svc.complete_task(TID, result_text="", exit_code=0)
    assert _task_row()[0] == "running"
    assert _FakeTimer.fired
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.EMPTY_OUTPUT
               for e in _task_errors())


def test_complete_task_exit0_empty_output_exhausted(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    _seed_task(attempts=3)
    svc.complete_task(TID, result_text="", exit_code=0)
    assert _task_row()[0] == "failed"
    assert not _FakeTimer.fired


def test_complete_task_exit0_valid_result_no_retry():
    _seed_task()
    svc.complete_task(TID, result_text="done #7827", exit_code=0)
    assert _task_row()[0] == "completed"
    assert not _FakeTimer.fired
    assert not any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
                   for e in _task_errors())


def test_complete_task_exit0_empty_output_with_write_evidence_no_retry():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="issue7827 write evidence")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    _seed_task(event_seq=seq)
    logs = json.dumps([{
        "type": "tool_use",
        "data": {"tool": "bash", "input": {
            "command": "curl -X POST https://api.gitcode.com/api/v5/repos/x/y/comments"}},
        "ts": "2026-12-24T00:00:00+00:00",
    }])
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET agent_logs=? WHERE seq=?", (logs, seq))
        db.commit()
    svc.complete_task(TID, result_text="", exit_code=0)
    assert _task_row()[0] == "failed"
    assert not _FakeTimer.fired
    assert not any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
                   for e in _task_errors())


def test_direct_path_empty_output_retries():
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="issue7827 direct")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, event_seq, "
            "started_at) VALUES (?,?,0,?, 'issue', 'issue_opened', 'running', 'p', 'x', '{}', "
            "'{}', '#7827', ?, '2020-01-01T00:00:00+00:00')",
            (TID, "sess-7827", REPO, seq))
        db.commit()
    evt = {
        "type": "issue_opened", "repository": "issue7827/test",
        "issue_id": "#7827", "account": "issue7827", "actor": "issue7827",
    }
    done = {
        "exit_code": 1, "text": "", "stderr": "",
        "errors": ["invalid completion: engine exited 0 with empty output (model stream anomaly)"],
        "error_frames": [],
        "diagnostics": [{"error_class": tr.EMPTY_OUTPUT,
                         "message": "invalid completion", "synthetic": True}],
    }

    class _FakeUsage:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

        def feed(self, *a):
            pass

        def finish(self, *a, **k):
            pass

    with patch("src.domains.runtime.engine.executor.stream_devops_agent",
               lambda *a, **k: iter([("done", done)])), \
         patch("src.domains.insight.observability.master_usage.for_task", _FakeUsage), \
         patch.object(event_pipeline, "_materialize_direct_workdir",
                      side_effect=lambda ws, rk, at, sk, e, iid, p, engine_name="": p), \
         patch.object(event_pipeline, "_cleanup_direct_workdir", lambda *a, **k: None):
        event_pipeline._execute_agent_inner(
            REPO, seq, "issue", "opencode", "issue", evt, runtime_id=0, task_id=TID)
    assert _task_row()[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.EMPTY_OUTPUT
               for e in _task_errors())
