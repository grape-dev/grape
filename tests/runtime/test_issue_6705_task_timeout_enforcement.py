"""Issue #6705：hwcloud 任务超时执法——服务端巡检 / 心跳存活有界升级 / 根因。

覆盖点（对齐 Spec 验收）：
1. 服务端巡检按 started_at + total_budget 独立收口 running 任务，不依赖引擎事件；
2. 未超预算的任务不被误杀，显式预算优先；
3. 心跳存活但无有效进展超 exemption_max 的任务有界升级后收口；
4. 心跳存活且仍有有效进展的长任务不被误杀；
5. 终态诊断与事件 failure_info 都带 root_cause，timeout / death 可区分。
"""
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
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import timeout_policy as tp
from src.domains.runtime.agents import failure_info as fi

RK = "gitcode:issue6705/timeout"
SEQ_BASE = 95350
RT = 67051


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "RUNTIME_NO_PROGRESS_REPEAT_WINDOW",
              "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
              "RUNTIME_TASK_TIMEOUT", "RUNTIME_TASK_TOTAL_BUDGET",
              "RUNTIME_TOTAL_BUDGET", "HEARTBEAT_ENFORCE_AFTER",
              "RUNTIME_TASK_TIMEOUT_SWEEP_MODE",
              "GRAPE_TASK_TIMEOUT_CONFIG", "RUNTIME_STALE_WINDOW",
              "RUNTIME_HEARTBEAT_INTERVAL"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i6705_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i6705_%'", ()),
            ("DELETE FROM autopilot_executions WHERE agent_task_id LIKE 't_i6705_%'", ()),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 100)),
            ("DELETE FROM agent_runtimes WHERE id=?", (RT,)),
        ):
            c.execute(sql, args)
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime(rid=RT, busy=1, status="online"):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col, ddl in (("busy_slots", "INTEGER DEFAULT 0"),
                         ("max_concurrent", "INTEGER DEFAULT 4"),
                         ("worker_version", "TEXT DEFAULT ''")):
            if col not in cols:
                c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN {col} {ddl}")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "busy_slots, max_concurrent, last_seen_at, worker_version) "
            "VALUES (?,?,?,?,1,1,?,?,?,'')",
            (rid, f"rt-{rid}", 0, status, busy, 4, _iso_ago(0)))
        db.commit()


def _seed_task(tid, seq, started_secs_ago=900, status="running", errors=None,
               env_extra="{}", skill="coding", agent_type="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, skill, event_seq, started_at, errors) "
            "VALUES (?,?,?,?,?,?, 'x', '', '{}', ?, ?, ?, ?, ?)",
            (tid, "sess-" + tid, RT, RK, agent_type, status, env_extra, skill, seq,
             _iso_ago(started_secs_ago), json.dumps(errors) if errors is not None else None))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'coding','running','A2A: → coding','')",
            (seq, RK, "a2a_event"))
        db.commit()


