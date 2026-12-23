"""Issue #7346: chat agent 对话进行中停止生成（与 #442 撤回解耦）。

覆盖：
- 取消端点鉴权：他人任务 / 不存在任务 → 404
- 运行中任务取消 → 200 {cancelled:true,terminated:true}，ChatTaskManager 终态 cancelled
  且 cancelled SSE 事件可被订阅方收到；重复取消幂等 200
- direct 模式：已输出部分保留（agent 行 generate_status=4），用户行置 4；
  /task/{id}/status DB 兜底返回 cancelled（刷新后不再 running）
- remote 模式：经 _CHAT_ENQUEUE_MAP 复用 #136 service.cancel_task
- 已自然完成的任务不被改写成已停止
"""
import json
import time
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import (
    db, db_lock, add_message, get_message,
)

UID = 99031
OTHER_UID = 99032
USERNAME = "cancel_tester"

PREFIX = "ctc7346-"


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
                    if tk.conv_id and tk.conv_id.startswith(PREFIX)]:
            del ChatTaskManager._tasks[tid]
    from src.domains.runtime.routes.chat import _CHAT_ENQUEUE_MAP
    _CHAT_ENQUEUE_MAP.clear()
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM chat_messages WHERE conversation_id LIKE ?", (PREFIX + "%",))
        cur.execute("DELETE FROM chat_conversations WHERE user_id IN (?, ?)", (UID, OTHER_UID))
        cur.execute("DELETE FROM agent_runtimes WHERE display_name='ctc7346_local'")
        db.commit()


def _local_engine_id():
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode' AND healthy=1").fetchone()
        if row:
            return row[0]
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
                  "VALUES ('opencode','ctc7346_local',0,1,1,'online','global','')")
        db.commit()
        return c.lastrowid


def _new_conv(user_id=UID):
    cid = PREFIX + uuid.uuid4().hex[:8]
    with db_lock:
        db.cursor().execute("INSERT INTO chat_conversations (id, user_id, repo_key) VALUES (?,?,'')",
                            (cid, user_id))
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


def _task_rows(task_id):
    with db_lock:
        return [tuple(r) for r in db.cursor().execute(
            "SELECT id, role, generate_status, content, conversation_id FROM chat_messages "
            "WHERE task_id=? ORDER BY id", (task_id,)).fetchall()]


class TestCancelEndpoint:
    def test_other_users_task_404(self, _client):
        other = _new_conv(OTHER_UID)
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(other, "user", "他人任务", task_id=tid, generate_status=1)
        r = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert r.status_code == 404
        assert _task_rows(tid)[0][2] == 1  # 未误改他人终态

    def test_unknown_task_404(self, _client):
        assert _client.post("/api/chat/tasks/chat_nope/cancel").status_code == 404

    def test_cancel_running_external_task_and_idempotent(self, _client):
        from src.api.chat_task_manager import ChatTaskManager
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(cid, "user", "会停止的消息", task_id=tid, generate_status=1)
        task = ChatTaskManager.register_idle(tid, cid, UID, USERNAME)
        ChatTaskManager.publish(tid, "text", "已输出")

        r = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert r.status_code == 200, r.text
        assert r.json() == {"cancelled": True, "task_id": tid, "terminated": True}
        assert ChatTaskManager.get_status(tid)["status"] == "cancelled"
        assert any(json.loads(e).get("type") == "cancelled" for e in task.events)

        # C3 审计（MR !4448）：有效取消必须落 chat_task_cancelled 审计行（含
        # 白名单登记——未登记类型会被 log_audit 静默丢弃=审计为零）。
        from src.domains.mgmt.auth import audit as _audit
        assert "chat_task_cancelled" in _audit.EVENT_TYPES
        with _audit.db_lock:
            cur = _audit.db.cursor()
            cur.execute("SELECT seq, detail FROM audit_logs WHERE event_type=? "
                        "ORDER BY seq DESC LIMIT 1", ("chat_task_cancelled",))
            row = cur.fetchone()
        assert row, "cancel 未落审计：chat_task_cancelled 行缺失"
        _detail = json.loads(row[1] or "{}")
        assert _detail.get("task_id") == tid and _detail.get("conv_id") == cid, _detail
        assert _detail.get("terminated") is True, _detail

        # 重复点击幂等：200、不再重复终止
        r2 = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert r2.status_code == 200
        assert r2.json()["cancelled"] is True and r2.json()["terminated"] is False

        # 用户行终态 4；无 agent 行时状态接口也返回 cancelled
        assert _task_rows(tid)[0][2] == 4
        st = _client.get(f"/api/chat/task/{tid}/status")
        assert st.status_code == 200
        assert st.json()["status"] == "cancelled"

    def test_completed_task_not_overwritten(self, _client):
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(cid, "user", "已经答完", task_id=tid, generate_status=1)
        add_message(cid, "agent", "完整回复", task_id=tid, generate_status=2)
        r = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert r.status_code == 200
        assert r.json()["cancelled"] is False
        rows = _task_rows(tid)
        assert rows[0][2] == 1 and rows[1][2] == 2

    def test_mark_stopped_does_not_convert_completed_round(self):
        from src.kernel.session_manager import mark_task_stopped
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(cid, "user", "已经答完", task_id=tid, generate_status=1)
        add_message(cid, "agent", "完整回复", task_id=tid, generate_status=2)
        assert mark_task_stopped(tid) == 0
        rows = _task_rows(tid)
        assert rows[0][2] == 1 and rows[1][2] == 2

    def test_failed_task_not_overwritten(self, _client):
        # 失败轮（generate_status=3）也是终态：内存已清理时不得被判 cancelled 覆盖
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(cid, "user", "执行失败", task_id=tid, generate_status=1)
        add_message(cid, "agent", "（无返回内容）", task_id=tid, generate_status=3)
        r = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert r.status_code == 200
        assert r.json()["cancelled"] is False
        rows = _task_rows(tid)
        assert rows[0][2] == 1 and rows[1][2] == 3

    def test_remote_task_uses_cancel_task(self, _client):
        from src.domains.runtime.routes.chat import _CHAT_ENQUEUE_MAP
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(cid, "user", "远端任务", task_id=tid, generate_status=1)
        _CHAT_ENQUEUE_MAP[tid] = "t_cancel7346"
        with patch("src.domains.runtime.engine.service.cancel_task", return_value=True) as mock_cancel:
            r = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert r.status_code == 200, r.text
        assert r.json()["cancelled"] is True and r.json()["terminated"] is True
        mock_cancel.assert_called_once_with("t_cancel7346")
        assert _task_rows(tid)[0][2] == 4


