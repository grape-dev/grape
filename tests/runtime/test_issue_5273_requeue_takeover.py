import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db as _proc_db, db_lock as _proc_lock
from src.domains.runtime.engine import takeover as svc
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import checkpoint

REPO = "gitcode:issue5273/requeue-takeover"
TASK = "t_i5273_requeue_takeover"
SEQ = 952731
SID = "tkos_i5273"


@pytest.fixture(autouse=True)
def _bind(monkeypatch, tmp_path):
    svc.db, svc.db_lock = _proc_db, _proc_lock
    monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    _wipe()
    yield
    _wipe()


def _wipe():
    with _proc_lock:
        c = _proc_db.cursor()
        for sql, args in (
            ("DELETE FROM takeover_sessions WHERE repo_key=?", (REPO,)),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i5273_%'", ()),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM session_api_tokens WHERE session_key=?", (TASK,)),
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i5273_%'", ()),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        _proc_db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(status="running", started_at=None, agent_type="qa", issue_id="#5273"):
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, status, prompt, cwd, skill_files, env_extra, skill, issue_id, "
            "event_seq, started_at, errors, attempts, created_at) "
            "VALUES (?,?,?,?,?,?, 'x', '', '{}', '{}', 'qa-cli-1', ?, ?, ?, NULL, 1, ?)",
            (TASK, "sess-" + TASK, 3, REPO, agent_type, status, issue_id, SEQ,
             started_at if started_at is not None else _iso_ago(900), _iso_ago(900)))
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?,?,'A2A: → qa','')",
            (SEQ, REPO, "a2a_event", issue_id, agent_type, "running"))
        _proc_db.commit()


def _seed_active_takeover(generation=1):
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(
            "INSERT INTO takeover_sessions (id, active_key, task_id, event_seq, repo_key, "
            "issue_id, agent_type, user_id, username, status, created_at, updated_at, "
            "generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (SID, f"ak:{SID}", TASK, SEQ, REPO, "#5273", "qa", "1", "tester",
             "active", _iso_ago(10), _iso_ago(10), generation))
        _proc_db.commit()


def _row(sql, args=()):
    with _proc_lock:
        return _proc_db.cursor().execute(sql, args).fetchone()


class TestTerminateForRequeue:
    def test_aborts_takeover_revokes_and_broadcasts(self):
        _seed_task()
        _seed_active_takeover()
        ck = checkpoint.TaskCheckpoint(TASK, interval=1e9)
        ck.feed("text", "half-done draft")
        ck.flush()

        out = svc.terminate_for_requeue(TASK, reason="no_progress_requeue", actor="test")

        assert out["terminated"] is True
        assert out["takeover_session_id"] == SID
        assert out["generation"] == 2
        row = _row("SELECT status, active_key, generation FROM takeover_sessions WHERE id=?", (SID,))
        assert row[0] == "aborted"
        assert row[1] is None
        assert int(row[2]) == 2
        ev = _row("SELECT event_type, payload, agent_type FROM events "
                  "WHERE repo_key=? AND event_type='takeover'", (REPO,))
        assert ev is not None
        payload = json.loads(ev[1])
        assert payload["action"] == svc.REQUEUE_TERMINATE_ACTION
        assert payload["takeover_session_id"] == SID
        assert payload["generation"] == 2
        assert ev[2] == ""
        handoff = checkpoint.load_handoff(TASK)
        assert handoff is not None
        assert handoff["source_session_id"] == SID
        assert handoff["reason"] == "no_progress_requeue"

    def test_idempotent_without_active_session(self):
        _seed_task()
        out = svc.terminate_for_requeue(TASK, reason="service_requeue", actor="test",
                                        revoke_worker=False)
        assert out["terminated"] is False
        assert out["takeover_session_id"] == ""
        ev = _row("SELECT payload FROM events WHERE repo_key=? AND event_type='takeover'", (REPO,))
        assert ev is not None
        assert json.loads(ev[0])["action"] == svc.REQUEUE_TERMINATE_ACTION
        assert checkpoint.load_handoff(TASK) is not None
        svc.terminate_for_requeue(TASK, reason="service_requeue", actor="test",
                                  revoke_worker=False)
        cnt = _row("SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type='takeover'", (REPO,))
        assert cnt[0] == 1


