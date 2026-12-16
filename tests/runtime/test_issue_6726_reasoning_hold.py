"""Issue #6726：reasoning 持续流式不得走 REQUEUE → EXHAUSTED → FAILED。

现场 seq=223417 / task=t_ceb8f9b64d49：有效进展 271.55s（阈值 90s 档、豁免上限 270s），
reasoning 仍在流式、runtime 心跳存活，却被 NO_PROGRESS_REQUEUE → EXHAUSTED → FAILED 判死。
本用例锁定：reasoning_active=true 时只留诊断，不计 requeues；真挂起（无心跳 + 无工具活动
+ 无 reasoning）才按重派上限收口。
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.engine import scheduler  # noqa: E402

_RK = "gitcode:issue6726/reasoning-hold"
_SEQ = 96726
_RT = 67261


@pytest.fixture(autouse=True)
def _clean_6726(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i6726_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i6726_%'", ()),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (_SEQ, _SEQ + 100)),
            ("DELETE FROM agent_runtimes WHERE id=?", (_RT,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime(last_seen_secs_ago=0):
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
            "VALUES (?,?,?, 'online',1,1,1,4,?,'')",
            (_RT, f"rt-{_RT}", 0, _iso_ago(last_seen_secs_ago)))
        db.commit()


def _seed_task(tid, seq, started_secs_ago=900, errors=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "started_at, errors) VALUES (?,?,?,?,?, 'autopilot_event','running','x','','{}',"
            "'{}',?,?,?,?)",
            (tid, "sess-" + tid, _RT, _RK, "coding", seq, "coding",
             _iso_ago(started_secs_ago), json.dumps(errors) if errors is not None else None))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?, 'autopilot_event','coding','running','A2A: → coding','')", (seq, _RK))
        db.commit()


def _seed_messages(tid, specs):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, spec in enumerate(specs, start=1):
            typ, ago = spec[0], spec[1]
            inp = spec[2] if len(spec) > 2 else "{}"
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, created_at) "
                "VALUES (?,?,?,?,?,'x',?)",
                (tid, i, typ, "bash" if typ == "tool_use" else "", inp, _iso_ago(ago)))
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


def test_reasoning_streaming_beyond_exemption_held(monkeypatch):
    """回放 seq=223417：阈值 90s、豁免 270s、有效进展 271s、reasoning 仍在流式、心跳存活。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "90")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    _seed_runtime(last_seen_secs_ago=10)
    tid, seq = "t_i6726_held", _SEQ + 1
    _seed_task(tid, seq, started_secs_ago=722)
    _seed_messages(tid, [("text", 271), ("heartbeat", 10), ("reasoning", 5)])

    for _ in range(3):
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0

    row = _task_row(tid)
    assert row[0] == "running" and row[1] is not None
    codes = _codes(row[2])
    assert "NO_PROGRESS_REQUEUE" not in codes
    assert "NO_PROGRESS_EXHAUSTED" not in codes
    assert "NO_PROGRESS_FAILED" not in codes
    diag = _diag(row[2], "NO_PROGRESS_REASONING_HELD")
    assert diag["stall_kind"] == "reasoning_idle_exhausted"
    assert diag["reasoning_active"] is True


def test_reasoning_active_with_repeated_steps_not_requeued(monkeypatch):
    """reasoning 窗内流式 + 8 步同指纹工具：reasoning_active 为唯一豁免，只写 IDLE 诊断、不重派。

    指纹重复步（#3741）在 reasoning 仍流式时让位于任务总时长预算，否则长推理流会被
    NO_PROGRESS_REQUEUE 误杀。
    """
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "90")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    _seed_runtime(last_seen_secs_ago=5)
    tid, seq = "t_i6726_rep", _SEQ + 3
    _seed_task(tid, seq, started_secs_ago=400)
    inp = '{"command": "sleep 115; tail -5 /tmp/x.log"}'
    specs = [("text", 100), ("heartbeat", 5), ("reasoning", 5)]
    specs += [("tool_use", 100 + i, inp) for i in range(8)]
    _seed_messages(tid, specs)

    for _ in range(3):
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0

    row = _task_row(tid)
    assert row[0] == "running" and row[1] is not None
    codes = _codes(row[2])
    assert "NO_PROGRESS_REQUEUE" not in codes
    assert "NO_PROGRESS_REASONING_IDLE" in codes
    assert "NO_PROGRESS_REASONING_HELD" not in codes


def test_true_hang_without_reasoning_still_finalizes(monkeypatch):
    """真挂起三条件齐备（无心跳 + 无工具活动 + 无 reasoning）→ 上限耗尽收口 failed。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    _seed_runtime(last_seen_secs_ago=0)
    tid, seq = "t_i6726_hang", _SEQ + 2
    prior = [{"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid,
              "silent_sec": 900, "threshold": 60.0, "attempt": 1, "limit": 1}]
    _seed_task(tid, seq, started_secs_ago=900, errors=prior)
    _seed_messages(tid, [("text", 900)])

    scheduler._sweep_no_progress_tasks(now_epoch=time.time())

    row = _task_row(tid)
    assert row[0] == "failed"
    codes = _codes(row[2])
    assert codes.count("NO_PROGRESS_REQUEUE") == 1
    assert codes.count("NO_PROGRESS_EXHAUSTED") == 1
    assert codes.count("NO_PROGRESS_FAILED") == 1
    assert "NO_PROGRESS_REASONING_HELD" not in codes