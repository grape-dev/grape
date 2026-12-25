import json

import pytest

import re

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import transient_retry as tr

TID = "t_403_retry"
REPO = "gitcode:issue403/test"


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
            c.execute("DELETE FROM events WHERE repo_key IN (?, 'github:issue403/test')", (REPO,))
        except Exception:
            pass
        db.commit()


def _seed_task(status="running", attempts=0, errors=None, event_seq=None,
               stream_ended=0, self_reported=0, result_text=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at) "
            "VALUES (?,?,0,?, 'issue', 'issue_opened', ?, 'x', '', '{}', '{}', '#0', ?, "
            "?, ?, ?, ?, ?, NULL, '2020-01-01T00:00:00+00:00')",
            (TID, "sess-403", REPO, status, attempts, stream_ended, self_reported,
             result_text, event_seq, json.dumps(errors) if errors else None))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, stream_ended, self_reported, exit_code, result_text, errors "
            "FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _task_errors():
    row = _task_row()
    if row and row[6]:
        try:
            return json.loads(row[6])
        except Exception:
            return []
    return []



@pytest.mark.parametrize("txt", [
    "IAM token request failed, retry later",
    "connection reset by peer",
    "HTTPSConnectionPool: Read timed out",
    "upstream 502 Bad Gateway",
    "model stream aborted mid-turn",
])
def test_classify_transient(txt):
    r = tr.classify_stream_failure(-1, txt, has_output=False)
    assert r["transient"] and r["error_class"] == tr.TRANSIENT



def test_classify_auth_401_not_transient():
    r = tr.classify_stream_failure(-1, "API returns 401 unauthorized, token expired", has_output=False)
    assert not r["transient"] and r["error_class"] == tr.AUTH_CONFIG


def test_classify_plain_failure_not_transient():
    r = tr.classify_stream_failure(1, "tests failed: 2 errors", has_output=True)
    assert not r["transient"] and r["error_class"] == tr.TASK_FAILURE



def test_classify_exit0_empty_output():
    r = tr.classify_stream_failure(0, "", has_output=False)
    assert r["transient"] and r["error_class"] == tr.EMPTY_OUTPUT



def test_retry_scheduled_on_transient(monkeypatch):
    monkeypatch.delenv("GRAPE_TRANSIENT_RETRY_MAX", raising=False)
    _seed_task()
    assert tr.retry_transient_task(TID, -1, "connection reset by peer") is True
    assert _FakeTimer.fired and _FakeTimer.fired[0][0] == 10
    row = _task_row()
    assert row[0] == "running"
    errs = _task_errors()
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("attempts") == 1 for e in errs)


def test_scheduled_retry_attempts_read_back_by_summary():
    _seed_task()
    assert tr.retry_transient_task(TID, -1, "connection reset by peer") is True
    errs = [{"error_code": "CONFIG_ERROR", "reason": "model not found"}] + _task_errors()
    assert tr.resolve_failure_retry_record(errs)["attempts"] == 1



def test_do_requeue_resets_signals_and_event():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="issue403")
    _seed_task(stream_ended=1, self_reported=1, result_text="partial", event_seq=seq)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    tr._do_requeue(TID)
    row = _task_row()
    assert row[0] == "queued" and row[1] == 1
    assert row[2] == 0 and row[3] == 0
    assert row[4] is None and row[5] == ""
    with db_lock:
        ev = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
    assert ev and ev[0] == "pending"



def test_no_retry_with_write_evidence():
    _seed_task()
    assert tr.retry_transient_task(
        TID, -1, "connection reset",
        tool_uses=[{"cmd": "curl -X POST https://api.gitcode.com/api/v5/repos/x/y/comments"}],
        result_text="") is False
    assert not _FakeTimer.fired
    assert _task_row()[0] == "running" and _task_errors() == []


def test_no_retry_with_structured_output():
    _seed_task()
    out = json.dumps({"actions": [{"type": "comment"}], "conclusion": "done"})
    assert tr.retry_transient_task(TID, -1, "connection reset",
                                   result_text=out) is False
    assert not _FakeTimer.fired



