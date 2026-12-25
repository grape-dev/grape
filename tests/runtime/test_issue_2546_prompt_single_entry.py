
import ast
import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
CHAT_PY = "src/domains/runtime/routes/chat.py"

UID = 99025
USERNAME = "chat_prompt_lock"
REPO_KEY = "gitcode:org/lock"


def _direct_calls_of(name: str):
    hits = []
    for py in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (isinstance(func, ast.Name) and func.id == name) or (
                isinstance(func, ast.Attribute) and func.attr == name
            ):
                hits.append((py, node))
    return hits


def _enclosing_toplevel_func(py: Path, node: ast.Call):
    tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = top.end_lineno or top.lineno
            if top.lineno <= node.lineno <= end:
                return top.name
    return None


class TestPromptSingleEntry:

    def test_build_general_chat_prompt_single_direct_call_site(self):
        calls = _direct_calls_of("build_general_chat_prompt")
        assert len(calls) == 1, (
            "全仓 src/ 中 build_general_chat_prompt 直接调用点必须收敛为 1 处，"
            f"实际 {len(calls)} 处：{[(str(p), n.lineno) for p, n in calls]}"
        )
        py, node = calls[0]
        assert str(py).endswith(CHAT_PY), f"唯一直接调用点应位于 {CHAT_PY}，实际 {py}"
        enclosing = _enclosing_toplevel_func(py, node)
        assert enclosing == "_build_chat_prompt_for", (
            f"唯一直接调用点应位于 _build_chat_prompt_for 内，实际所在函数：{enclosing}"
        )

    def test_helper_exists_in_chat_routes(self):
        import src.domains.runtime.routes.chat as chat_routes

        assert hasattr(chat_routes, "_build_chat_prompt_for"), (
            "chat.py 必须提供 _build_chat_prompt_for 统一构建入口（Issue #2546 Spec）"
        )


@pytest.fixture()
def client():

    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        c2 = db.cursor()
        c2.execute("DELETE FROM chat_conversations WHERE user_id=?", (UID,))
        c2.execute("DELETE FROM chat_agent_session WHERE user_id=?", (UID,))
        c2.execute("DELETE FROM agent_runtimes WHERE name LIKE 'chat_rt%'")
        c2.execute("DELETE FROM agent_runtimes WHERE display_name='chat_test_local'")
        c2.execute("DELETE FROM runtime_credentials WHERE name LIKE 'chat_cred%'")
        c2.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (UID,))
        db.commit()


def _local_engine_id():
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode' AND healthy=1").fetchone()
        if row:
            return row[0]
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
                  "VALUES ('opencode','chat_test_local',0,1,1,'online','global','')")
        db.commit()
        return c.lastrowid


def _remote_engine_id():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'chat_cred%'")
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                  "VALUES ('h%s', 'chat_cred', 'chat-dev', 'global', 'tester', 'active')" % uuid.uuid4().hex)
        cid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                  "VALUES ('chat_rt', 'chat_rt', ?, 'online', datetime('now'), 'global', '', 1, 1)", (cid,))
        db.commit()
        return c.lastrowid


def _fake_stream_agent(prompt, cwd, session_id="", **kw):
    yield ("step_start", "started")
    yield ("text", "联通成功")
    yield ("done", {"exit_code": 0, "text": "联通成功", "oc_session_id": "ses_x"})


def _new_conv(c, repo_key=REPO_KEY):
    r = c.post("/api/chat/conversations", json={"repo_key": repo_key})
    assert r.status_code == 200, r.text
    return r.json()["conversation_id"]


def _task_conv(cid):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE chat_conversations SET conv_type='task', issue_number=5 WHERE id=?", (cid,))
        db.commit()


def _sse_done_text(body):
    for line in body.splitlines():
        if line.startswith("data: "):
            evt = json.loads(line[len("data: "):])
            if evt.get("type") == "done":
                return evt.get("text", "")
    return ""


