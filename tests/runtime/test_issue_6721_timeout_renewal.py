import asyncio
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
from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import timeout_policy as tp
from src.domains.runtime.engine import checkpoint as ckpt
from src.domains.runtime.agents import failure_info as fi

RK = "gitcode:issue6721/timeout"
RT = 67211
SEQ_BASE = 96700


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("RUNTIME_TASK_TIMEOUT", "RUNTIME_TASK_TOTAL_BUDGET",
                "RUNTIME_TOTAL_BUDGET", "RUNTIME_TASK_TIMEOUT_SWEEP_MODE",
                "RUNTIME_QA_NODE_ACTION", "RUNTIME_QA_ACTION",
                "AGENT_SILENT_EXTEND_CAP", "AGENT_SILENT_LIMIT",
                "AGENT_SILENT_WINDOW", "RUNTIME_TIMEOUT_TIER",
                "GRAPE_TASK_TIMEOUT_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i6721_%'")
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i6721_%'")
        c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?",
                  (SEQ_BASE, SEQ_BASE + 100))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        db.commit()
    for tid in ("t_i6721_worker",):
        ckpt.clear_activity(tid)


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
            "installed, last_seen_at, worker_version) VALUES (?,?,?,?,1,1,?,'')",
            (RT, f"rt-{RT}", 0, "online", _iso_ago(0)))
        db.commit()


def _seed_task(tid, seq, *, started_secs_ago=4000, agent_type="qa", skill="pr",
               event_type="pull_request_opened", issue_id="", env_extra=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, status, prompt, cwd, skill_files, env_extra, skill, "
            "event_seq, started_at, event_type, issue_id) "
            "VALUES (?,?,?,?,?,?, 'x', '', '{}', ?, ?, ?, ?, ?, ?)",
            (tid, "sess-" + tid, RT, RK, agent_type, "running",
             json.dumps(env_extra or {}), skill, seq,
             _iso_ago(started_secs_ago), event_type, issue_id))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
            "summary, result, issue_id) VALUES (?,?,?,?, 'running', 'A2A: → qa', '', ?)",
            (seq, RK, event_type, agent_type, issue_id or ""))
        db.commit()


def _seed_message(tid, typ, secs_ago):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COALESCE(MAX(seq), 0) FROM task_messages WHERE task_id=?",
                  (tid,))
        seq = (c.fetchone() or (0,))[0] + 1
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, input_json, "
            "content, created_at) VALUES (?,?,?,?, '{}', 'x', ?)",
            (tid, seq, typ, "bash" if typ == "tool_use" else "", _iso_ago(secs_ago)))
        db.commit()


def _row(tid):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _diag(raw, code):
    for entry in json.loads(raw or "[]"):
        if isinstance(entry, dict) and entry.get("error_code") == code:
            return entry
    return None


class TestTimeoutSweepRenewal:
    def test_progress_before_base_deadline_keeps_qa_running(self):
        tid, seq = "t_i6721_prebase", SEQ_BASE + 1
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=4000)
        _seed_message(tid, "text", 500)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        assert _row(tid)[0] == "running"

    def test_progress_near_base_deadline_gets_full_silent_window(self):
        tid, seq = "t_i6721_near", SEQ_BASE + 2
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=5000)
        _seed_message(tid, "tool_use", 201)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        assert _row(tid)[0] == "running"

    def test_progress_beyond_renewal_cap_is_finalized(self):
        tid, seq = "t_i6721_capped", SEQ_BASE + 3
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=8000)
        _seed_message(tid, "tool_use", 100)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "timeout_failed"
        diag = _diag(row[1], "TASK_TIMEOUT")
        assert diag["renewal_cap"] == tp.tier_max_task_timeout()
        assert diag["renewed_task_timeout"] == tp.tier_max_task_timeout()
        assert diag["renewal_count"] >= 1
        assert diag["last_effective_progress_at"]

    def test_no_progress_qa_finalized_at_base_deadline(self):
        tid, seq = "t_i6721_static", SEQ_BASE + 4
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=4000)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "timeout_failed"
        diag = _diag(row[1], "TASK_TIMEOUT")
        assert diag["renewal_count"] == 0
        assert diag["renewed_task_timeout"] == 3600
        assert diag["completed_nodes"] == []
        info = fi.failure_info_for_compensation(
            task_status="timeout_failed", errors=json.loads(row[1] or "[]"),
            result="", exit_code=-1)
        assert info["renewal_count"] == 0
        assert info["completed_nodes"] == []
        parsed = fi.parse_failure_info(fi.failure_info_json(info))
        assert parsed["renewal_count"] == 0
        assert parsed["completed_nodes"] == []

    def test_timeout_snapshot_records_progress_and_nodes(self):
        tid, seq = "t_i6721_snapshot", SEQ_BASE + 5
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=4000, issue_id="#6721")
        _seed_message(tid, "text", 3900)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result, issue_id, completed_at) "
                "VALUES (?,?,?,'coding','completed','done','', '#6721', ?)",
                (seq - 1, RK, "a2a_event", _iso_ago(4000)))
            db.commit()
        scheduler._sweep_task_timeout(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "timeout_failed"
        diag = _diag(row[1], "TASK_TIMEOUT")
        assert diag["last_effective_progress_at"]
        assert diag["completed_nodes"] == ["coding"]
        errors = json.loads(row[1] or "[]")
        info = fi.failure_info_for_compensation(
            task_status="timeout_failed", errors=errors, result="timed out",
            exit_code=-1)
        assert info["last_effective_progress_at"] == diag["last_effective_progress_at"]
        assert info["completed_nodes"] == ["coding"]
        assert info["renewal_count"] == diag["renewal_count"]
        assert info["renewal_cap"] == diag["renewal_cap"]
        assert info["renewed_task_timeout"] == diag["renewed_task_timeout"]
        parsed = fi.parse_failure_info(fi.failure_info_json(info))
        assert parsed["last_effective_progress_at"] == diag["last_effective_progress_at"]
        assert parsed["completed_nodes"] == ["coding"]
        assert parsed["renewal_count"] == diag["renewal_count"]
        assert parsed["renewal_cap"] == diag["renewal_cap"]
        assert parsed["renewed_task_timeout"] == diag["renewed_task_timeout"]

    def test_comment_action_renews_to_tier_max_not_total_budget(self):
        tid, seq = "t_i6721_comment", SEQ_BASE + 6
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=7000, event_type="issue_comment")
        _seed_message(tid, "tool_use", 100)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        assert _row(tid)[0] == "running"

    def test_production_qa_action_env_drives_standard_tier(self):
        from src.domains.runtime.pipeline.event_pipeline import build_task_env
        env = build_task_env(RK, "qa", "#6721", event_type="issue_comment")
        assert env.get("RUNTIME_QA_NODE_ACTION") == tp.QA_ACTION_COMMENT
        tid, seq = "t_i6721_env", SEQ_BASE + 7
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=5000, env_extra=env)
        _seed_message(tid, "tool_use", 600)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "timeout_failed"
        assert _diag(row[1], "TASK_TIMEOUT")["renewed_task_timeout"] <= 5000