def test_no_retry_on_terminal_status():
    _seed_task(status="failed")
    assert tr.retry_transient_task(TID, -1, "connection reset") is False
    assert not _FakeTimer.fired



def test_retry_exhausted(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 3)
    _seed_task(attempts=3)
    assert tr.retry_transient_task(TID, -1, "IAM token refresh failed") is False
    errs = _task_errors()
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY_EXHAUSTED"
               and e.get("attempts") == 3 and e.get("error_class") == tr.TRANSIENT
               for e in errs)
    assert not _FakeTimer.fired
    assert _task_row()[0] == "running"


def test_backoff_delay_sequence_and_env(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BASE", 10)
    assert [tr._backoff_delay(n) for n in (0, 1, 2)] == [10, 20, 40]
    assert tr._backoff_delay(10) == 300
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 1)
    assert tr.retry_max() == 1



def test_fail_task_triggers_retry_not_failed():
    _seed_task()
    svc.fail_task(TID, "connection reset by peer", exit_code=-1)
    row = _task_row()
    assert row[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               for e in _task_errors())


def test_fail_task_auth_401_still_fails():
    _seed_task()
    svc.fail_task(TID, "401 unauthorized: token expired", exit_code=-1)
    assert _task_row()[0] == "failed"


def test_complete_task_transient_failure_retries():
    _seed_task()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (json.dumps(["stream error: connection reset"]), TID))
        db.commit()
    svc.complete_task(TID, result_text="", exit_code=-1)
    assert _task_row()[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               for e in _task_errors())


def test_complete_task_success_untouched():
    _seed_task()
    svc.complete_task(TID, result_text="all good", exit_code=0)
    assert _task_row()[0] == "completed"



from unittest.mock import patch

from src.domains.runtime.pipeline import event_pipeline


def _fake_stream(events):

    def _s(*args, **kwargs):
        yield from events

    return _s


class _FakeUsage:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def feed(self, *a):
        pass

    def finish(self, *a, **k):
        pass


def _run_direct(repo_key: str, tid: str, seq: int, events, agent_type: str = "issue"):
    evt = {
        "type": "issue_opened", "repository": "issue403/test",
        "issue_id": "#403", "account": "issue403", "actor": "issue403",
    }
    with patch("src.domains.runtime.engine.executor.stream_devops_agent", _fake_stream(events)), \
         patch("src.domains.insight.observability.master_usage.for_task", _FakeUsage), \
         patch.object(event_pipeline, "_materialize_direct_workdir",
                      side_effect=lambda ws, rk, at, sk, e, iid, p, engine_name="": p), \
         patch.object(event_pipeline, "_cleanup_direct_workdir", lambda *a, **k: None):
        event_pipeline._execute_agent_inner(
            repo_key, seq, agent_type, "opencode", "issue", evt, runtime_id=0, task_id=tid)


def _seed_direct(repo_key: str):
    from src.domains.runtime.event_store import append_event
    seq = append_event(repo_key, "issue_opened", title="issue403 direct")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, event_seq, "
            "started_at) VALUES (?,?,0,?, 'issue', 'issue_opened', 'running', 'p', 'x', '{}', "
            "'{}', '#403', ?, '2020-01-01T00:00:00+00:00')",
            (TID, "sess-403", repo_key, seq))
        db.commit()
    return seq


def test_direct_transient_failure_retries_gitcode():
    seq = _seed_direct(REPO)
    _run_direct(REPO, TID, seq, [
        ("text", "partial"),
        ("done", {"exit_code": -1, "text": "", "errors": ["connection reset by peer"],
                  "stderr": ""}),
    ])
    row = _task_row()
    assert row[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               for e in _task_errors())


def test_direct_exit0_empty_output_retries():
    seq = _seed_direct(REPO)
    _run_direct(REPO, TID, seq, [
        ("done", {"exit_code": 0, "text": "", "errors": [], "stderr": ""}),
    ])
    assert _task_row()[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               and e.get("error_class") == tr.EMPTY_OUTPUT for e in _task_errors())


