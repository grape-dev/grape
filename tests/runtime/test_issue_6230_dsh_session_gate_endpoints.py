"""Issue #6230 端点级回归：dsh 不续接外部 session id——gate 结果真正下传引擎。

QA 复审指出的缺口：dsh 分支只落在 `_engine_aware_session_gate`，但 /send、/send/stream
把 `_build_chat_prompt_for` 返回值丢弃（`prompt, _ =`）后，再用非引擎感知的
`startswith("ses_")` 重新派生 runtime_session_id，导致 ses_ 仍被下传 dsh。

本文件覆盖真正下传 session_id 的链路：
- /send direct：stream_chat_agent(session_id=...)
- /send/stream direct：stream_chat_agent(session_id=...)
- /send 队列（_enqueue_chat）：enqueue_task(runtime_session_id=...)
- /send/stream 队列：enqueue_task(runtime_session_id=...)
含 opencode 正控（ses_ 应保留），确保 dsh 门未误清其它引擎会话。
"""
import pytest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock


USER_ID = 99901


def _fake_stream_agent(prompt, cwd, session_id="", **kw):
    yield ("text", "联通成功")
    yield ("done", {"exit_code": 0, "text": "联通成功", "oc_session_id": "ses_new"})


def _capture_stream_agent(record):
    def _fake(prompt, cwd, session_id="", **kw):
        record.append(session_id)
        yield ("text", "联通成功")
        yield ("done", {"exit_code": 0, "text": "联通成功", "oc_session_id": "ses_new"})
    return _fake


def _seed_local_engine():
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode'").fetchone()
        if row:
            c.execute("UPDATE agent_runtimes SET installed=1, healthy=1, status='online' WHERE id=?", (row[0],))
            rid = row[0]
        else:
            c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
                      "VALUES ('opencode','test-local',0,1,1,'online','global','')")
            rid = c.lastrowid
        db.commit()
        return rid


def _seed_remote_engine():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'sg_%'")
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                  "VALUES ('hsg', 'sg_cred', 'sg-dev', 'global', 'tester', 'active')")
        cid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                  "VALUES ('dsh-rt', 'dsh-rt', ?, 'online', datetime('now'), 'global', '', 1, 1)", (cid,))
        db.commit()
        return c.lastrowid


@pytest.fixture
def client():
    def _fake_user():
        return {"id": USER_ID, "username": "tester"}
    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        c2 = db.cursor()
        c2.execute("DELETE FROM agent_runtimes WHERE display_name IN ('test-local','dsh-rt')")
        c2.execute("DELETE FROM runtime_credentials WHERE name LIKE 'sg_%'")
        c2.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE ? OR id LIKE ?",
                   (f"chat:{USER_ID}%", f"chat:{USER_ID}%"))
        c2.execute("DELETE FROM chat_agent_session WHERE user_id=?", (USER_ID,))
        convs = c2.execute("SELECT id FROM chat_conversations WHERE user_id=?", (USER_ID,)).fetchall()
        for (cid,) in convs:
            c2.execute("DELETE FROM chat_messages WHERE conversation_id=?", (cid,))
            c2.execute("DELETE FROM chat_conversations WHERE id=?", (cid,))
        db.commit()


def _new_conv(client):
    r = client.post("/api/chat/conversations", json={"repo_key": ""})
    assert r.status_code == 200, r.text
    return r.json()["conversation_id"]


def _seed_conv_session(cid, sid):
    with db_lock:
        db.cursor().execute("UPDATE chat_conversations SET runtime_session_id=? WHERE id=?", (sid, cid))
        db.commit()


class TestDshSessionDroppedAtEndpoints:
    def test_send_direct_drops_ses_for_dsh(self, client):
        rid = _seed_local_engine()
        cid = _new_conv(client)
        _seed_conv_session(cid, "ses_daf0b5fb1234567890abcdef12345678")
        record = []
        cfg = {"backend": "dsh", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent",
                   side_effect=_capture_stream_agent(record)):
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200, r.text
        assert record == [""], f"/send direct 应把 dsh 的 ses_ 会话清空下传，实际 {record}"

    def test_send_stream_direct_drops_ses_for_dsh(self, client):
        rid = _seed_local_engine()
        cid = _new_conv(client)
        _seed_conv_session(cid, "ses_daf0b5fb1234567890abcdef12345678")
        record = []
        cfg = {"backend": "dsh", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent",
                   side_effect=_capture_stream_agent(record)):
            r = client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200, r.text
        assert record == [""], f"/send/stream direct 应把 dsh 的 ses_ 会话清空下传，实际 {record}"

    def test_send_direct_keeps_ses_for_opencode(self, client):
        rid = _seed_local_engine()
        cid = _new_conv(client)
        _seed_conv_session(cid, "ses_live_1")
        record = []
        cfg = {"backend": "opencode", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent",
                   side_effect=_capture_stream_agent(record)):
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200, r.text
        assert record == ["ses_live_1"], f"opencode 应保留 ses_ 会话续接，实际 {record}"

    def test_send_queue_drops_store_session_for_dsh(self, client):
        rid = _seed_remote_engine()
        cid = _new_conv(client)
        recorded = {}
        cfg = {"backend": "dsh", "runtime_id": rid, "skill": "chat"}

        def _session(*a, **k):
            return {"id": "s1", "runtime_session_id": "ses_store_live", "status": "idle"}

        def _enq(**kw):
            recorded.update(kw)
            return "t1"

        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.api.session_store.get_or_create_agent_session", side_effect=_session), \
             patch("src.domains.runtime.engine.service.enqueue_task", side_effect=_enq), \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P"):
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200 and r.json().get("queued") is True, r.text
        assert recorded.get("runtime_session_id") == "", (
            f"/send 队列路径应把 dsh 的会话清空下传，实际 {recorded.get('runtime_session_id')!r}")

    def test_send_stream_queue_drops_ses_for_dsh(self, client):
        rid = _seed_remote_engine()
        cid = _new_conv(client)
        _seed_conv_session(cid, "ses_daf0b5fb1234567890abcdef12345678")
        recorded = {}
        cfg = {"backend": "dsh", "runtime_id": rid, "skill": "chat"}

        def _session(*a, **k):
            return {"id": "s1", "runtime_session_id": "ses_store_live", "status": "idle"}

        def _enq(**kw):
            recorded.update(kw)
            return "t1"

        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.api.session_store.get_or_create_agent_session", side_effect=_session), \
             patch("src.domains.runtime.engine.service.enqueue_task", side_effect=_enq), \
             patch("src.domains.runtime.engine.service.wait_task_terminal",
                   new=AsyncMock(return_value={"status": "completed", "exit_code": 0,
                                               "result_text": "QUEUE_OK", "usage_json": "{}"})):
            r = client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200, r.text
        assert recorded.get("runtime_session_id") == "", (
            f"/send/stream 队列路径应把 dsh 的 ses_ 清空下传，实际 {recorded.get('runtime_session_id')!r}")