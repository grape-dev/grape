"""Issue #5429：事件对话全生命周期可见可控回归。

覆盖：
- /chat/submit 会话级串行门禁（第二条返回 queued + 位次，不并发启动）
- /chat/task/{id}/status 返回 elapsed/reason 与 queued 位次
- 内存缺失时 DB 兜底终态（done/error），新鲜 running 不误判中断
- conv_task_stream 心跳帧 + X-Accel-Buffering: no + DB 兜底终态
"""
import os
import time
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("GRAPE_PIPELINE_MODE", "legacy")

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db
from src.domains.runtime.routes import events as evmod

client = TestClient(app)
_BOT_TOKEN = "bot_conv_5429"
_REPO_KEY = "gitcode:org/test5429"
_uid = None
_headers = {}


def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))


def setup_module():
    global _uid, _headers
    from src.api.db_setup import init_database
    init_database()
    _uid = grape_account_db.create_grape_account("conv5429_user", email=None, password="pwd")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("conv5429_user")
    _headers = {"Authorization": "Bearer " + _jwt_access_token(_uid["id"], _uid["username"])}
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
            "VALUES (?,?,?,?,?,?)",
            (_REPO_KEY, "org", "test5429", "org/test5429", 1, _BOT_TOKEN),
        )
        db.commit()
    user_db.mark_user_repo_join(_uid["id"], _REPO_KEY, is_join=True, is_admin=True)


def teardown_module():
    _clean()
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM event_thread WHERE repo_key=?", (_REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO_KEY,))
        c.execute("DELETE FROM issue_state WHERE repo_key=?", (_REPO_KEY,))
        db.commit()


def _reset_conv_state():
    with evmod._conv_tasks_lock:
        evmod._conv_tasks.clear()
        evmod._conv_active.clear()
        evmod._conv_queues.clear()


@pytest.fixture(autouse=True)
def _isolate():
    _clean()
    _reset_conv_state()
    yield
    _clean()
    _reset_conv_state()


def _seed_event(issue_id="#5429"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, event_type, agent_type, title, issue_id, payload, status, result) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (_REPO_KEY, "issue_opened", "coding", "t5429", issue_id, "{}", "completed", "r"),
        )
        seq = c.lastrowid
        c.execute(
            "INSERT OR REPLACE INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (_REPO_KEY, issue_id, "coding", "coding"),
        )
        db.commit()
    return seq


def _cst_wall(offset_seconds=0):
    """当前时刻的 MySQL CST(+08:00) 墙钟字符串，模拟 MySQL NOW() 写入值。"""
    from datetime import datetime, timedelta, timezone
    tz = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(time.time() + offset_seconds, tz).strftime("%Y-%m-%d %H:%M:%S")


def _insert_thread(seq, task_id, role, content, gen, created_at=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO event_thread (anchor_seq, repo_key, issue_id, agent_type, role, content, created_by, task_id, generate_status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?, COALESCE(?, datetime('now')))",
            (seq, _REPO_KEY, "#5429", "coding", role, content, "", task_id, gen, created_at),
        )
        db.commit()


class TestSerialQueue:
    def test_register_and_finish_queue_order(self):
        for tid in ("t1", "t2", "t3"):
            with evmod._conv_tasks_lock:
                evmod._conv_tasks[tid] = {"status": "queued"}
        assert evmod._conv_register_task(11, "t1") == (True, 0)
        assert evmod._conv_register_task(11, "t2") == (False, 1)
        assert evmod._conv_register_task(11, "t3") == (False, 2)
        assert evmod._conv_queue_position(11, "t2") == 1
        assert evmod._conv_queue_position(11, "t3") == 2
        assert evmod._conv_finish_task(11, "t1") == "t2"
        assert evmod._conv_queue_position(11, "t3") == 1
        assert evmod._conv_finish_task(11, "t2") == "t3"
        assert evmod._conv_finish_task(11, "t3") is None

    def test_finished_active_does_not_block_new_task(self):
        with evmod._conv_tasks_lock:
            evmod._conv_tasks["t1"] = {"status": "done"}
        evmod._conv_active[11] = "t1"
        assert evmod._conv_register_task(11, "t2") == (True, 0)

    def test_submit_second_message_queued(self):
        seq = _seed_event()
        with patch.object(evmod, "_execute_conv_task", lambda tid, loop: None):
            r1 = client.post(f"/api/events/{seq}/chat/submit", json={"message": "first"}, headers=_headers)
            r2 = client.post(f"/api/events/{seq}/chat/submit", json={"message": "second"}, headers=_headers)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert r1.json()["status"] == "running"
        assert r2.json()["status"] == "queued"
        assert r2.json()["queue_position"] == 1
        # 上一条未回复时，第二条不会并发执行（仍只有第一条 active）
        assert evmod._conv_active[seq] == r1.json()["task_id"]
        st = client.get(f"/api/events/chat/task/{r2.json()['task_id']}/status", headers=_headers)
        assert st.status_code == 200
        assert st.json()["status"] == "queued"
        assert st.json()["queue_position"] == 1