def test_direct_transient_retries_github_provider_parity():
    gh_repo = "github:issue403/test"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (gh_repo,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        db.commit()
    seq = _seed_direct(gh_repo)
    _run_direct(gh_repo, TID, seq, [
        ("done", {"exit_code": -1, "text": "", "errors": ["stream error: EOF"],
                  "stderr": ""}),
    ])
    row = _task_row()
    assert row[0] == "running"
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
               for e in _task_errors())


def test_direct_plain_failure_still_failed():
    seq = _seed_direct(REPO)
    _run_direct(REPO, TID, seq, [
        ("done", {"exit_code": 1, "text": "tests failed", "errors": ["2 test errors"],
                  "stderr": ""}),
    ])
    assert _task_row()[0] == "failed"


def test_direct_write_evidence_no_retry():
    seq = _seed_direct(REPO)
    _run_direct(REPO, TID, seq, [
        ("tool_use", {"cmd": "curl -X POST https://api.gitcode.com/api/v5/"
                             "repos/issue403/test/issues/403/comments"}),
        ("done", {"exit_code": -1, "text": "", "errors": ["connection reset by peer"],
                  "stderr": ""}),
    ])
    assert _task_row()[0] == "failed"
    assert not any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY"
                   for e in _task_errors())


def _seed_event_with_agent_logs(seq, logs_json):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET agent_logs=? WHERE seq=?", (logs_json, seq))
        db.commit()


def test_no_retry_when_agent_logs_has_write_evidence():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="agent_logs_write")
    _seed_task(event_seq=seq)
    _logs = json.dumps([
        {"type": "tool_use", "data": {"tool": "bash",
            "input": {"command": "curl -X POST https://api.gitcode.com/api/v5/repos/x/y/comments"}},
         "ts": "2026-10-26T00:00:00+00:00"}
    ])
    _seed_event_with_agent_logs(seq, _logs)
    assert tr.retry_transient_task(TID, -1, "connection reset by peer",
                                   tool_uses=None, result_text="") is False
    assert not _FakeTimer.fired


def test_retry_when_agent_logs_no_write_evidence():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="agent_logs_readonly")
    _seed_task(event_seq=seq)
    _logs = json.dumps([
        {"type": "tool_use", "data": {"tool": "bash",
            "input": {"command": "git status"}},
         "ts": "2026-10-26T00:00:00+00:00"},
        {"type": "tool_use", "data": {"tool": "read",
            "input": {"filePath": "/tmp/foo.py"}},
         "ts": "2026-10-26T00:00:01+00:00"}
    ])
    _seed_event_with_agent_logs(seq, _logs)
    assert tr.retry_transient_task(TID, -1, "connection reset by peer",
                                   tool_uses=None, result_text="") is True
    assert _FakeTimer.fired


def test_no_retry_when_agent_logs_has_a2a_handoff():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="agent_logs_a2a")
    _seed_task(event_seq=seq)
    _logs = json.dumps([
        {"type": "tool_use", "data": {"tool": "bash",
            "input": {"command": "grape a2a handoff --json '{\"agent\":\"qa\"}'"}},
         "ts": "2026-10-26T00:00:00+00:00"}
    ])
    _seed_event_with_agent_logs(seq, _logs)
    assert tr.retry_transient_task(TID, -1, "connection reset by peer",
                                   tool_uses=None, result_text="") is False
    assert not _FakeTimer.fired


def test_no_agent_logs_fallback_no_event_seq():
    _seed_task(event_seq=None)
    assert tr.retry_transient_task(TID, -1, "connection reset by peer") is True
    assert _FakeTimer.fired


def test_do_requeue_backfills_pool_tag_for_legacy_task():
    _seed_task()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET pool_tag='', pool_agent_type='' WHERE id=?", (TID,))
        db.commit()
    tr._do_requeue(TID)
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, runtime_id, pool_tag, pool_agent_type FROM agent_tasks WHERE id=?",
            (TID,)).fetchone()
    assert row[0] == "queued" and row[1] == 0
    assert row[2] == "issue" and row[3] == "issue"


