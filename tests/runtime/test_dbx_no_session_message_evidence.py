"""devbox 全链实锤回归：认领后长期静默 ≠ 引擎从未启动。

2026-12-24 在 devbox 全局沙箱链路（runtime 1697 / provider 7c916a22）实测：
该部署的 agent_tasks.runtime_session_id 恒为空（平台所有历史任务实测皆空），
旧判据「runtime_session_id 为空 + 最近 180s 无新 task_messages + 已超 90s」
会把正在干活的任务判成「引擎从未启动」：
- coding 任务 t_a34414150041 在 736s 被误杀（当时已有 131 条消息、PR #50 已开）；
- qa 任务 t_24bec3c0157b 在 580s 被误杀（已有 175 条消息，正在跑门禁 pytest）。

口径修正：判「引擎从未启动」必须同时满足「会话 id 为空」与「从未产生过任何
task_messages」。静默窗口的回收交给普通孤儿/僵死路径（回炉、stale 回收），
不能落「引擎启动失败」硬终态。
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.agents.failure_info import (
    ENGINE_START_FAILURE_ERROR_TYPE, engine_never_started,
)
from src.domains.runtime.engine import sweep_no_session as sns

RT = 9111
SEQ = 91117


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_9111%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_9111%'")
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _seed(tid: str, seconds_ago: float):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
                  "installed, busy_slots, max_concurrent) VALUES (?,?,0,'online',1,1,1,4)",
                  (RT, "devbox-silent-engine"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, attempts) "
            "VALUES (?,?,?,?,'gitcode:9111/repo','coding','issue_opened','running',"
            "'x','','{}','{}','#9111','',?,0)",
            (tid, "sess9111", RT, SEQ, _iso(seconds_ago)))
        c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                  "VALUES (?, 'gitcode:9111/repo', 'issue_opened', 'running')", (SEQ,))
        db.commit()


def _add_message(tid: str, seconds_ago: float):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO task_messages (task_id, seq, type, content, created_at) "
                  "VALUES (?,?,?,?,?)",
                  (tid, 1, "reasoning", "long pytest silence", _iso(seconds_ago)))
        db.commit()


def _status(tid: str) -> str:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()[0]


def test_predicate_requires_both_empty_session_and_no_message():
    assert engine_never_started("", None) is True
    assert engine_never_started("   ", "") is True
    assert engine_never_started("", "2026-12-23T20:11:23+00:00") is False
    assert engine_never_started("ses_123", None) is False


def test_sweeper_keeps_running_task_that_already_reported_messages():
    """有消息 = 引擎拉起过的实证：静默超窗也不能判「引擎启动失败」。"""
    _seed("t_9111a", seconds_ago=300)
    _add_message("t_9111a", seconds_ago=240)  # 最近 180s 窗口外，但确实说过话

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 0, "已有 task_messages 证据的任务不得被判引擎启动失败"
    assert _status("t_9111a") == "running", "静默回收应交给普通孤儿/僵死路径"


def test_sweeper_still_fails_task_with_zero_messages():
    """真正的「认领后从未起引擎」仍必须一次性判死（原语义不回归）。"""
    _seed("t_9111b", seconds_ago=300)

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result_text FROM agent_tasks WHERE id='t_9111b'")
        status, result_text = c.fetchone()
        c.execute("SELECT failure_info FROM events WHERE seq=?", (SEQ,))
        info = c.fetchone()[0] or "{}"
    assert status == "failed"
    assert "runtime_session_id empty" in (result_text or "")
    assert ENGINE_START_FAILURE_ERROR_TYPE in info