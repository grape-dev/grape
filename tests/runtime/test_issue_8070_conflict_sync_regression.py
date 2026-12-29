"""Issue #8070 回归看护（#7951 冲突同步丢失的未定义名恢复）。

覆盖两条被冲突同步破坏的路径：

  · `update_task_status` / `converge_event_to_task` / `_cascade_event_terminal_impl`：
    既有 failure_info 的 phase/error_code 归因必须读回并保留（含 error_code-only 归因）；
  · `a2a_endpoint`：同指纹已完成事件的 `duplicate_key` 降级响应必须恢复（`_fp_dup` 查找）；
  · `_event_failure_attribution`：缺列 / 坏 payload 不得抛异常，且只吞具体异常并记 warning。
"""

import json
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase

REPO = "gitcode:test8070/repo"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_ATTEMPTS", "1")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.001")
    monkeypatch.setenv("CASCADE_LOCK_RETRY_SECONDS", "0.05")
    monkeypatch.setenv("CASCADE_LOCK_RETRY_BASE_SECONDS", "0.001")
    monkeypatch.setenv("CASCADE_LOCK_RETRY_MAX_SECONDS", "0.002")
    service._reset_cascade_failure_backoff()
    _purge()
    yield
    service._reset_cascade_failure_backoff()
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test8070/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test8070/%'")
        db.commit()


def _insert_event(seq, status="running", result="", failure_info="", cascade_reason=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at, result, cascade_reason, failure_info, completed_at) "
            "VALUES (?, ?, 'a2a_event', ?, 'coding', '#8070', 'scene-8070', ?, ?, ?, ?, '')",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat(), result,
             cascade_reason, failure_info))
        db.commit()


def _insert_task(task_id, event_seq, status="completed"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, exit_code, "
            "errors, result_text) VALUES (?, 'sess-8070', 0, ?, '#8070', ?, 'coding', "
            "'p', ?, ?, 0, '', '')",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def _event(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, cascade_reason, failure_info FROM events WHERE seq=?",
            (seq,)).fetchone()


# ---------------------------------------------------------------- attribution helper
def test_event_failure_attribution_reads_phase_and_error_code():
    _insert_event(80701, failure_info=json.dumps(
        {"phase": "stream", "error_code": "E_SAMPLE"}))
    with db_lock:
        phase, error_code = service._event_failure_attribution(db.cursor(), 80701)
    assert (phase, error_code) == ("stream", "E_SAMPLE")


def test_event_failure_attribution_tolerates_bad_payload():
    _insert_event(80702, failure_info="{not-json")
    with db_lock:
        assert service._event_failure_attribution(db.cursor(), 80702) == ("", "")


def test_event_failure_attribution_narrows_exception_and_warns(monkeypatch, caplog):
    import src.domains.runtime.agents.failure_info as fi

    def _boom(_raw):
        raise ValueError("bad failure_info")

    monkeypatch.setattr(fi, "parse_failure_info", _boom)
    _insert_event(80707, failure_info="{}")
    with caplog.at_level("WARNING"):
        with db_lock:
            phase, error_code = service._event_failure_attribution(db.cursor(), 80707)
    assert (phase, error_code) == ("", "")
    assert any("_event_failure_attribution" in r.getMessage() and r.levelname == "WARNING"
               for r in caplog.records), caplog.records


def test_event_failure_attribution_tolerates_missing_column(monkeypatch):
    import src.domains.runtime.event_store as es
    monkeypatch.setattr(es, "_events_column_exists", lambda *a, **k: False)
    _insert_event(80703, failure_info="{}")
    with db_lock:
        assert service._event_failure_attribution(db.cursor(), 80703) == ("", "")


def test_event_failure_phase_delegates_to_attribution():
    _insert_event(80704, failure_info=json.dumps({"phase": "stalled"}))
    with db_lock:
        assert service._event_failure_phase(db.cursor(), 80704) == "stalled"


def test_error_code_only_attribution_survives_cascade_converge():
    _insert_event(80705, status="running", failure_info=json.dumps({
        "error_code": cascade.ERROR_CODE_CASCADE_CONVERGE,
        "original_report_missing": True,
    }))
    _insert_task("task-8070-a", 80705, status="completed")
    res = service.converge_event_to_task("task-8070-a")
    assert res["status"] == "converged"
    row = _event(80705)
    info = json.loads(row[3]) if row[3] else {}
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("original_report_missing") is False


def test_cascade_terminal_restores_error_code_only_attribution():
    _insert_event(80706, status="running", failure_info=json.dumps({
        "error_code": cascade.ERROR_CODE_CASCADE_CONVERGE,
    }))
    with db_lock:
        c = db.cursor()
        ok = service._cascade_event_terminal(
            c, 80706, "failed", exit_code=1, triggered_by="test8070",
            task_status="failed", task_id="task-8070-b", ignore_backoff=True)
        db.commit()
    assert ok
    row = _event(80706)
    info = json.loads(row[3]) if row[3] else {}
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE


# ---------------------------------------------------------------- a2a duplicate_key
class TestA2AFingerprintDuplicateRestored(A2AGuardTestBase):

    def _body(self, agent="coding", context="Issue #8070 duplicate_key 恢复"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": "",
                "context": context,
            },
        }

    def test_completed_fingerprint_duplicate_returns_degraded_duplicate_key(self, monkeypatch):
        import src.domains.runtime.a2a_dispatch_idempotency as idem
        client = self._setup()
        monkeypatch.setattr(
            idem, "find_fingerprint_duplicate",
            lambda *a, **k: {"seq": 80710, "status": "completed"})
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("dedup_kind") == "duplicate_key", data
        assert data.get("already_dispatched") is True, data
        assert data.get("idempotent") is True, data
        assert data.get("existing_seq") == 80710, data

    def test_force_skips_fingerprint_duplicate_lookup(self, monkeypatch):
        import src.domains.runtime.a2a_dispatch_idempotency as idem
        called = {"n": 0}

        def _spy(*a, **k):
            called["n"] += 1
            return {"seq": 80711, "status": "completed"}

        client = self._setup()
        monkeypatch.setattr(idem, "find_fingerprint_duplicate", _spy)
        body = self._body()
        body["force"] = True
        resp = client.post("/api/a2a", json=body)
        assert resp.status_code == 200, resp.text
        assert called["n"] == 0, "force=True 时不得走 fingerprint duplicate 查找"