class TestCancelCause:
    """撤回与停止共用 type=cancelled，须以 cause 区分，避免撤回轮被定格为「已停止」。"""

    def test_stop_emits_cause_stop(self, _client):
        from src.api.chat_task_manager import ChatTaskManager
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        add_message(cid, "user", "停止来源", task_id=tid, generate_status=1)
        task = ChatTaskManager.register_idle(tid, cid, UID, USERNAME)
        assert _client.post(f"/api/chat/tasks/{tid}/cancel").status_code == 200
        causes = [json.loads(e).get("cause") for e in task.events
                  if json.loads(e).get("type") == "cancelled"]
        assert causes == ["stop"]

    def test_recall_emits_cause_recall(self, _client):
        from src.api.chat_task_manager import ChatTaskManager
        cid = _new_conv()
        tid = "chat_" + uuid.uuid4().hex[:8]
        mid = add_message(cid, "user", "撤回来源", task_id=tid, generate_status=1)
        task = ChatTaskManager.register_idle(tid, cid, UID, USERNAME)
        ChatTaskManager.publish(tid, "text", "部分输出")
        r = _client.post(f"/api/chat/messages/{mid}/recall")
        assert r.status_code == 200, r.text
        causes = [json.loads(e).get("cause") for e in task.events
                  if json.loads(e).get("type") == "cancelled"]
        assert causes == ["recall"]