def test_do_requeue_keeps_existing_pool_tag():
    _seed_task()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET pool_tag='sre', pool_agent_type='sre' WHERE id=?", (TID,))
        db.commit()
    tr._do_requeue(TID)
    with db_lock:
        row = db.cursor().execute(
            "SELECT pool_tag, pool_agent_type FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "sre" and row[1] == "sre"



def test_do_requeue_records_skipped_when_terminal_during_backoff():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="skipped403")
    _seed_task(event_seq=seq)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='cancelled' WHERE seq=?", (seq,))
        db.commit()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='cancelled' WHERE id=?", (TID,))
        db.commit()
    tr._do_requeue(TID)
    row = _task_row()
    assert row[0] == "cancelled"
    errs = _task_errors()
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY_SKIPPED"
               and e.get("scheduled_attempt") == 1
               and "cancelled" in str(e.get("reason")) for e in errs)
    with db_lock:
        ev = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
    assert ev and ev[0] == "cancelled"


def test_do_requeue_no_record_when_requeue_succeeds():
    _seed_task()
    tr._do_requeue(TID)
    assert _task_row()[0] == "queued"
    assert not any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY_SKIPPED"
                   for e in _task_errors())



def test_worker_manifest_covers_transient_retry_deps():
    import src.kernel.worker_package as wp
    manifest_src = open("src/kernel/worker_package.py", encoding="utf-8").read()
    entries = set(re.findall(r'"(src/[^"]+)"', manifest_src))
    deps = [
        "src/domains/runtime/engine/transient_retry.py",
        "src/kernel/config.py",
        "src/kernel/session_manager.py",
        "src/domains/runtime/event_store.py",
        "src/kernel/token_service.py",
    ]

    def _covered(target: str) -> bool:
        if target in entries:
            return True
        return any(e.endswith("/") and target.startswith(e) for e in entries)

    for d in deps:
        assert _covered(d), (
            f"worker MANIFEST misses {d}: add the file or keep its parent dir entry")
    assert hasattr(wp, "MANIFEST") and isinstance(wp.MANIFEST, (list, tuple))



def test_classify_plain_timeout_not_transient():
    r = tr.classify_stream_failure(1, "test execution timeout after 30s", has_output=True)
    assert not r["transient"] and r["error_class"] == tr.TASK_FAILURE


def test_classify_plain_iam_not_transient():
    r = tr.classify_stream_failure(1, "policy validation failed for IAM role", has_output=True)
    assert not r["transient"] and r["error_class"] == tr.TASK_FAILURE


def test_classify_network_timeout_still_transient():
    r = tr.classify_stream_failure(-1, "HTTPSConnectionPool: Read timed out", has_output=False)
    assert r["transient"] and r["error_class"] == tr.TRANSIENT


def test_classify_iam_token_still_transient():
    r = tr.classify_stream_failure(-1, "IAM token refresh failed", has_output=False)
    assert r["transient"] and r["error_class"] == tr.TRANSIENT



def test_write_evidence_via_input_command():
    tu = {"input": {"command": "curl -X POST https://api.gitcode.com/api/v5/repos/x/y/comments"}}
    assert tr.has_write_evidence([tu], "") is True


def test_write_evidence_input_command_git_push():
    tu = {"input": {"command": "git push origin feat/issue-403"}}
    assert tr.has_write_evidence([tu], "") is True


def test_format_stream_failure_result_transient():
    s = tr.format_stream_failure_result(
        tr.TRANSIENT, 3, 3, "connection reset by peer", exit_code=-1,
        errors=["stream error"])
    assert "上游瞬时抖动" in s and "3/3" in s
    assert "connection reset" in s and "exit_code=-1" in s
    assert "stream error" in s


