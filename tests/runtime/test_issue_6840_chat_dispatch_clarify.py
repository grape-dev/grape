"""Issue #6840：chat 派发真实性与 task 会话澄清续跑回归。

覆盖四条验收：
- 不可派发（unbound / 无可用引擎）不写 generate_status=1 用户轮次、不建 running 空任务；
- enqueue 异常 / 空 tid 立即以 error 回显，不再等 30 分钟看门狗；
- Issue awaiting_input 时 task 会话回复等价 clarify（发表评论 + 恢复 processing + 续跑派发）；
- 非等待态/非 task 会话仍走原 chat 流程。
"""

import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user, get_current_user_or_api_key
from src.api.main import app
from src.kernel.session_manager import db, db_lock

UID = 99740
USERNAME = "chat6840"
RK = "gitcode:test/6840"


def _fake_stream_agent(prompt, cwd, session_id="", **kw):
    yield ("text", "联通成功")
    yield ("done", {"exit_code": 0, "text": "联通成功", "oc_session_id": "ses_x"})


@pytest.fixture(autouse=True)
def _client():
    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    c = TestClient(app)
    with db_lock:
        cur = db.cursor()
        cur.execute(
            "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?, 'test', '6840', 'test/6840')", (RK,))
        cur.execute(
            "INSERT OR IGNORE INTO user_repos (user_id, repo_key, owner, name) "
            "VALUES (?, ?, 'test', '6840')", (UID, RK))
        cur.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, 6840))
        cur.execute("DELETE FROM chat_agent_session WHERE user_id=?", (UID,))
        rows = cur.execute("SELECT id FROM chat_conversations WHERE user_id=?", (UID,)).fetchall()
        for (cid,) in rows:
            cur.execute("DELETE FROM chat_messages WHERE conversation_id=?", (cid,))
            cur.execute("DELETE FROM chat_conversations WHERE id=?", (cid,))
        db.commit()
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, 6840))
        cur.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        cur.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (UID, RK))
        cur.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i6840_%'")
        cur.execute("DELETE FROM agent_runtimes WHERE display_name='i6840_remote'")
        cur.execute("DELETE FROM chat_agent_session WHERE user_id=?", (UID,))
        rows = cur.execute("SELECT id FROM chat_conversations WHERE user_id=?", (UID,)).fetchall()
        for (cid,) in rows:
            cur.execute("DELETE FROM chat_messages WHERE conversation_id=?", (cid,))
            cur.execute("DELETE FROM chat_conversations WHERE id=?", (cid,))
        db.commit()


def _new_conv(client, repo_key=""):
    r = client.post("/api/chat/conversations", json={"repo_key": repo_key})
    assert r.status_code == 200, r.text
    return r.json()["conversation_id"]


def _task_conv(cid, issue_number=6840):
    with db_lock:
        db.cursor().execute(
            "UPDATE chat_conversations SET conv_type='task', issue_number=?, repo_key=? WHERE id=?",
            (issue_number, RK, cid))
        db.commit()


def _seed_issue(status):
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, 6840))
        cur.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            (UID, USERNAME, RK, 6840, "chat 派发回归", "desc", status, "coding", "coding"))
        db.commit()


def _seed_local_engine():
    with db_lock:
        cur = db.cursor()
        row = cur.execute(
            "SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode' AND healthy=1"
        ).fetchone()
        if row:
            return row[0]
        cur.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
            "VALUES ('opencode','i6840_local',0,1,1,'online','global','')")
        db.commit()
        return cur.lastrowid


def _seed_remote_engine():
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i6840_%'")
        cur.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?, 'i6840_cred', 'i6840-dev', 'global', 'tester', 'active')",
            (uuid.uuid4().hex,))
        cid = cur.lastrowid
        cur.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, "
            "scope, owner_id, installed, healthy) "
            "VALUES ('dsh-rt','i6840_remote',?,'online',datetime('now'),'global','',1,1)", (cid,))
        db.commit()
        return cur.lastrowid


