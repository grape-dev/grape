import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.api import watchdog_redispatch_guard as guard
from src.kernel.db_errors import DB_ERRORS
from src.kernel.session_manager import db, db_lock


TID = "t_8473_local"
REPO = "gitcode:test/issue8473"
SEQ = 8473001
RID = 84731
LOCAL_TASK = {
    "id": TID,
    "status": "running",
    "sandbox_provider": "",
    "runtime_type": "local",
    "runtime_info": "{}",
}
CLOUD_TASK = {
    "id": TID,
    "status": "running",
    "sandbox_provider": "cubesandbox",
    "runtime_type": "cloud",
    "runtime_info": "{}",
}
UNKNOWN_INFO = {
    "error_type": "UnknownTermination",
    "phase": "terminated",
    "message": "SIGTERM(cause=unknown_termination) exit_code=-1 sandbox_id=null",
    "exit_code": -1,
}


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, params in (
            ("DELETE FROM events WHERE seq=?", (SEQ,)),
            ("DELETE FROM agent_tasks WHERE id=?", (TID,)),
            ("DELETE FROM agent_runtimes WHERE id=?", (RID,)),
            ("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'sbx-8473%'", ()),
        ):
            try:
                c.execute(sql, params)
            except DB_ERRORS:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()


def _seed_event(status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status) "
            "VALUES (?, ?, 'a2a_event', ?)",
            (SEQ, REPO, status))
        db.commit()


def _seed_task(status="running", runtime_id=RID):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?, 'sess-8473', ?, ?, 'coding', 'a2a_event', ?, 'x', '', '{}', "
            "'{}', '#8473', 0, 1, 1, 'partial', ?, NULL, NULL, "
            "'2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00', '')",
            (TID, runtime_id, REPO, status, SEQ))
        db.commit()


def _seed_runtime(provider="", runtime_type="local", runtime_info="{}"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
            "last_seen_at, probe_ok_streak, probe_last, provider, runtime_type, "
            "runtime_info) VALUES (?, 'rt-8473', 'online', 1, 1, "
            "'2026-01-01T00:00:00+00:00', 0, '', ?, ?, ?)",
            (RID, provider, runtime_type, runtime_info))
        db.commit()


def _seed_sandbox_record(task_id=TID, sandbox_id="sbx-8473-a"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes (id, issue_id, repo_key, sandbox_id, "
            "provider, provider_id, state, created_at, last_refresh_at, task_id) "
            "VALUES ('rec-8473', '#8473', ?, ?, 'cubesandbox', 'p8473', 'running', "
            "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', ?)",
            (REPO, sandbox_id, task_id))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, exit_code, result_text, errors FROM agent_tasks "
            "WHERE id=?", (TID,)).fetchone()


def _event_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, result FROM events WHERE seq=?", (SEQ,)).fetchone()


def test_local_unknown_termination_not_infra():
    out = guard.classify_infra_failure(UNKNOWN_INFO, exit_code=-1, task=LOCAL_TASK)
    assert out["infra"] is False


def test_daemon_shutdown_local_not_infra():
    info = {"error_type": "DaemonShutdown", "message": "daemon shutdown", "exit_code": -1}
    out = guard.classify_infra_failure(info, exit_code=-1, task=LOCAL_TASK)
    assert out["infra"] is False


def test_explicit_sandbox_evicted_still_infra_for_local_task():
    info = {"error_type": "SandboxEvicted", "message": "evicted", "exit_code": -9}
    out = guard.classify_infra_failure(info, exit_code=-9, task=LOCAL_TASK)
    assert out["infra"] is True
    assert out["cause"] == guard.INFRA_EVICT_CAUSE


def test_oom_and_sigkill_still_infra_for_local_task():
    oom = {"error_type": "ProcessKilled", "message": "suspected OOM (SIGKILL)", "exit_code": -9}
    assert guard.classify_infra_failure(oom, exit_code=-9, task=LOCAL_TASK)["infra"] is True
    killed = {"error_type": "ProcessExitError", "message": "killed by SIGKILL", "exit_code": 1}
    assert guard.classify_infra_failure(killed, exit_code=1, task=LOCAL_TASK)["infra"] is True
    unknown = {"error_type": "UnknownTermination", "message": "gone", "exit_code": -9}
    assert guard.classify_infra_failure(unknown, exit_code=-9, task=LOCAL_TASK)["infra"] is True