def test_format_stream_failure_result_auth_config():
    s = tr.format_stream_failure_result(tr.AUTH_CONFIG, 0, 3, "token expired")
    assert "配置类错误" in s and "未自动重试" in s
    assert "重试" not in s.split("；")[0].replace("未自动重试", "")


def test_retry_notify_emits_task_retry_event():
    seq = None
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        db.commit()
    _seed_task(event_seq=None)
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="notify403")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET event_seq=? WHERE id=?", (seq, TID))
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    assert tr.retry_transient_task(TID, -1, "connection reset by peer") is True
    from src.domains.runtime.event_store import get_agent_logs
    logs, _truncated = get_agent_logs(seq)
    assert any(l.get("type") == "task:retry" and "第 1/3 次" in str(l.get("data"))
               for l in logs)


def test_config_constants_module_level():
    import src.kernel.config as cfg
    assert cfg.GRAPE_TRANSIENT_RETRY_MAX == 3
    assert cfg.GRAPE_TRANSIENT_RETRY_BASE == 10
    assert tr.retry_max() == 3 and tr.retry_base_delay() == 10


def test_fail_task_exhausted_writes_classified_summary(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 0)
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="exhaust403")
    _seed_task(event_seq=seq, attempts=0)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    svc.fail_task(TID, "connection reset by peer", exit_code=-1)
    assert _task_row()[0] == "failed"
    with db_lock:
        ev = db.cursor().execute("SELECT result FROM events WHERE seq=?", (seq,)).fetchone()
    assert ev and "上游瞬时抖动" in (ev[0] or "")
    assert "connection reset" in (ev[0] or "")