class TestStatus:
    def test_memory_running_has_elapsed(self):
        with evmod._conv_tasks_lock:
            evmod._conv_tasks["mem1"] = {
                "status": "running", "events": [], "result": "", "error": "",
                "seq": 1, "created_at": time.time() - 7, "finished_at": 0,
            }
        r = client.get("/api/events/chat/task/mem1/status", headers=_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "running"
        assert body["elapsed"] >= 6

    def test_db_done_and_error_reason(self):
        seq = _seed_event()
        _insert_thread(seq, "dbdone", "user", "q", 1)
        _insert_thread(seq, "dbdone", "agent", "answer", 2)
        body = client.get("/api/events/chat/task/dbdone/status", headers=_headers).json()
        assert body["status"] == "done"
        assert body["result"] == "answer"
        assert body["elapsed"] >= 0

        _insert_thread(seq, "dberr", "user", "q", 1)
        _insert_thread(seq, "dberr", "agent", "模型调用失败", 3)
        body = client.get("/api/events/chat/task/dberr/status", headers=_headers).json()
        assert body["status"] == "error"
        assert body["reason"] == "模型调用失败"

    def test_db_recent_user_is_running_not_interrupted(self):
        seq = _seed_event()
        _insert_thread(seq, "dbrun", "user", "q", 1)
        body = client.get("/api/events/chat/task/dbrun/status", headers=_headers).json()
        assert body["status"] == "running"

    def test_db_stale_user_is_interrupted_with_reason(self):
        seq = _seed_event()
        _insert_thread(seq, "dbstale", "user", "q", 1, created_at="2020-01-01 00:00:00")
        body = client.get("/api/events/chat/task/dbstale/status", headers=_headers).json()
        assert body["status"] == "error"
        assert "中断" in body["reason"]

    def test_db_mysql_cst_fresh_user_is_running(self, monkeypatch):
        import src.kernel.mysql_compat as _mysql_compat
        monkeypatch.setattr(_mysql_compat, "get_db_backend", lambda: "mysql")
        seq = _seed_event()
        _insert_thread(seq, "dbmysqlrun", "user", "q", 1, created_at=_cst_wall(-5))
        body = client.get("/api/events/chat/task/dbmysqlrun/status", headers=_headers).json()
        assert body["status"] == "running"

    def test_db_mysql_cst_stale_user_is_interrupted(self, monkeypatch):
        # MySQL created_at 为 CST 墙钟：20 分钟前的 CST 值必须按 +08:00 解析后
        # 得到 elapsed>=600 并判中断；若误按 UTC 解析会变成“未来时间”→ elapsed 0
        # → 永远 running（AC5 / DB 兜底终态失效，Issue #5429 复审 Major）。
        import src.kernel.mysql_compat as _mysql_compat
        monkeypatch.setattr(_mysql_compat, "get_db_backend", lambda: "mysql")
        seq = _seed_event()
        _insert_thread(seq, "dbmysqlstale", "user", "q", 1, created_at=_cst_wall(-1200))
        body = client.get("/api/events/chat/task/dbmysqlstale/status", headers=_headers).json()
        assert body["status"] == "error"
        assert "中断" in body["reason"]


class TestStream:
    def test_db_fallback_done_and_error(self):
        seq = _seed_event()
        _insert_thread(seq, "sdone", "user", "q", 1)
        _insert_thread(seq, "sdone", "agent", "persisted answer", 2)
        r = client.get("/api/events/chat/task/sdone/stream", headers=_headers)
        assert r.status_code == 200
        assert r.headers.get("x-accel-buffering") == "no"
        assert '"type": "done"' in r.text and "persisted answer" in r.text

        _insert_thread(seq, "serr", "user", "q", 1)
        _insert_thread(seq, "serr", "agent", "failure reason", 3)
        r = client.get("/api/events/chat/task/serr/stream", headers=_headers)
        assert '"type": "error"' in r.text and "failure reason" in r.text

    def test_heartbeat_comment_frame(self, monkeypatch):
        monkeypatch.setattr(evmod, "_CONV_HEARTBEAT_INTERVAL_SEC", 0.2)
        monkeypatch.setattr(evmod, "_CONV_STREAM_TIMEOUT_SEC", 0.8)
        with evmod._conv_tasks_lock:
            evmod._conv_tasks["hb1"] = {
                "status": "running", "events": [], "result": "", "error": "",
                "seq": 1, "created_at": time.time(), "finished_at": 0,
            }
        r = client.get("/api/events/chat/task/hb1/stream", headers=_headers)
        assert ": keepalive" in r.text


class TestThreadPayload:
    def test_thread_messages_expose_task_id_for_resume(self):
        seq = _seed_event()
        _insert_thread(seq, "resume1", "user", "q", 1)
        body = client.get(f"/api/events/{seq}/thread", headers=_headers).json()
        msg = [m for m in body["messages"] if m["role"] == "user"][0]
        assert msg["task_id"] == "resume1"
        assert msg["generate_status"] == 1