def test_explicit_sandbox_evict_text_still_infra_for_local_task():
    info = {"error_type": "UnknownTermination",
            "message": "SIGTERM(cause=sandbox_evict) exit_code=-1", "exit_code": -1}
    out = guard.classify_infra_failure(info, exit_code=-1, task=LOCAL_TASK)
    assert out["infra"] is True
    assert out["cause"] == guard.INFRA_EVICT_CAUSE


def test_unknown_termination_with_cloud_provider_is_infra():
    out = guard.classify_infra_failure(UNKNOWN_INFO, exit_code=-1, task=CLOUD_TASK)
    assert out["infra"] is True
    assert out["cause"] == guard.INFRA_EVICT_CAUSE


def test_unknown_termination_with_cloud_runtime_type_is_infra():
    task = {"id": TID, "status": "running", "sandbox_provider": "",
            "runtime_type": "cloud", "runtime_info": "{}"}
    out = guard.classify_infra_failure(UNKNOWN_INFO, exit_code=-1, task=task)
    assert out["infra"] is True


def test_unknown_termination_with_runtime_info_provider_is_infra():
    task = {"id": TID, "status": "running", "sandbox_provider": "",
            "runtime_type": "local", "runtime_info": json.dumps({"provider_id": "p8473"})}
    out = guard.classify_infra_failure(UNKNOWN_INFO, exit_code=-1, task=task)
    assert out["infra"] is True


def test_unknown_termination_with_failure_sandbox_id_is_infra():
    info = dict(UNKNOWN_INFO, sandbox_id="sbx-8473-failure")
    out = guard.classify_infra_failure(info, exit_code=-1, task=LOCAL_TASK)
    assert out["infra"] is True


def test_unknown_termination_with_cloud_sandbox_record_is_infra(monkeypatch):
    from src.domains.runtime.engine import sandbox_resource as sr
    _seed_sandbox_record()
    requeue_calls = []
    monkeypatch.setattr(sr, "_evict_attempts", lambda task_id: 0)
    monkeypatch.setattr(sr, "_evict_retry_limit", lambda: 2)
    monkeypatch.setattr(sr, "_append_stats", lambda *a, **k: {})
    monkeypatch.setattr(sr, "_requeue_for_infra",
                        lambda *a, **k: requeue_calls.append(1) or True)
    out = sr.handle_task_failure(TID, LOCAL_TASK, failure_info=UNKNOWN_INFO,
                                 error=UNKNOWN_INFO["message"], exit_code=-1)
    assert out == "requeued"
    assert len(requeue_calls) == 1


def test_local_unknown_termination_does_not_requeue(monkeypatch):
    from src.domains.runtime.engine import sandbox_resource as sr
    requeue_calls = []
    stats_calls = []
    monkeypatch.setattr(sr, "_requeue_for_infra",
                        lambda *a, **k: requeue_calls.append(1) or True)
    monkeypatch.setattr(sr, "_append_stats", lambda *a, **k: stats_calls.append(1) or {})
    out = sr.handle_task_failure(TID, LOCAL_TASK, failure_info=UNKNOWN_INFO,
                                 error=UNKNOWN_INFO["message"], exit_code=-1)
    assert out is None
    assert requeue_calls == []
    assert stats_calls == []


def test_cloud_unknown_termination_requeues_within_budget(monkeypatch):
    from src.domains.runtime.engine import sandbox_resource as sr
    requeue_calls = []
    monkeypatch.setattr(sr, "_evict_attempts", lambda task_id: 0)
    monkeypatch.setattr(sr, "_evict_retry_limit", lambda: 2)
    monkeypatch.setattr(sr, "_append_stats", lambda *a, **k: {})
    monkeypatch.setattr(sr, "_requeue_for_infra",
                        lambda *a, **k: requeue_calls.append(1) or True)
    out = sr.handle_task_failure(TID, CLOUD_TASK, failure_info=UNKNOWN_INFO,
                                 error=UNKNOWN_INFO["message"], exit_code=-1)
    assert out == "requeued"
    assert len(requeue_calls) == 1