class TestPromptPassthroughAcrossPaths:

    CFG = {"backend": "opencode", "skill": "codereview", "skill_id": 77}

    def test_send_direct_general_prompt_passthrough(self, client):
        rid = _local_engine_id()
        cid = _new_conv(client)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent), \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200 and r.json()["reply"] == "联通成功"
        m_build.assert_called_once()
        args, kwargs = m_build.call_args
        assert args[0] == "hi"
        assert args[1] == REPO_KEY
        assert isinstance(args[2], list)
        assert args[3] == "codereview" and args[4] == 77
        assert kwargs["backend_name"] == "opencode"
        assert USERNAME in kwargs["user_info"]
        assert kwargs["has_valid_session"] is False

    def test_send_stream_general_prompt_passthrough(self, client):
        rid = _local_engine_id()
        cid = _new_conv(client)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent), \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200
        assert "联通成功" in _sse_done_text(r.text)
        m_build.assert_called_once()
        args, kwargs = m_build.call_args
        assert args[0] == "hi" and args[3] == "codereview" and args[4] == 77
        assert kwargs["backend_name"] == "opencode"
        assert USERNAME in kwargs["user_info"]
        assert kwargs["has_valid_session"] is False

    def test_submit_general_prompt_passthrough(self, client):
        rid = _local_engine_id()
        cid = _new_conv(client)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.api.chat_task_manager.ChatTaskManager.submit") as m_ctm, \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/submit", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200 and r.json()["status"] == "running"
        m_ctm.assert_called_once()
        m_build.assert_called_once()
        args, kwargs = m_build.call_args
        assert args[0] == "hi" and args[3] == "codereview" and args[4] == 77
        assert kwargs["backend_name"] == "opencode"
        assert USERNAME in kwargs["user_info"]
        assert kwargs["has_valid_session"] is False

    def test_send_async_general_prompt_passthrough(self, client):
        rid = _local_engine_id()
        cid = _new_conv(client)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send/async", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200 and r.json()["status"] == "fallback_stream"
        m_build.assert_called_once()
        args, kwargs = m_build.call_args
        assert args[0] == "hi" and args[3] == "codereview" and args[4] == 77
        assert kwargs["backend_name"] == "opencode"
        assert USERNAME in kwargs["user_info"]
        assert kwargs["has_valid_session"] is False

    def test_queue_mode_general_prompt_passthrough(self, client):
        rid = _remote_engine_id()
        cid = _new_conv(client)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq, \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200 and r.json()["queued"] is True
        m_enq.assert_called_once()
        assert m_enq.call_args.kwargs["prompt"] == "P"
        assert m_build.call_count == 2
        first_args, first_kwargs = m_build.call_args_list[0]
        assert first_args[0] == "hi" and first_args[3] == "codereview" and first_args[4] == 77
        assert first_kwargs["backend_name"] == "opencode"
        args, kwargs = m_build.call_args_list[-1]
        assert args[0] == "hi" and args[3] == "codereview" and args[4] == 77
        assert kwargs.get("backend_name", "") == ""
        assert USERNAME in kwargs["user_info"]
        assert kwargs["has_valid_session"] is False

    def test_send_valid_session_id_propagates_has_valid_session(self, client):
        rid = _local_engine_id()
        cid = _new_conv(client)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE chat_conversations SET runtime_session_id='ses_live_1' WHERE id=?", (cid,))
            db.commit()
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent), \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200
        assert m_build.call_args.kwargs["has_valid_session"] is True

    def test_task_conv_send_routes_to_issue_prompt_with_cfg_runtime_id(self, client):
        rid = _local_engine_id()
        cid = _new_conv(client)
        _task_conv(cid)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent), \
             patch("src.kernel.prompt_builder.build_issue_chat_prompt", return_value="task-prompt") as m_issue, \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200
        m_issue.assert_called_once()
        m_build.assert_not_called()
        args, kwargs = m_issue.call_args
        assert args[0] == "hi"
        assert kwargs["runtime_id"] == rid
        assert kwargs["account"] == USERNAME
        assert kwargs["has_valid_session"] is False

    def test_task_conv_queue_routes_to_issue_prompt_with_resolved_runtime_id(self, client):
        rid = _remote_engine_id()
        cid = _new_conv(client, repo_key="")
        _task_conv(cid)
        cfg = {**self.CFG, "runtime_id": rid}
        with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
             patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq, \
             patch("src.kernel.prompt_builder.build_issue_chat_prompt", return_value="task-prompt") as m_issue, \
             patch("src.domains.runtime.routes.chat.build_general_chat_prompt", return_value="P") as m_build:
            r = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
        assert r.status_code == 200 and r.json()["queued"] is True
        m_enq.assert_called_once()
        assert m_enq.call_args.kwargs["prompt"] == "task-prompt"
        m_build.assert_not_called()
        assert m_issue.call_count == 2
        first_kwargs = m_issue.call_args_list[0].kwargs
        last_kwargs = m_issue.call_args_list[-1].kwargs
        assert first_kwargs["runtime_id"] == rid
        assert first_kwargs["account"] == USERNAME
        assert last_kwargs["runtime_id"] == rid
        assert last_kwargs["account"] == USERNAME