def _messages(cid):
    with db_lock:
        return db.cursor().execute(
            "SELECT role, generate_status FROM chat_messages WHERE conversation_id=?",
            (cid,)).fetchall()


def _sse_events(body):
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


def _issue_status(issue_number=6840):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, issue_number)).fetchone()
        return row[0] if row else None


class TestNotDispatchable:
    def test_submit_unbound_writes_no_running_turn(self, _client):
        cid = _new_conv(_client)
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "", "bound": False, "reason": "unbound"}):
            r = _client.post("/api/chat/submit", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "chat_config_unbound"
        assert body["task_id"] == ""
        assert body["engine_guide"] is True
        rows = _messages(cid)
        assert not any(gs == 1 for _, gs in rows), rows
        assert any(role == "agent" and gs == 3 for role, gs in rows), rows

    def test_send_rejection_marks_engine_guide(self, _client):
        cid = _new_conv(_client)
        cfg = {"backend": "", "bound": False, "reason": "unbound"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg):
            r = _client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["error_code"] == "chat_config_unbound"
        assert body["engine_guide"] is True

    def test_developer_command_fallback_rejects_before_user_write(self, _client):
        _seed_issue("awaiting_input")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        cfg = {"backend": "", "bound": False, "reason": "unbound"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.issues_center.confirm_issue_done",
                   side_effect=RuntimeError("confirm failed")):
            r = _client.post("/api/chat/send", json={"message": "/done", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "chat_config_unbound"
        rows = _messages(cid)
        assert not any(role == "user" for role, _gs in rows), rows
        assert any(role == "agent" for role, _gs in rows), rows

    def test_stream_unbound_writes_no_running_turn(self, _client):
        cid = _new_conv(_client)
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "", "bound": False, "reason": "unbound"}):
            r = _client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
        body = r.text
        evts = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
        assert evts and evts[0]["type"] == "done"
        assert evts[0]["error_code"] == "chat_config_unbound"
        assert "无可用引擎" in evts[0]["text"]
        rows = _messages(cid)
        assert not any(gs == 1 for _, gs in rows), rows

    def test_send_bound_false_writes_no_running_turn(self, _client):
        rid = _seed_local_engine()
        cid = _new_conv(_client)
        cfg = {"backend": "opencode", "runtime_id": rid, "skill": "chat",
               "bound": False, "reason": "unbound"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent") as m_stream:
            r = _client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "chat_config_unbound"
        assert "无可用引擎" in body["reply"]
        rows = _messages(cid)
        assert not any(role == "user" for role, _gs in rows), rows
        assert not any(gs == 1 for _role, gs in rows), rows
        m_stream.assert_not_called()

    def test_send_unbound_writes_no_turn(self, _client):
        cid = _new_conv(_client)
        cfg = {"backend": "", "bound": False, "reason": "unbound"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg):
            r = _client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["error_code"] == "chat_config_unbound"
        rows = _messages(cid)
        assert not any(role == "user" for role, _gs in rows), rows
        assert not any(gs == 1 for _role, gs in rows), rows

    def test_send_async_unbound_writes_no_turn(self, _client):
        cid = _new_conv(_client)
        cfg = {"backend": "", "bound": False, "reason": "unbound"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg):
            r = _client.post("/api/chat/send/async", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "chat_config_unbound"
        rows = _messages(cid)
        assert not any(role == "user" for role, _gs in rows), rows
        assert not any(gs == 1 for _role, gs in rows), rows

    def test_no_usable_engine_rejected(self, _client):
        cid = _new_conv(_client)
        cfg = {"backend": "opencode", "runtime_id": 0, "skill": "chat", "bound": True}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.engine_select.resolve_chat_engine", return_value=0):
            r = _client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "no_usable_engine"
        rows = _messages(cid)
        assert not any(role == "user" for role, _gs in rows), rows
        assert not any(gs == 1 for _role, gs in rows), rows


class TestEnqueueFailure:
    def test_submit_empty_tid_immediate_error(self, _client):
        rid = _seed_remote_engine()
        cid = _new_conv(_client)
        cfg = {"backend": "dsh-rt", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.service.enqueue_task", return_value=""):
            r = _client.post("/api/chat/submit", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "CHAT_ENQUEUE_EMPTY"
        rows = _messages(cid)
        assert any(role == "agent" and gs == 3 for role, gs in rows), rows

    def test_submit_enqueue_exception_immediate_error(self, _client):
        rid = _seed_remote_engine()
        cid = _new_conv(_client)
        cfg = {"backend": "dsh-rt", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.service.enqueue_task",
                   side_effect=RuntimeError("dispatch exploded")):
            r = _client.post("/api/chat/submit", json={"message": "hi", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "CHAT_ENQUEUE_FAILED"
        rows = _messages(cid)
        assert any(role == "agent" and gs == 3 for role, gs in rows), rows

    def test_stream_empty_tid_immediate_error(self, _client):
        rid = _seed_remote_engine()
        cid = _new_conv(_client)
        cfg = {"backend": "dsh-rt", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.service.enqueue_task", return_value=""):
            r = _client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
        evts = _sse_events(r.text)
        err = [e for e in evts if e.get("type") == "error"]
        assert err and err[0]["error_code"] == "CHAT_ENQUEUE_EMPTY"
        rows = _messages(cid)
        assert any(role == "agent" and gs == 3 for role, gs in rows), rows

    def test_stream_enqueue_exception_immediate_error(self, _client):
        rid = _seed_remote_engine()
        cid = _new_conv(_client)
        cfg = {"backend": "dsh-rt", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.service.enqueue_task",
                   side_effect=RuntimeError("dispatch exploded")):
            r = _client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
        evts = _sse_events(r.text)
        err = [e for e in evts if e.get("type") == "error"]
        assert err and err[0]["error_code"] == "CHAT_ENQUEUE_FAILED"
        rows = _messages(cid)
        assert any(role == "agent" and gs == 3 for role, gs in rows), rows


class TestTaskConversationClarify:
    def test_awaiting_input_reply_routes_to_clarify(self, _client):
        _seed_issue("awaiting_input")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        core = AsyncMock(return_value={"status": "dispatched", "event_seq": 9,
                                       "dispatch": {"status": "dispatched", "event_seq": 9}})
        with patch("src.domains.runtime.routes.issues.clarify_reply_core", new=core), \
             patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "", "bound": False, "reason": "unbound"}):
            r = _client.post("/api/chat/submit", json={"message": "我的答复", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "clarified", body
        core.assert_awaited_once()
        args = core.await_args.args
        assert args[0] == RK and args[1] == 6840 and args[3] == "我的答复"

    def test_processing_issue_keeps_chat_flow(self, _client):
        rid = _seed_local_engine()
        _seed_issue("processing")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        core = AsyncMock()
        cfg = {"backend": "opencode", "runtime_id": rid, "skill": "chat"}
        with patch("src.domains.runtime.routes.issues.clarify_reply_core", new=core), \
             patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.routes.chat._resolve_gitcode_token", return_value="tok"), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent",
                   side_effect=_fake_stream_agent):
            r = _client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200
        assert r.json()["reply"] == "联通成功"
        core.assert_not_awaited()

class TestClarifySideEffects:
    def test_send_async_awaiting_input_routes_to_clarify(self, _client):
        _seed_issue("awaiting_input")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        core = AsyncMock(return_value={"status": "dispatched", "event_seq": 9,
                                       "resumed": True,
                                       "dispatch": {"status": "dispatched", "event_seq": 9}})
        with patch("src.domains.runtime.routes.issues.clarify_reply_core", new=core):
            r = _client.post("/api/chat/send/async", json={"message": "我的答复", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "clarified", body
        core.assert_awaited_once()
        args = core.await_args.args
        assert args[0] == RK and args[1] == 6840 and args[2] == cid and args[3] == "我的答复"

    def test_submit_awaiting_input_executes_clarify_side_effects(self, _client):
        _seed_issue("awaiting_input")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        from src.domains.runtime.vcs.api_client import VcsApiClient
        with patch("src.domains.runtime.vcs.human_token.write_tokens",
                   return_value=[("tok", "user")]), \
             patch.object(VcsApiClient, "post_issue_comment",
                          return_value={"id": 1}) as m_post, \
             patch("src.domains.runtime.a2a_dispatch.dispatch_issue_continuation",
                   return_value={"status": "dispatched", "dispatched": True,
                                 "queued": False, "failed": False,
                                 "event_seq": 77, "task_id": "t_new",
                                 "reason": "", "error": ""}) as m_dispatch:
            r = _client.post("/api/chat/submit",
                             json={"message": "选择方案 A", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "clarified", body
        assert body["dispatch"]["event_seq"] == 77
        m_post.assert_called_once()
        assert "选择方案 A" in m_post.call_args[0][1]
        assert _issue_status() == "processing"
        m_dispatch.assert_called_once()
        assert m_dispatch.call_args.args[0] == RK
        assert m_dispatch.call_args.args[1] == 6840
        assert m_dispatch.call_args.kwargs["context"] == "选择方案 A"
        rows = _messages(cid)
        assert any(role == "user" for role, _gs in rows), rows
        assert not any(gs == 1 for _role, gs in rows), rows

    def test_clarify_skipped_returns_error(self, _client):
        _seed_issue("awaiting_input")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        core = AsyncMock(return_value={"status": "skipped", "resumed": False,
                                       "dispatch": {"status": "skipped",
                                                    "reason": "not resumable"}})
        with patch("src.domains.runtime.routes.issues.clarify_reply_core", new=core):
            r = _client.post("/api/chat/submit",
                             json={"message": "答复", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "CLARIFY_NOT_RESUMED"
        assert body["dispatch"]["status"] == "skipped"

    def test_clarify_http_exception_preserves_error_code(self, _client):
        from fastapi import HTTPException
        _seed_issue("awaiting_input")
        cid = _new_conv(_client, repo_key=RK)
        _task_conv(cid)
        core = AsyncMock(side_effect=HTTPException(
            status_code=409,
            detail={"code": 409, "message": "busy", "error_code": "CLARIFY_DISPATCH_BUSY"}))
        with patch("src.domains.runtime.routes.issues.clarify_reply_core", new=core):
            r = _client.post("/api/chat/submit",
                             json={"message": "答复", "conversation_id": cid})
        body = r.json()
        assert body["status"] == "error"
        assert body["error_code"] == "CLARIFY_DISPATCH_BUSY"

    def test_clarify_core_busy_and_failed_expose_error_code(self, _client):
        import asyncio
        import pytest
        from fastapi import HTTPException
        from src.domains.runtime.routes.issues import clarify_reply_core
        from src.domains.runtime.vcs.api_client import VcsApiClient

        async def _run(dispatch):
            with patch("src.domains.runtime.vcs.human_token.write_tokens",
                       return_value=[("tok", "user")]), \
                 patch.object(VcsApiClient, "post_issue_comment",
                              return_value={"id": 1}), \
                 patch("src.domains.runtime.issues_center._resume_issue_waiting",
                       return_value=True), \
                 patch("src.domains.runtime.a2a_dispatch.dispatch_issue_continuation",
                       return_value=dispatch):
                return await clarify_reply_core(
                    RK, 6840, "conv", "msg", {"id": UID, "username": USERNAME})

        with pytest.raises(HTTPException) as busy:
            asyncio.run(_run({"status": "busy", "event_seq": 0, "dispatched": False,
                              "queued": False, "failed": False, "task_id": "",
                              "reason": "", "error": ""}))
        assert busy.value.status_code == 409
        assert busy.value.detail["error_code"] == "CLARIFY_DISPATCH_BUSY"

        with pytest.raises(HTTPException) as failed:
            asyncio.run(_run({"status": "failed", "event_seq": 0, "dispatched": False,
                              "queued": False, "failed": True, "task_id": "",
                              "reason": "no engine", "error": "no engine"}))
        assert failed.value.status_code == 502
        assert failed.value.detail["error_code"] == "CLARIFY_DISPATCH_FAILED"