class TestWorkerTimeoutRenewal:
    def test_worker_timeout_reports_renewal_snapshot_to_failure_info(self, monkeypatch):
        tid, seq = "t_i6721_worker", SEQ_BASE + 20
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=10, agent_type="qa", skill="pr",
                   event_type="a2a_event", issue_id="#6721")
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result, issue_id, completed_at) "
                "VALUES (?,?,?,'coding','completed','done','', '#6721', ?)",
                (seq - 1, RK, "a2a_event", _iso_ago(10)))
            db.commit()
        task = {
            "id": tid,
            "issue_session_id": "isess-6721",
            "agent_session_id": "asess-6721",
            "agent_type": "qa",
            "skill": "pr",
            "repo_key": RK,
            "issue_id": "#6721",
            "event_seq": seq,
            "prompt": "p",
            "cwd": os.getcwd(),
            "env_extra": json.dumps({
                "RUNTIME_TASK_TIMEOUT": "0.03",
                "RUNTIME_TASK_TIMEOUT_RETRIES": "0",
                "RUNTIME_TASK_TOTAL_BUDGET": "0.12",
                "AGENT_SILENT_WINDOW": "0.08",
                "RUNTIME_PROGRESS_POLL_INTERVAL": "0.002",
            }),
        }

        class _Client:
            def __init__(self):
                self.queue = [task]
                self.failed = []

            async def claim(self, rid, **kw):
                return {"task": self.queue.pop(0), "scan_request": False} if self.queue else None

            async def get_tags(self, rid):
                return []

            async def claim_by_tag(self, rid, tag, **kw):
                return None

            async def heartbeat(self, runtime_ids, **kw):
                return {"status": "ok"}

            def heartbeat_offline(self, threshold=0):
                return False

            async def reset_session(self):
                pass

            async def task_start(self, task_id):
                return {"status": "running"}

            async def complete(self, task_id, text, exit_code=0, **kw):
                return {"status": "ok"}

            async def fail(self, task_id, reason, **kw):
                self.failed.append((task_id, reason, kw))
                return {"status": "ok"}

            async def requeue(self, task_id):
                return None

            async def get_task_state(self, task_id):
                return ""

        async def _fake_execute(client, t, engine_name=""):
            ckpt.record_activity(tid, phase="tool_use")
            await asyncio.sleep(1)

        monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
        monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)
        client = _Client()

        async def _run():
            await agent_mod._run_loop(client, [4], poll_interval=0.001,
                                      heartbeat_interval=999, max_concurrent=20)

        try:
            asyncio.run(asyncio.wait_for(_run(), timeout=1.0))
        except asyncio.TimeoutError:
            pass
        assert len(client.failed) == 1
        _tid, reason, kw = client.failed[0]
        assert "task timed out after" in reason
        assert "renewal_count=" in reason
        assert "last_effective_progress_at=" in reason
        assert kw.get("error_code") == "TASK_TIMEOUT"
        from src.domains.runtime.engine import service
        service.fail_task(_tid, reason, exit_code=-1,
                          error_code=kw.get("error_code"),
                          task_errors=kw.get("task_errors"))
        with db_lock:
            c = db.cursor()
            ev_row = c.execute(
                "SELECT status, failure_info FROM events WHERE seq=?",
                (seq,)).fetchone()
        assert ev_row and ev_row[0] == "failed"
        info = fi.parse_failure_info(ev_row[1])
        assert info["renewal_count"] >= 1
        assert info["last_effective_progress_at"]
        assert info["completed_nodes"] == ["coding"]


class TestFailureInfoAndMetric:
    def test_metric_counts_real_sweep_timeout_failed_status(self):
        from src.domains.insight.observability import metric_rollup as mr
        tid, seq = "t_i6721_metric", SEQ_BASE + 40
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=4000)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "timeout_failed"
        assert "timed out after" not in (row[1] or "")
        end = datetime.now(timezone.utc)
        start = end - timedelta(minutes=2)
        out = mr.compute_bucket(start, end)
        got = out.get(f"repo:{RK}", {}).get("task_timeout")
        assert got is not None and got[0] >= 1.0
