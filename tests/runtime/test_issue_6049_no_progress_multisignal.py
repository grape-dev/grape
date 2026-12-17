"""Issue #6049：无进展判定多信号回归。

覆盖验收：
- 空入参不作为重复证据（指纹）
- 阈值按 agent_type 覆盖
- 无进展巡检在心跳存活时不误判
"""

import json
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import task_activity as ta
from src.domains.runtime.engine import task_timeout as tt
from src.domains.runtime.engine import no_progress_policy as npp


def test_tool_input_fingerprint_empty_input_not_repeated():
    assert ta._tool_input_fingerprint("bash", "") == ""
    assert ta._tool_input_fingerprint("", "") == ""
    assert ta._tool_input_fingerprint("", json.dumps({})) == ""


def test_tool_input_fingerprint_nonempty_stable():
    a = ta._tool_input_fingerprint("bash", json.dumps({"command": "ls"}))
    b = ta._tool_input_fingerprint("bash", json.dumps({"command": "ls"}))
    assert a == b and a != ""


def test_no_progress_seconds_agent_type_override():
    t = {"agent_type": "coding"}
    cfg = {"agent_defaults": {"coding": {"no_progress_timeout_sec": 1200}}}
    got, _src = tt.no_progress_timeout_sec(t, cfg=cfg)
    assert got == 1200.0


def test_no_progress_seconds_default():
    got, src = tt.no_progress_timeout_sec({}, cfg={})
    assert got == npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC and src == "default"


def test_repeated_tool_steps_empty_input_returns_none():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE task_messages (id INTEGER PRIMARY KEY, task_id TEXT, seq INTEGER, "
        "type TEXT, tool TEXT, input_json TEXT, created_at TEXT)"
    )
    cur = conn.cursor()
    assert ta.repeated_tool_steps(cur, "t1", 600, 8) is None


def test_repeated_tool_steps_detects_repeats():
    import sqlite3
    from datetime import datetime, timezone
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE task_messages (id INTEGER PRIMARY KEY, task_id TEXT, seq INTEGER, "
        "type TEXT, tool TEXT, input_json TEXT, created_at TEXT)"
    )
    cur = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    payload = json.dumps({"command": "ls"})
    for i in range(1, 4):
        cur.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, input_json, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("t2", i, "tool_use", "bash", payload, now),
        )
    got = ta.repeated_tool_steps(cur, "t2", 600, 2)
    assert got is not None
    assert got["repeats"] >= 3

# ── 多信号巡检（AC1/AC2/AC3/AC4） ────────────────────────────────────
from datetime import datetime, timedelta, timezone  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.engine import scheduler  # noqa: E402

_RK = "gitcode:issue6049/no-progress"
_SEQ = 96001
_RT = 60491


@pytest.fixture(autouse=True)
def _clean_6049():
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM task_messages WHERE task_id LIKE 't_i6049_%'",
            "DELETE FROM agent_tasks WHERE id LIKE 't_i6049_%'",
            "DELETE FROM autopilot_executions WHERE id >= 96001 AND id < 96200",
            "DELETE FROM events WHERE seq >= 96001 AND seq < 96200",
            "DELETE FROM agent_runtimes WHERE id=?",
        ):
            try:
                c.execute(sql, (_RT,) if "agent_runtimes" in sql else ())
            except Exception:
                pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM task_messages WHERE task_id LIKE 't_i6049_%'",
            "DELETE FROM agent_tasks WHERE id LIKE 't_i6049_%'",
            "DELETE FROM autopilot_executions WHERE id >= 96001 AND id < 96200",
            "DELETE FROM events WHERE seq >= 96001 AND seq < 96200",
            "DELETE FROM agent_runtimes WHERE id=?",
        ):
            try:
                c.execute(sql, (_RT,) if "agent_runtimes" in sql else ())
            except Exception:
                pass
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime(busy=1, last_seen_secs_ago=0):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col, ddl in (("busy_slots", "INTEGER DEFAULT 0"),
                         ("max_concurrent", "INTEGER DEFAULT 4")):
            if col not in cols:
                c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN {col} {ddl}")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_RT,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "busy_slots, max_concurrent, last_seen_at, worker_version) "
            "VALUES (?,?,?, 'online',1,1,?,4,?,'')",
            (_RT, f"rt-{_RT}", 0, busy, _iso_ago(last_seen_secs_ago)))
        db.commit()


