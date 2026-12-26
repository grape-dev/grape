import time
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import (
    db, db_lock, add_message, get_message, get_messages,
)
from src.domains.mgmt.user import db as user_db

UID = 99001
USERNAME = "recall_tester"


@pytest.fixture(autouse=True)
def _client():
    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    from src.api.chat_task_manager import ChatTaskManager
    with ChatTaskManager._lock:
        for tid in [t for t, tk in ChatTaskManager._tasks.items()
                    if tk.conv_id and tk.conv_id.startswith("rc442-")]:
            del ChatTaskManager._tasks[tid]
    from src.domains.runtime.routes.chat import _CHAT_ENQUEUE_MAP
    _CHAT_ENQUEUE_MAP.clear()
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM chat_messages WHERE conversation_id LIKE 'rc442-%'")
        cur.execute("DELETE FROM chat_conversations WHERE user_id IN (?, ?)", (UID, 99002))
        cur.execute("DELETE FROM agent_runtimes WHERE display_name='rc442_local'")
        db.commit()


def _local_engine_id():
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode' AND healthy=1").fetchone()
        if row:
            return row[0]
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
                  "VALUES ('opencode','rc442_local',0,1,1,'online','global','')")
        db.commit()
        return c.lastrowid


def _new_conv(prefix="rc442"):
    cid = f"{prefix}-" + uuid.uuid4().hex[:8]
    with db_lock:
        db.cursor().execute("INSERT INTO chat_conversations (id, user_id, repo_key) VALUES (?,?,'')", (cid, UID))
        db.commit()
    return cid


class _no_push:
    async def __call__(self, *a, **kw):
        return None


def _slow_stream_agent(prompt, cwd, session_id="", **kw):
    for i in range(200):
        time.sleep(0.02)
        yield ("text", f"chunk{i}")
    yield ("done", {"exit_code": 0, "text": "最终回复", "oc_session_id": ""})