class TestScratchHandoffExplicitRead:
    def test_record_and_load_handoff_atomic(self):
        h = checkpoint.record_handoff(TASK, source_task_id=TASK, source_session_id=SID,
                                      reason="takeover", repo_key=REPO, agent_type="qa")
        assert h and h["source_session_id"] == SID
        loaded = checkpoint.load_handoff(TASK)
        assert loaded["reason"] == "takeover"
        assert loaded["source_session_id"] == SID
        assert not os.path.exists(checkpoint.checkpoint_path(TASK) + ".tmp")

    def test_inject_resume_reads_handoff_without_timeout_attempt(self):
        _seed_task()
        ck = checkpoint.TaskCheckpoint(TASK, interval=1e9)
        ck.feed("text", "draft body")
        ck.flush()
        checkpoint.record_handoff(TASK, source_task_id=TASK, source_session_id=SID,
                                  reason="requeue", repo_key=REPO, agent_type="qa")
        task = {"id": TASK}
        env = {}
        prompt, resumed = checkpoint.inject_resume(task, env, "BASE", ck)
        assert resumed is True
        assert env["GRAPE_RESUME_CHECKPOINT"] == ck.path
        assert "handed over" in prompt
        assert "draft body" in prompt


class TestHandoffPersistence:
    def test_old_instance_flush_and_clear_keep_handoff(self):
        _seed_task()
        old_ck = checkpoint.TaskCheckpoint(TASK, interval=1e9)
        checkpoint.record_handoff(TASK, source_task_id=TASK, source_session_id=SID,
                                  reason="no_progress_requeue")
        old_ck.feed("text", "late flush after termination")
        old_ck.flush()
        assert checkpoint.load_handoff(TASK) is not None
        old_ck.clear()
        assert checkpoint.load_handoff(TASK) is not None

    def test_inject_resume_honors_custom_base_dir(self, tmp_path):
        base = str(tmp_path / "custom-ckpts")
        checkpoint.record_handoff(TASK, source_task_id=TASK, source_session_id=SID,
                                  reason="requeue", base_dir=base)
        ck = checkpoint.TaskCheckpoint(TASK, interval=1e9, base_dir=base)
        ck.feed("text", "draft from custom dir")
        ck.flush()
        prompt, resumed = checkpoint.inject_resume({"id": TASK}, {}, "BASE", ck)
        assert resumed is True
        assert "draft from custom dir" in prompt

    def test_audit_events_not_collapsed_across_executions(self):
        _seed_task(status="running", started_at=_iso_ago(900))
        svc.terminate_for_requeue(TASK, reason="requeue", actor="test")
        with _proc_lock:
            _proc_db.cursor().execute(
                "UPDATE agent_tasks SET started_at=? WHERE id=?", (_iso_ago(600), TASK))
            _proc_db.commit()
        svc.terminate_for_requeue(TASK, reason="requeue", actor="test")
        cnt = _row("SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type='takeover'", (REPO,))
        assert cnt[0] == 2


