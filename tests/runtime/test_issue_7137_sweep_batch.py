"""Issue #7137：no-progress sweeper 锁外批量取数。

回归点：
- ``task_activity.collect_task_timestamps`` 的批量聚合与逐任务
  ``progress_timestamps`` / ``last_heartbeat_epoch`` 同口径（一次映射错位就会把心跳
  当活动、把活动当心跳，停滞判定整批走偏）；
- sweeper 对干净任务走批量结果、不再逐任务进 task_messages 单查；
- 单任务读超护栏即本轮跳过并打点，不把整批扫描拖过 db_lock 预算。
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
from src.domains.runtime.engine import task_activity as ta

RK = "gitcode:issue7137/sweep-batch"
SEQ_BASE = 97137
PREFIX = "t_i7137_"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "RUNTIME_NO_PROGRESS_REPEAT_WINDOW", "GRAPE_TASK_TIMEOUT_CONFIG",
              scheduler._NO_PROGRESS_TASK_QUERY_BUDGET_ENV):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id LIKE ?", (PREFIX + "%",))
        c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (PREFIX + "%",))
        c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 100))
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(tid, seq, started_secs_ago=900, runtime_id=0):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "started_at, errors) VALUES (?,?,?,?, 'coding', 'autopilot_event', 'running', "
            "'x', '', '{}', '{}', ?, 'coding', ?, NULL)",
            (tid, "sess-" + tid, runtime_id, RK, seq, _iso_ago(started_secs_ago)))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'coding','running','A2A: → coding','')",
            (seq, RK, "autopilot_event"))
        db.commit()


def _seed_messages(tid, specs):
    """specs: [(type, tool, input_json, secs_ago), ...]，seq 按列表顺序从 1 递增。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, tool, inp, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, "
                "created_at) VALUES (?,?,?,?,?,'x',?)",
                (tid, i, typ, tool, inp, _iso_ago(ago)))
        db.commit()


def _status(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]


def test_batch_timestamps_match_per_task_reads():
    tid = PREFIX + "eq"
    _seed_task(tid, SEQ_BASE + 1)
    _seed_messages(tid, [
        ("text", None, None, 300),
        ("heartbeat", None, None, 30),
        ("reasoning", None, None, 20),
        ("tool_use", "bash", "{}", 10),
        ("tool_result", "bash", "{}", 8),
    ])
    with db_lock:
        c = db.cursor()
        batch = ta.collect_task_timestamps(c, [tid])
        ts = ta.progress_timestamps(c, tid)
        hb = ta.last_heartbeat_epoch(c, tid)
    assert batch is not None
    row = batch[tid]
    assert row["needs_fallback"] is False
    assert abs(row["last_heartbeat_at"] - hb) <= 2
    for key in ("last_activity_at", "last_tool_call_at", "last_reasoning_at",
                "last_effective_progress_at"):
        assert abs(row[key] - ts[key]) <= 2, key
    # 最新工具行是 tool_result → 没有在飞工具
    assert row["tool_open_since"] is None


def test_sweep_uses_batch_and_skips_per_task_reads(monkeypatch):
    """干净任务必须走批量结果，逐任务单查函数不得被调用。"""
    tid = PREFIX + "clean"
    _seed_task(tid, SEQ_BASE + 2)
    _seed_messages(tid, [("text", None, None, 5)])

    real_collect = ta.collect_task_timestamps
    used = {"batch": False}

    def _spy_collect(cursor, ids, **kw):
        used["batch"] = True
        return real_collect(cursor, ids, **kw)

    def _boom(*a, **k):
        raise AssertionError("per-task task_messages read must not run for clean batch")

    monkeypatch.setattr(ta, "collect_task_timestamps", _spy_collect)
    monkeypatch.setattr(ta, "progress_timestamps", _boom)
    monkeypatch.setattr(ta, "last_heartbeat_epoch", _boom)

    scheduler._sweep_no_progress_tasks(now_epoch=time.time())
    assert used["batch"] is True
    assert _status(tid) == "running"


def test_query_guard_skips_task_and_logs(monkeypatch, caplog):
    tid = PREFIX + "guard"
    _seed_task(tid, SEQ_BASE + 3)
    _seed_messages(tid, [("text", None, None, 900)])
    monkeypatch.setenv(scheduler._NO_PROGRESS_TASK_QUERY_BUDGET_ENV, "0.000000001")

    with caplog.at_level("WARNING"):
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())

    assert _status(tid) == "running"
    hits = [r.getMessage() for r in caplog.records
            if "query budget exceeded" in r.getMessage() and tid in r.getMessage()]
    assert hits, "guard must skip the task and log the elapsed time"