class TestCancelRemoteMode:
    def test_same_master_remote_stop_cancelled_event_carries_partial_text(self, _client):
        """同主控 remote 停止：cancelled 事件须携带部分正文，不能提前 flush 空文本。"""
        from src.api.chat_task_manager import ChatTaskManager
        cid = _new_conv()
        partial = {"status": "running", "result_text": "远端部分正文"}
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "opencode", "runtime_id": 4321}), \
             patch("src.domains.runtime.routes.chat._push_reply_to_feishu", new=_no_push()), \
             patch("src.domains.runtime.engine.service.runtime_execution_kind", return_value="remote"), \
             patch("src.domains.runtime.engine.service.runtime_credential_id", return_value=777), \
             patch("src.domains.runtime.engine.service._remote_runtime_ready", return_value=True), \
             patch("src.domains.runtime.engine.service.enqueue_task", return_value="t_remstop7346b"), \
             patch("src.domains.runtime.engine.service.get_task", return_value=partial), \
             patch("src.domains.runtime.engine.service.cancel_task", return_value=True):
            r = _client.post("/api/chat/submit", json={"message": "远端同主控停止", "conversation_id": cid})
            assert r.status_code == 200, r.text
            tid = r.json()["task_id"]
            rr = _client.post(f"/api/chat/tasks/{tid}/cancel")
            assert rr.status_code == 200, rr.text
            assert rr.json()["terminated"] is True

            def _cancel_event():
                with ChatTaskManager._lock:
                    t = ChatTaskManager._tasks.get(tid)
                    if not t:
                        return None
                    events = [json.loads(e) for e in t.events
                              if json.loads(e).get("type") == "cancelled"]
                    return events[-1] if events else None
            assert _wait(lambda: (_cancel_event() or {}).get("text") == "远端部分正文", timeout=8)
            assert _cancel_event()["cause"] == "stop"
            assert (ChatTaskManager.get_status(tid) or {}).get("status") == "cancelled"

    def test_remote_stop_persists_partial_output(self, _client):
        """remote 停止：先取远端部分结果再终止，落 agent 行（generate_status=4），刷新可回放正文。"""
        cid = _new_conv()
        partial = {"status": "running", "result_text": "远端已输出部分"}
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "opencode", "runtime_id": 4321}), \
             patch("src.domains.runtime.routes.chat._push_reply_to_feishu", new=_no_push()), \
             patch("src.domains.runtime.engine.service.runtime_execution_kind", return_value="remote"), \
             patch("src.domains.runtime.engine.service.runtime_credential_id", return_value=777), \
             patch("src.domains.runtime.engine.service._remote_runtime_ready", return_value=True), \
             patch("src.domains.runtime.engine.service.enqueue_task", return_value="t_remstop7346"), \
             patch("src.domains.runtime.engine.service.get_task", return_value=partial), \
             patch("src.domains.runtime.engine.service.cancel_task", return_value=True), \
             patch("src.domains.runtime.routes.chat.get_task_stop_state", return_value=(False, True)):
            r = _client.post("/api/chat/submit", json={"message": "远端停止", "conversation_id": cid})
            assert r.status_code == 200, r.text
            tid = r.json()["task_id"]

            def _saved():
                agents = [x for x in _task_rows(tid) if x[1] == "agent"]
                return bool(agents and agents[0][2] == 4 and agents[0][3] == "远端已输出部分")
            assert _wait(_saved, timeout=8), f"remote partial not persisted: {_task_rows(tid)}"

            # 模拟刷新（内存任务已清理）→ 走 DB 兜底，正文必须来自落库的部分内容
            from src.api.chat_task_manager import ChatTaskManager
            with ChatTaskManager._lock:
                ChatTaskManager._tasks.pop(tid, None)
            st = _client.get(f"/api/chat/task/{tid}/status")
            assert st.json()["status"] == "cancelled"
            assert st.json()["text"] == "远端已输出部分"


class TestCancelDirectMode:
    def test_stop_keeps_partial_output_with_terminal_status(self, _client):
        from src.api.chat_task_manager import ChatTaskManager
        rid = _local_engine_id()
        cid = _new_conv()
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "opencode", "runtime_id": rid}), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_slow_stream_agent), \
             patch("src.domains.runtime.routes.chat._push_reply_to_feishu", new=_no_push()):
            r = _client.post("/api/chat/submit", json={"message": "停止我", "conversation_id": cid})
        assert r.status_code == 200, r.text
        tid = r.json()["task_id"]
        mid = r.json()["message_id"]
        assert _wait(lambda: (ChatTaskManager.get_status(tid) or {}).get("status") == "running", timeout=5)

        # 先等到已有输出，才能验证「停止保留已输出部分」
        def _has_text():
            with ChatTaskManager._lock:
                t = ChatTaskManager._tasks.get(tid)
                return bool(t and any(json.loads(e).get("type") == "text" for e in t.events))
        assert _wait(_has_text, timeout=10), "agent 未产出任何 text 事件"

        rr = _client.post(f"/api/chat/tasks/{tid}/cancel")
        assert rr.status_code == 200, rr.text
        assert rr.json()["terminated"] is True
        assert _wait(lambda: (ChatTaskManager.get_status(tid) or {}).get("status") == "cancelled", timeout=5)

        def _finished():
            with ChatTaskManager._lock:
                t = ChatTaskManager._tasks.get(tid)
                return bool(t and t.finished_at > 0)
        assert _wait(_finished, timeout=10)

        # 用户消息仍在（停止不删除），终态 4
        assert get_message(mid)["deleted"] == 0
        # 已输出部分保留，且以「已停止」终态落库
        def _partial_saved():
            rows = _task_rows(tid)
            users = [x for x in rows if x[1] == "user"]
            agents = [x for x in rows if x[1] == "agent"]
            return bool(users and users[0][2] == 4 and agents and agents[0][2] == 4 and agents[0][3])
        assert _wait(_partial_saved, timeout=5), f"partial output not persisted: {_task_rows(tid)}"

        st = _client.get(f"/api/chat/task/{tid}/status")
        assert st.json()["status"] == "cancelled"
        assert st.json()["text"]