def test_fail_task_error_priority_keeps_current_failure():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, repo_gitcode_token, "
            "errors, started_at) VALUES (?,?,0,?, 'issue','issue_opened','running','p','x','{}','{}',"
            "'#0','',?, '2020-01-01T00:00:00+00:00')",
            (TID, "s", REPO, json.dumps(["hist0", "hist1", "hist2", "hist3", "hist4"])))
        db.commit()
    svc.fail_task(TID, "new failure reason", exit_code=-1)
    with db_lock:
        r = db.cursor().execute("SELECT status, errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert r[0] == "failed"
    errs = json.loads(r[1])
    assert errs[0] == "new failure reason"
    assert any(isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE" for e in errs)
    assert len(errs) == 5



def test_stale_transient_record_does_not_pollute_classification():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        db.commit()
    _seed_task(attempts=0, errors=[
        {"error_code": "TRANSIENT_RETRY", "attempts": 1,
         "reason": "connection reset by peer"}])
    assert tr.retry_transient_task(TID, 1, "") is False


def test_do_requeue_resets_created_at():
    _seed_task()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET created_at='2020-01-01 00:00:00' WHERE id=?", (TID,))
        db.commit()
    tr._do_requeue(TID)
    with db_lock:
        r = db.cursor().execute("SELECT status, created_at FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert r[0] == "queued"
    assert r[1] > "2026-"
    from datetime import datetime as _dt
    _parsed = _dt.fromisoformat(r[1])
    assert _parsed.tzinfo is not None, f"created_at must be UTC ISO aware, got {r[1]}"
    assert "T" in r[1], f"must use ISO T-separator, got {r[1]}"



def test_fail_task_401_append_keeps_current_failure():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, repo_gitcode_token, "
            "errors, started_at) VALUES (?,?,0,?, 'issue','issue_opened','running','p','x','{}','{}',"
            "'#0','',?, '2020-01-01T00:00:00+00:00')",
            (TID, "s", REPO, json.dumps(["hist0", "hist1", "hist2", "hist3", "hist4"])))
        db.commit()
    svc.fail_task(TID, "401 unauthorized: token expired", exit_code=-1)
    with db_lock:
        r = db.cursor().execute("SELECT status, errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    errs = json.loads(r[1])
    assert r[0] == "failed"
    assert errs[0] == "401 unauthorized: token expired"
    assert len(errs) == 5


def test_do_requeue_db_error_leaves_observable_record(monkeypatch):
    _seed_task()

    class _BoomLock:
        def __enter__(self):
            raise RuntimeError("db connection lost")
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tr, "db_lock", _BoomLock())
    tr._do_requeue(TID)
    with db_lock:
        r = db.cursor().execute("SELECT status, errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert r[0] == "running"
    errs = json.loads(r[1]) if r[1] else []
    assert any(isinstance(e, dict) and e.get("error_code") == "TRANSIENT_RETRY_SKIPPED"
               and "requeue transaction failed" in str(e.get("reason")) for e in errs)



def test_remaining_append_blocks_keep_head_entry():
    for code in ("COMMENT_POST_FAILED", "NO_TOKEN_AVAILABLE", "RESULT_POST_FAILED"):
        errs = ["head-diagnostic", "h1", "h2", "h3", "h4"]
        errs.append({"error_code": code, "message": "x"})
        truncated = errs[:1] + errs[1:][-4:] if len(errs) > 5 else errs
        assert truncated[0] == "head-diagnostic", f"{code}: head evicted"
        assert any(isinstance(e, dict) and e.get("error_code") == code for e in truncated)
        assert len(truncated) == 5



def _raw_errors():
    with db_lock:
        r = db.cursor().execute("SELECT errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    try:
        return json.loads(r[0]) if r and r[0] else []
    except Exception:
        return []


def test_do_requeue_clears_prior_round_errors():
    _seed_task(attempts=1, errors=[
        {"error_code": "TRANSIENT_RETRY", "attempts": 1,
         "reason": "connection reset by peer"},
        "old-diagnostic"])
    tr._do_requeue(TID)
    errs = _task_errors()
    assert _task_row()[0] == "queued" and _task_row()[1] == 2
    assert len(errs) == 1 and errs[0].get("error_code") == "TRANSIENT_RETRY"
    assert errs[0].get("attempts") == 2
    assert "old-diagnostic" not in _raw_errors()


def test_check_running_task_counts_queued():
    from src.domains.runtime.pipeline.event_pipeline import check_running_task
    _seed_task()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='queued', issue_id='#403' WHERE id=?", (TID,))
        db.commit()
    assert check_running_task(REPO, "#403") is True



def test_do_requeue_archives_prior_errors_to_agent_logs():
    from src.domains.runtime.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="archive403")
    _seed_task(event_seq=seq, errors=[
        {"error_code": "NO_TOKEN_AVAILABLE", "message": "no token"},
        "old-diagnostic",
        {"error_code": "TRANSIENT_RETRY", "attempts": 1,
         "reason": "connection reset by peer"}])
    tr._do_requeue(TID)
    errs = _task_errors()
    assert len(errs) == 1 and errs[0].get("error_code") == "TRANSIENT_RETRY"
    from src.domains.runtime.event_store import get_agent_logs
    entries, _truncated = get_agent_logs(seq)
    _arch = [l for l in entries if "重试轮次归档" in str(l.get("data", ""))]
    assert _arch, "archive entry missing in agent_logs"
    _archived_txt = _arch[-1]["data"]
    assert "NO_TOKEN_AVAILABLE" in _archived_txt and "old-diagnostic" in _archived_txt
    assert "connection reset" not in _archived_txt



@pytest.mark.parametrize("txt", [
    "fixed issue 502 in auth module",
    "PR #503 review comments",
    "error code 504 mentioned in the report",
    "the server was overloaded last week so we throttled the client",
    "database capacity planning doc",
])
def test_classify_bare_number_not_transient(txt):
    r = tr.classify_stream_failure(1, txt, has_output=True)
    assert not r["transient"], f"bare keyword must not be transient: {txt}"


@pytest.mark.parametrize("txt", [
    "upstream returned 502 bad gateway",
    "https://api.example.com failed with status_code 503",
    "server overloaded, retry later",
    "model service capacity limit reached",
])
def test_classify_contextual_5xx_still_transient(txt):
    r = tr.classify_stream_failure(-1, txt, has_output=False)
    assert r["transient"] and r["error_class"] == tr.TRANSIENT