def test_cloud_unknown_termination_budget_exhausted_boundary(monkeypatch):
    from src.domains.runtime.engine import sandbox_resource as sr
    requeue_calls = []
    monkeypatch.setattr(sr, "_evict_attempts", lambda task_id: 2)
    monkeypatch.setattr(sr, "_evict_retry_limit", lambda: 2)
    monkeypatch.setattr(sr, "_append_stats", lambda *a, **k: {})
    monkeypatch.setattr(sr, "_requeue_for_infra",
                        lambda *a, **k: requeue_calls.append(1) or True)
    out = sr.handle_task_failure(TID, CLOUD_TASK, failure_info=UNKNOWN_INFO,
                                 error=UNKNOWN_INFO["message"], exit_code=-1)
    assert out == "exhausted"
    assert requeue_calls == []


def test_local_unknown_termination_fails_without_sandbox_message():
    from src.domains.runtime.engine import service as svc
    _seed_runtime()
    _seed_event()
    _seed_task()
    svc.fail_task(TID, UNKNOWN_INFO["message"], exit_code=-1)
    row = _task_row()
    assert row[0] == "failed"
    ev = _event_row()
    assert ev[0] != "pending"
    assert "沙箱平台限流" not in (ev[1] or "")
    assert "沙箱平台限流" not in (row[3] or "")


def test_managed_runtime_types_single_source_matches_provider_check():
    from src.domains.runtime.engine import provider_check as pc
    assert guard.MANAGED_RUNTIME_TYPES is pc.MANAGED_RUNTIME_TYPES
    assert pc.normalize_runtime_type("cloud_worker") == "cloud"
    for rt in pc.MANAGED_RUNTIME_TYPES:
        assert guard._task_sandbox_evidence({"runtime_type": rt}) is True
    assert pc.normalize_runtime_type("native") == "local"
    # provider/sandbox_provider is a separate open-ended vocabulary (QA F2):
    # unknown provider names still count as cloud evidence, while the
    # runtime_type dimension shares the provider_check whitelist above.
    assert guard._task_sandbox_evidence({"sandbox_provider": "native"}) is True
    assert guard._task_sandbox_evidence(
        {"sandbox_provider": "local", "runtime_type": "native"}) is False


def test_null_sandbox_id_literal_is_not_evidence():
    for literal in ("null", "none", " NULL "):
        info = dict(UNKNOWN_INFO, sandbox_id=literal)
        out = guard.classify_infra_failure(info, exit_code=-1, task=LOCAL_TASK)
        assert out["infra"] is False


def test_non_callable_sandbox_record_is_not_evidence():
    out = guard.classify_infra_failure(UNKNOWN_INFO, exit_code=-1,
                                       task=LOCAL_TASK, sandbox_record=True)
    assert out["infra"] is False


def test_correct_failed_tasks_degrades_when_cloud_lookup_raises(monkeypatch):
    import sqlite3
    from src.domains.runtime.engine import sandbox_resource as sr
    import src.kernel.db_registry as reg

    class _Cur:
        def __init__(self, sql_raises):
            self.sql_raises = sql_raises

        def execute(self, sql, params=()):
            if self.sql_raises and "grape_t_cloud_sandboxes" in sql:
                raise sqlite3.OperationalError("no such table: grape_t_cloud_sandboxes")
            if "FROM agent_tasks" in sql:
                return _Res([(TID, SEQ, None, RID)])
            return _Res([])

    class _Res:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _Ctx:
        def __init__(self):
            self.cur = _Cur(True)

        def __enter__(self):
            return self.cur

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(reg, "cursor_for", lambda _domain: _Ctx())
    out = sr.correct_failed_tasks(dry_run=True)
    assert isinstance(out, dict)
    assert out.get("corrected", 0) == 0