def _wait(cond, timeout=10, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return False




class TestRecallEndpoint:
    def test_recall_own_user_message(self, _client):
        cid = _new_conv()
        mid = add_message(cid, "user", "发错的消息", task_id="chat_test1", generate_status=1)
        r = _client.post(f"/api/chat/messages/{mid}/recall")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["recalled"] is True and d["message_id"] == mid and d["task_id"] == "chat_test1"
        m = get_message(mid)
        assert m["deleted"] == 1 and m["content"] == "发错的消息"
        msgs = get_messages(cid)
        assert all(x["id"] != mid for x in msgs), \
            "已撤回消息仍出现在历史列表 → 刷新后前端会重新显示原文"

    def test_recalled_rows_hidden_from_history_endpoints(self, _client):
        cid = _new_conv()
        keep = add_message(cid, "user", "保留的消息", task_id="chat_keep")
        dropped = add_message(cid, "user", "要撤回的消息", task_id="chat_drop")
        assert _client.post(f"/api/chat/messages/{dropped}/recall").status_code == 200

        ids = [x["id"] for x in get_messages(cid)]
        assert keep in ids and dropped not in ids
        ids_before = [x["id"] for x in get_messages(cid, before_id=dropped + 1)]
        assert keep in ids_before and dropped not in ids_before
        r = _client.get(f"/api/chat/messages/{cid}")
        assert r.status_code == 200, r.text
        http_ids = [x["id"] for x in r.json()["messages"]]
        assert keep in http_ids and dropped not in http_ids

    def test_recall_other_users_message_404(self, _client):
        cid = _new_conv()
        with db_lock:
            cur = db.cursor()
            other_cid = "rc442-other-" + uuid.uuid4().hex[:6]
            cur.execute("INSERT INTO chat_conversations (id, user_id, repo_key) VALUES (?,?,'')",
                        (other_cid, 99002))
            cur.execute("INSERT INTO chat_messages (conversation_id, role, content) VALUES (?,?,?)",
                        (other_cid, "user", "他人的消息"))
            mid = cur.lastrowid
            db.commit()
        r = _client.post(f"/api/chat/messages/{mid}/recall")
        assert r.status_code == 404
        assert get_message(mid)["deleted"] == 0

    def test_recall_agent_message_400(self, _client):
        cid = _new_conv()
        mid = add_message(cid, "agent", "agent 回复", task_id="chat_test2", generate_status=2)
        r = _client.post(f"/api/chat/messages/{mid}/recall")
        assert r.status_code == 400
        assert get_message(mid)["deleted"] == 0

    def test_recall_nonexistent_404(self, _client):
        r = _client.post("/api/chat/messages/900001/recall")
        assert r.status_code == 404

    def test_recall_idempotent(self, _client):
        cid = _new_conv()
        mid = add_message(cid, "user", "撤回两次", task_id="chat_test3")
        assert _client.post(f"/api/chat/messages/{mid}/recall").status_code == 200
        r = _client.post(f"/api/chat/messages/{mid}/recall")
        assert r.status_code == 200
        assert r.json()["recalled"] is True and r.json()["terminated"] is False

    def test_recall_soft_deletes_same_turn_agent_reply(self, _client):
        cid = _new_conv()
        tid = "chat_test4"
        umid = add_message(cid, "user", "提问", task_id=tid)
        amid = add_message(cid, "agent", "部分回复", task_id=tid, generate_status=2)
        r = _client.post(f"/api/chat/messages/{umid}/recall")
        assert r.status_code == 200
        assert get_message(umid)["deleted"] == 1
        assert get_message(amid)["deleted"] == 1

    def test_deleted_default_zero_for_legacy_rows(self, _client):
        cid = _new_conv()
        with db_lock:
            cur = db.cursor()
            cur.execute("INSERT INTO chat_messages (conversation_id, role, content) VALUES (?,?,?)",
                        (cid, "user", "存量消息"))
            mid = cur.lastrowid
            db.commit()
        assert get_message(mid)["deleted"] == 0




class TestRecallTermination:
    def test_submit_returns_message_id(self, _client):
        rid = _local_engine_id()
        cid = _new_conv()
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "opencode", "runtime_id": rid}), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_slow_stream_agent), \
             patch("src.domains.runtime.routes.chat._push_reply_to_feishu", new=_no_push()):
            r = _client.post("/api/chat/submit", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["message_id"] and get_message(d["message_id"])["role"] == "user"
        from src.api.chat_task_manager import ChatTaskManager
        ChatTaskManager.cancel(d["task_id"], reason="test teardown")

    def test_recall_terminates_running_task_and_skips_agent_db_write(self, _client):
        from src.api.chat_task_manager import ChatTaskManager
        rid = _local_engine_id()
        cid = _new_conv()
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "opencode", "runtime_id": rid}), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_slow_stream_agent), \
             patch("src.domains.runtime.routes.chat._push_reply_to_feishu", new=_no_push()):
            r = _client.post("/api/chat/submit", json={"message": "会撤回的消息", "conversation_id": cid})
        assert r.status_code == 200
        d = r.json()
        task_id, mid = d["task_id"], d["message_id"]

        assert _wait(lambda: (ChatTaskManager.get_status(task_id) or {}).get("status") == "running", timeout=5)

        rr = _client.post(f"/api/chat/messages/{mid}/recall")
        assert rr.status_code == 200, rr.text
        assert rr.json()["terminated"] is True

        assert _wait(lambda: (ChatTaskManager.get_status(task_id) or {}).get("status") == "cancelled", timeout=5)

        def _finished():
            with ChatTaskManager._lock:
                t = ChatTaskManager._tasks.get(task_id)
                return bool(t and t.finished_at > 0)
        assert _wait(_finished, timeout=10)

        before = len(ChatTaskManager._tasks[task_id].events)
        ChatTaskManager.publish(task_id, "text", "late event")
        assert len(ChatTaskManager._tasks[task_id].events) == before

        def _no_agent_row():
            with db_lock:
                n = db.cursor().execute(
                    "SELECT COUNT(*) FROM chat_messages WHERE conversation_id=? AND role='agent' AND deleted=0",
                    (cid,)).fetchone()[0]
            return n == 0
        assert _wait(_no_agent_row, timeout=5), "agent reply should not be persisted after recall"

        m = get_message(mid)
        assert m["deleted"] == 1 and m["content"] == "会撤回的消息"

    def test_recall_remote_mode_cancels_enqueued_task(self, _client):
        from src.domains.runtime.routes.chat import _CHAT_ENQUEUE_MAP
        cid = _new_conv()
        tid = "chat_rc442r"
        mid = add_message(cid, "user", "远端消息", task_id=tid)
        _CHAT_ENQUEUE_MAP[tid] = "999888"
        with patch("src.domains.runtime.engine.service.cancel_task", return_value=True) as mock_cancel:
            r = _client.post(f"/api/chat/messages/{mid}/recall")
        assert r.status_code == 200
        assert r.json()["terminated"] is True
        mock_cancel.assert_called_once_with("999888")




class TestChatTaskManagerCancel:
    def test_cancel_external_task_drops_events(self):
        from src.api.chat_task_manager import ChatTaskManager
        tid = "chat_rc442ext"
        cid = _new_conv()
        task = ChatTaskManager.register_idle(tid, cid, UID, USERNAME)
        ChatTaskManager.publish(tid, "text", "before")
        assert ChatTaskManager.cancel(tid, reason="撤回") is True
        assert ChatTaskManager.get_status(tid)["status"] == "cancelled"
        n = len(task.events)
        ChatTaskManager.publish(tid, "text", "after")
        assert len(task.events) == n
        assert ChatTaskManager.cancel("nonexistent") is False