def _seed_messages(tid, specs):
    """specs: [(type, secs_ago), ...] —— 按列表顺序写 seq（尾部即最新）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, "
                "created_at) VALUES (?,?,?,?,?, 'x', ?)",
                (tid, i, typ, "bash" if typ == "tool_use" else "", "{}", _iso_ago(ago)))
        db.commit()


def _row(tid):
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT status, started_at, errors FROM agent_tasks WHERE id=?",
                         (tid,)).fetchone()


def _seed_exec(tid, exec_id=None, status="running", started_secs_ago=3600):
    exec_id = exec_id or (SEQ_BASE + 90)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE id=?", (exec_id,))
        c.execute(
            "INSERT INTO autopilot_executions (id, task_id, agent_task_id, status, a2a_seq, "
            "started_at, created_at) VALUES (?,?,?,?,?,?,?)",
            (exec_id, 0, tid, status, exec_id, _iso_ago(started_secs_ago),
             _iso_ago(started_secs_ago)))
        db.commit()
    return exec_id


def _diag(raw, code):
    for e in json.loads(raw or "[]"):
        if isinstance(e, dict) and e.get("error_code") == code:
            return e
    return None


class TestServerTimeoutSweep:
    def test_default_mode_enforces_timeout(self):
        tid, seq = "t_i6705_default", SEQ_BASE + 6
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=8000)
        assert scheduler._sweep_task_timeout(now_epoch=time.time()) >= 1
        row = _row(tid)
        assert row[0] == "timeout_failed"
        assert _diag(row[2], "TASK_TIMEOUT")["root_cause"] == tp.ROOT_CAUSE_TIMEOUT

    def test_over_budget_running_task_finalized_as_timeout(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT_SWEEP_MODE", "enforce")
        tid, seq = "t_i6705_timeout", SEQ_BASE + 1
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=8000)
        assert scheduler._sweep_task_timeout(now_epoch=time.time()) >= 1
        row = _row(tid)
        assert row[0] == "timeout_failed"
        diag = _diag(row[2], "TASK_TIMEOUT")
        assert diag["root_cause"] == tp.ROOT_CAUSE_TIMEOUT
        assert diag["elapsed_sec"] >= diag["total_budget"]
        assert diag["total_budget"] > 0

    def test_within_budget_task_left_running(self):
        tid, seq = "t_i6705_within", SEQ_BASE + 2
        _seed_task(tid, seq, started_secs_ago=600)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        assert _row(tid)[0] == "running"

    def test_explicit_total_budget_task_env_wins(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT_SWEEP_MODE", "enforce")
        tid, seq = "t_i6705_env_budget", SEQ_BASE + 3
        _seed_task(tid, seq, started_secs_ago=300,
                   env_extra=json.dumps({"RUNTIME_TASK_TIMEOUT": "100",
                                         "RUNTIME_TASK_TOTAL_BUDGET": "120"}))
        assert scheduler._sweep_task_timeout(now_epoch=time.time()) >= 1
        row = _row(tid)
        assert row[0] == "timeout_failed"
        assert _diag(row[2], "TASK_TIMEOUT")["total_budget"] == 120

    def test_optimistic_started_at_guard_blocks_superseded_execution(self):
        tid, seq = "t_i6705_guard", SEQ_BASE + 4
        _seed_task(tid, seq, started_secs_ago=8000)
        diag = {"error_code": "TASK_TIMEOUT", "root_cause": "timeout", "task_id": tid}
        assert scheduler._finalize_task_timeout(tid, "2000-01-01T00:00:00+00:00", diag) is False
        assert _row(tid)[0] == "running"

    def test_shadow_mode_observes_without_finalizing(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT_SWEEP_MODE", "shadow")
        tid, seq = "t_i6705_shadow", SEQ_BASE + 5
        _seed_task(tid, seq, started_secs_ago=8000)
        scheduler._sweep_task_timeout(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "running"
        assert _diag(row[2], "TASK_TIMEOUT_SHADOW")["root_cause"] == "timeout"


class TestHeartbeatAliveEscalation:
    def test_heartbeat_alive_no_progress_escalates_then_redispatches(self):
        """Issue #7159：确认轮次用尽后先重派，不再在这一步直接收口。"""
        tid, seq = "t_i6705_hb_escalate", SEQ_BASE + 10
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=2400)
        # 有效进展在 2400s 前，之后只有心跳 → 心跳存活但无产出。
        _seed_messages(tid, [("text", 2400), ("heartbeat", 30)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "running"
        diag = _diag(row[2], "NO_PROGRESS_HEARTBEAT_ALIVE")
        assert diag["root_cause"] == tp.ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE
        assert diag["effective_progress_sec"] >= diag["exemption_max_sec"]
        _seed_messages(tid, [("text", 2400), ("heartbeat", 30)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "queued"
        requeue = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert requeue["root_cause"] == tp.ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE

    def test_heartbeat_alive_no_progress_finalizes_when_requeue_budget_spent(self):
        """重派预算用尽才收口：终态根因与 reason 口径不变。"""
        tid, seq = "t_i6705_hb_finalize", SEQ_BASE + 13
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=2400,
                   errors=[{"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid}])
        _seed_messages(tid, [("text", 2400), ("heartbeat", 30)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        _seed_messages(tid, [("text", 2400), ("heartbeat", 30)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _row(tid)
        assert row[0] == "failed"
        final = _diag(row[2], "NO_PROGRESS_FAILED")
        assert final["root_cause"] == tp.ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE
        assert final["reason"] == "heartbeat_alive_no_progress"

    def test_heartbeat_alive_with_effective_progress_not_killed(self):
        tid, seq = "t_i6705_hb_progress", SEQ_BASE + 11
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=2400)
        _seed_messages(tid, [("tool_use", 60), ("heartbeat", 30)])
        for _ in range(3):
            scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        assert _row(tid)[0] == "running"

    def test_heartbeat_alive_within_exemption_not_killed(self, monkeypatch):
        monkeypatch.setenv("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS", "1200")
        tid, seq = "t_i6705_hb_within", SEQ_BASE + 12
        _seed_runtime()
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900), ("heartbeat", 30)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        assert _row(tid)[0] == "running"
        assert _diag(_row(tid)[2], "NO_PROGRESS_HEARTBEAT_ALIVE") is None


class TestRootCause:
    def test_explicit_root_cause_passthrough_and_timeout_mapping(self):
        assert fi.classify_root_cause({"root_cause": "timeout"}) == "timeout"
        assert fi.classify_root_cause({"root_cause": "worker_death"}) == "worker_death"
        assert fi.classify_root_cause({"completion_reason": "timeout"}) == "timeout"
        assert fi.classify_root_cause({"finish_reason": "timeout"}) == "timeout"
        assert fi.classify_root_cause({"phase": "timeout"}) == "timeout"
        assert fi.classify_root_cause({"root_cause": "bogus"}) != "bogus"

    def test_compensation_failure_info_carries_root_cause(self):
        info = fi.failure_info_for_compensation(
            task_status="timeout_failed",
            errors=[{"error_code": "TASK_TIMEOUT", "root_cause": "timeout"}],
            result="task timed out", exit_code=-1)
        assert info["root_cause"] == "timeout"
        parsed = fi.parse_failure_info(fi.failure_info_json(info))
        assert parsed["root_cause"] == "timeout"
        assert fi.classify_root_cause(parsed) == "timeout"

    def test_policy_env_injects_total_budget_and_root_cause_enum(self):
        env = {}
        pol = tp.apply_policy_env(env, task={"skill": "coding"})
        assert pol is not None
        assert env["RUNTIME_TASK_TOTAL_BUDGET"] == str(int(round(pol["total_budget"])))
        assert tp.normalize_root_cause("timeout") == "timeout"
        assert tp.normalize_root_cause("nonsense") == ""

    def test_shadow_diagnostic_root_cause_not_trusted(self):
        # shadow 只观测不落终态，任务随后真实失败不得被它误归因为 timeout。
        info = fi.failure_info_for_exit(
            errors=[{"error_code": "TASK_TIMEOUT_SHADOW", "root_cause": "timeout"}],
            result="", exit_code=1)
        assert info.get("root_cause") != "timeout"

    def test_settled_timeout_root_cause_trusted(self):
        info = fi.failure_info_for_exit(
            errors=[{"error_code": "TASK_TIMEOUT", "root_cause": "timeout"}],
            result="", exit_code=-1)
        assert info["root_cause"] == "timeout"

    def test_fake_completion_passes_through_root_cause(self):
        info = fi.failure_info_for_exit(
            errors=[{"error_code": "TASK_TIMEOUT", "root_cause": "timeout"}],
            result="", exit_code=0, fake_completion=True)
        assert info["root_cause"] == "timeout"


class TestWorkerOfflineRootCause:
    def test_offline_death_finalizes_with_worker_death_root_cause(self):
        tid, seq = "t_i6705_offline", SEQ_BASE + 20
        _seed_runtime(status="offline")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET last_seen_at=? WHERE id=?",
                      (_iso_ago(3600), RT))
            db.commit()
        _seed_task(tid, seq, started_secs_ago=3600)
        _seed_exec(tid)
        scheduler._reap_zombie_executions()
        row = _row(tid)
        assert row[0] == "failed"
        diag = _diag(row[2], "WORKER_OFFLINE")
        assert diag["root_cause"] == tp.ROOT_CAUSE_WORKER_DEATH