def _seed_task(tid, seq, started_secs_ago=900, agent_type="coding", env_extra="{}"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "started_at, errors) VALUES (?,?,?,?,?, 'autopilot_event','running','x','','{}',?,?, "
            "'coding',?,NULL)",
            (tid, "sess-" + tid, _RT, _RK, agent_type, env_extra, seq, _iso_ago(started_secs_ago)))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?, 'autopilot_event','coding','running','A2A: → coding','')", (seq, _RK))
        db.commit()


def _seed_messages(tid, specs):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, tool, inp, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, created_at) "
                "VALUES (?,?,?,?,?,'x',?)", (tid, i, typ, tool, inp, _iso_ago(ago)))
        db.commit()


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, started_at, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _codes(raw):
    try:
        return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]
    except Exception:
        return []


def _diag(raw, code):
    try:
        for e in json.loads(raw or "[]"):
            if isinstance(e, dict) and e.get("error_code") == code:
                return e
    except Exception:
        pass
    return None


def test_sweep_heartbeat_alive_keeps_running(monkeypatch):
    """AC1：700s 无有效输出但心跳存活（子进程存活）→ 不判无进展。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "0")
    tid, seq = "t_i6049_hb_alive", _SEQ + 1
    _seed_runtime(busy=1, last_seen_secs_ago=0)
    _seed_task(tid, seq, started_secs_ago=900)
    _seed_messages(tid, [("heartbeat", "", "", 5)])
    scheduler._sweep_no_progress_tasks(now_epoch=time.time())
    assert _task_row(tid)[0] == "running"


def test_sweep_true_hang_requeues_and_supersedes(monkeypatch):
    """AC2：无心跳无输出 → 回队一次并 supersede 旧执行。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    tid, seq = "t_i6049_hang", _SEQ + 2
    _seed_runtime(busy=1)
    _seed_task(tid, seq, started_secs_ago=900)
    n = scheduler._sweep_no_progress_tasks(now_epoch=time.time())
    assert n == 1
    row = _task_row(tid)
    assert row[0] == "queued"
    assert row[1] is None  # 旧执行 superseded
    diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
    assert diag is not None
    assert diag.get("superseded_started_at")


def test_sweep_empty_input_not_repeated(monkeypatch):
    """AC3：截断名 + 空入参的连续调用不判 repeated_step。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "0")
    tid, seq = "t_i6049_empty_inp", _SEQ + 3
    _seed_runtime(busy=1)
    _seed_task(tid, seq, started_secs_ago=900)
    _seed_messages(tid, [("tool_use", "Bash", "", 5) for _ in range(10)])
    scheduler._sweep_no_progress_tasks(now_epoch=time.time())
    row = _task_row(tid)
    assert row[0] == "running"
    assert "NO_PROGRESS_FAILED" not in _codes(row[2])


def test_sweep_agent_type_threshold_prevents_requeue(monkeypatch):
    """AC5：巡检侧接线 —— agent_type 从 SELECT 进入任务视图后，
    agent_defaults[agent_type].no_progress_timeout_sec（dict 形态）宽阈值生效，
    已超全局默认阈值（DEFAULT_NO_PROGRESS_TIMEOUT_SEC，当前 660s）的任务不回炉。"""
    tid, seq = "t_i6049_agent_override", _SEQ + 4
    _seed_runtime(busy=1)
    _seed_task(tid, seq, started_secs_ago=900, agent_type="coding")
    cfg = {"agent_defaults": {"coding": {"no_progress_timeout_sec": 100000}}}
    monkeypatch.setattr(tt, "load_timeout_config", lambda: cfg)
    n = scheduler._sweep_no_progress_tasks(now_epoch=time.time())
    assert n == 0
    row = _task_row(tid)
    assert row[0] == "running"
    assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])