class TestRequeueGate:
    def test_stale_execution_is_not_terminated_or_broadcast(self):
        _seed_task(status="running", started_at=_iso_ago(900))
        _seed_active_takeover()
        out = svc.terminate_for_requeue(TASK, reason="requeue", actor="test",
                                       expected_started_at="different-started-at")
        assert out["terminated"] is False
        assert out["skipped"] == "execution_changed"
        row = _row("SELECT status, generation FROM takeover_sessions WHERE id=?", (SID,))
        assert row[0] == "active"
        assert int(row[1]) == 1
        cnt = _row("SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type='takeover'", (REPO,))
        assert cnt[0] == 0

    def test_no_generation_gate_skips_when_claimed_after_snapshot(self):
        _seed_task(status="running", started_at=_iso_ago(900))
        _seed_active_takeover()
        out = svc.terminate_for_requeue(TASK, reason="requeue", actor="test",
                                        expected_started_at=svc.EXPECT_NO_GENERATION)
        assert out["terminated"] is False
        assert out["skipped"] == "execution_changed"
        row = _row("SELECT status, generation FROM takeover_sessions WHERE id=?", (SID,))
        assert row[0] == "active"
        assert int(row[1]) == 1
        cnt = _row("SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type='takeover'", (REPO,))
        assert cnt[0] == 0

    def test_no_generation_gate_terminates_when_still_unclaimed(self):
        _seed_task(status="dispatched", started_at=_iso_ago(900))
        with _proc_lock:
            _proc_db.cursor().execute(
                "UPDATE agent_tasks SET started_at=NULL WHERE id=?", (TASK,))
            _proc_db.commit()
        out = svc.terminate_for_requeue(TASK, reason="requeue", actor="test",
                                        expected_started_at=svc.EXPECT_NO_GENERATION)
        assert out["skipped"] == ""
        assert checkpoint.load_handoff(TASK) is not None

    def test_safe_entry_swallows_exceptions(self, monkeypatch):
        def _boom(*a, **kw):
            raise RuntimeError("boom")
        monkeypatch.setattr(svc, "terminate_for_requeue", _boom)
        out = svc.terminate_for_requeue_safe(TASK, reason="requeue")
        assert out["terminated"] is False
        assert out["skipped"] == "error"


class TestHandoffConcurrency:
    def test_concurrent_flush_and_record_handoff_keep_handoff(self):
        _seed_task()
        ck = checkpoint.TaskCheckpoint(TASK, interval=1e9)
        errors = []

        def _flusher():
            try:
                for i in range(200):
                    ck.feed("text", f"chunk-{i}")
                    ck.flush()
            except Exception as exc:
                errors.append(exc)

        def _recorder():
            try:
                for i in range(200):
                    checkpoint.record_handoff(
                        TASK, source_task_id=TASK, source_session_id=f"{SID}-{i}",
                        reason="requeue")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_flusher), threading.Thread(target=_recorder)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert checkpoint.load_handoff(TASK) is not None
        with open(checkpoint.checkpoint_path(TASK), "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["task_id"] == TASK
        assert isinstance(data.get("events"), list)
        assert not os.path.exists(checkpoint.checkpoint_path(TASK) + ".tmp")


class TestNoProgressTerminateBeforeWorkspacePreflight:
    def test_terminate_precedes_preflight(self, monkeypatch):
        _seed_task(status="running", started_at=_iso_ago(900))
        _seed_active_takeover()
        order = []

        def _terminate(task_id, **kw):
            order.append("terminate")
            return {"terminated": True}

        def _preflight(**kw):
            order.append("preflight")
            return {"status": "ready", "cwd": "/ws", "missing": []}

        monkeypatch.setattr(svc, "terminate_for_requeue", _terminate)
        monkeypatch.setattr(scheduler, "_requeue_workspace_preflight", _preflight)
        monkeypatch.setattr(scheduler, "_record_requeue_preflight", lambda tid, res: None)
        monkeypatch.delenv("RUNTIME_NO_PROGRESS_TIMEOUT", raising=False)
        monkeypatch.delenv("RUNTIME_NO_PROGRESS_RETRIES", raising=False)

        scheduler._sweep_no_progress_tasks(now_epoch=time.time())

        assert order == ["terminate", "preflight"]
        status = _row("SELECT status FROM agent_tasks WHERE id=?", (TASK,))[0]
        assert status == "queued"
