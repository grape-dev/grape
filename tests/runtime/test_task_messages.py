
import asyncio

from src.domains.mgmt.auth import grape_account_db

import json

import pytest

from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock

from src.domains.runtime.engine import service

from src.domains.runtime.engine.task_log_stream import subscribe, unsubscribe, fanout, _subscribers

def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))

@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 'test_%' OR task_id LIKE 't_test%' OR task_id LIKE 't1' OR task_id LIKE 't2' OR task_id IN (SELECT id FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%')")
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't1' OR id LIKE 't2' OR id LIKE 'test_%' OR repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 'test_%' OR task_id LIKE 't_test%' OR task_id LIKE 't1' OR task_id LIKE 't2' OR task_id IN (SELECT id FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%')")
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't1' OR id LIKE 't2' OR id LIKE 'test_%' OR repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.commit()

def _make_task(task_id="t1", status="running", user_id="1"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, user_id) "
                  "VALUES (?, 's1', 1, 'p', ?, ?)", (task_id, status, user_id))
        db.commit()

def _mk_user_token():
    import uuid
    from src.domains.mgmt.user import db as user_db
    u = grape_account_db.create_grape_account(f"tasklog_{uuid.uuid4().hex[:8]}", email=None, password="pw123456")
    return _jwt_access_token(u["id"], u["username"])

class TestReportMessages:
    def test_normalize_and_persist(self):
        _make_task()
        service.report_messages("t1", [
            {"type": "step_start", "data": "Step 1 started (session: x)"},
            {"type": "text", "data": "hello"},
            {"type": "tool_use", "data": {"tool": "read", "input": {"path": "/a"}}},
            {"type": "reasoning", "data": "think..."},
            {"type": "error", "data": "boom"},
        ])
        msgs = service.list_task_messages("t1")
        assert len(msgs) == 5
        assert [m["seq"] for m in msgs] == [1, 2, 3, 4, 5]
        assert msgs[0]["type"] == "step_start" and msgs[0]["content"] == "Step 1 started (session: x)"
        assert msgs[1]["type"] == "text" and msgs[1]["content"] == "hello"
        assert msgs[2]["type"] == "tool_use" and msgs[2]["tool"] == "read"
        assert msgs[2]["input"] == {"path": "/a"}
        assert msgs[4]["type"] == "error"

    def test_seq_continues_across_batches(self):
        _make_task()
        service.report_messages("t1", [{"type": "text", "data": "a"}])
        service.report_messages("t1", [{"type": "text", "data": "b"}])
        msgs = service.list_task_messages("t1")
        assert [m["seq"] for m in msgs] == [1, 2]

    def test_since_incremental(self):
        _make_task()
        service.report_messages("t1", [{"type": "text", "data": "a"}, {"type": "text", "data": "b"},
                                       {"type": "text", "data": "c"}])
        after = service.list_task_messages("t1", since=1)
        assert [m["seq"] for m in after] == [2, 3]

    def test_unknown_task_noop(self):
        service.report_messages("nope", [{"type": "text", "data": "x"}])
        assert service.list_task_messages("nope") == []

    def test_tool_use_input_json_string_form(self):
        _make_task()
        service.report_messages("t1", [{"type": "tool_use",
                                        "data": {"tool": "bash", "input": '{"cmd":"ls","secret":"[REDACTED]"}'}}])
        msgs = service.list_task_messages("t1")
        assert msgs[0]["input"] == {"cmd": "ls", "secret": "[REDACTED]"}

class TestFanout:
    def test_fanout_delivers_and_filters_done(self):
        async def main():
            q = await subscribe("t1")
            fanout("t1", [
                {"type": "text", "data": "live"},
                {"type": "done", "data": {"text": "ok"}},
                {"type": "tool_use", "data": {"tool": "bash", "input": {"cmd": "ls"}}},
            ])
            first = await asyncio.wait_for(q.get(), 1)
            second = await asyncio.wait_for(q.get(), 1)
            assert first["type"] == "text" and first["content"] == "live"
            assert second["type"] == "tool_use" and second["tool"] == "bash"
            assert q.empty()
            await unsubscribe("t1", q)
            assert "t1" not in _subscribers
        asyncio.run(main())

    def test_fanout_after_unsubscribe_noop(self):
        async def main():
            q = await subscribe("t1")
            await unsubscribe("t1", q)
            fanout("t1", [{"type": "text", "data": "x"}])
        asyncio.run(main())

    def test_fanout_payload_carries_seq(self):
        from src.domains.runtime.engine.task_log_stream import _to_payload
        p1 = _to_payload({"type": "text", "data": "hi", "seq": 42})
        assert p1 is not None and p1.get("seq") == 42
        p2 = _to_payload({"type": "tool_use", "data": {"tool": "bash", "input": {"cmd": "ls"}}, "seq": 43})
        assert p2 is not None and p2.get("seq") == 43 and p2["tool"] == "bash"
        p3 = _to_payload({"type": "text", "data": "legacy"})
        assert p3 is not None and "seq" not in p3
        assert _to_payload({"type": "done", "data": {}, "seq": 99}) is None

    def test_fanout_delivers_seq_via_queue(self):
        async def main():
            q = await subscribe("t2")
            fanout("t2", [{"type": "text", "data": "msg", "seq": 7}])
            payload = await asyncio.wait_for(q.get(), 1)
            assert payload["type"] == "text" and payload["content"] == "msg"
            assert payload.get("seq") == 7
            await unsubscribe("t2", q)
        asyncio.run(main())

class TestReportMessagesSeq:
    def test_report_messages_fanout_carries_seq(self):
        _make_task("t2")
        async def main():
            from src.domains.runtime.engine.task_log_stream import subscribe, unsubscribe
            q = await subscribe("t2")
            service.report_messages("t2", [{"type": "text", "data": "hello"}])
            payload = await asyncio.wait_for(q.get(), 2)
            assert payload["type"] == "text" and payload["content"] == "hello"
            assert isinstance(payload.get("seq"), int) and payload["seq"] >= 1
            await unsubscribe("t2", q)
        asyncio.run(main())

class TestCrossMasterTail:

    def test_tail_picks_up_db_insert_without_fanout(self):
        import os as _os
        _make_task("t2")
        service.report_messages("t2", [{"type": "text", "data": "baseline"}])
        baseline = service.list_task_messages("t2")
        assert len(baseline) == 1
        base_seq = baseline[-1]["seq"]

        from datetime import datetime, timezone
        from src.kernel.session_manager import db as _db, db_lock as _dbl
        with _dbl:
            c = _db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO task_messages (task_id, seq, type, tool, content, input_json, output, created_at) VALUES (?,?,?,?,?,?,?,?)",
                ("t2", base_seq + 1, "text", "", "cross-master-msg", "{}", "",
                 datetime.now(timezone.utc).isoformat()))
            _db.commit()

        from src.domains.runtime.routes.task_logs import _TAIL_POLL_S
        async def main():
            from src.domains.runtime.engine.task_log_stream import subscribe, unsubscribe, sse_frame
            import json as _json
            from src.domains.runtime.engine.service import list_task_messages
            last_seq = base_seq
            tailed = list_task_messages("t2", since=last_seq)
            assert len(tailed) == 1
            assert tailed[0]["seq"] == base_seq + 1
            assert tailed[0]["content"] == "cross-master-msg"
            frame = sse_frame(tailed[0])
            assert "cross-master-msg" in frame
            assert str(base_seq + 1) in frame
        asyncio.run(main())

    def test_tail_query_incremental_since(self):
        _make_task("t2")
        service.report_messages("t2", [
            {"type": "text", "data": "a"},
            {"type": "text", "data": "b"},
            {"type": "text", "data": "c"},
        ])
        msgs = service.list_task_messages("t2")
        assert [m["seq"] for m in msgs] == [1, 2, 3]
        from datetime import datetime, timezone
        from src.kernel.session_manager import db as _db, db_lock as _dbl
        with _dbl:
            c = _db.cursor()
            for i, txt in enumerate(["d", "e"], start=4):
                c.execute(
                    "INSERT OR IGNORE INTO task_messages (task_id, seq, type, tool, content, input_json, output, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    ("t2", i, "text", "", txt, "{}", "",
                     datetime.now(timezone.utc).isoformat()))
            _db.commit()
        tailed = service.list_task_messages("t2", since=3)
        assert [m["seq"] for m in tailed] == [4, 5]
        assert [m["content"] for m in tailed] == ["d", "e"]

    def test_gen_tail_picks_up_cross_master_insert(self):
        from unittest.mock import AsyncMock, MagicMock
        _make_task("t2")
        service.report_messages("t2", [{"type": "text", "data": "baseline"}])
        base_seq = service.list_task_messages("t2")[-1]["seq"]

        async def main():
            mock_request = MagicMock()
            mock_request.is_disconnected = AsyncMock(side_effect=[False] * 20 + [True])
            import src.domains.runtime.routes.task_logs as _tl
            _orig_poll = _tl._TAIL_POLL_S
            _tl._TAIL_POLL_S = 0.1
            try:
                resp = await _tl.stream_task_messages("t2", mock_request, user={"id": 1}, since=0)
                gen = resp.body_iterator
                seen = []
                async for frame in gen:
                    _f = frame.decode() if isinstance(frame, (bytes, bytearray)) else frame
                    seen.append(_f)
                    if "baseline" in _f:
                        break
                from datetime import datetime, timezone
                from src.kernel.session_manager import db as _db, db_lock as _dbl
                with _dbl:
                    c = _db.cursor()
                    c.execute(
                        "INSERT OR IGNORE INTO task_messages (task_id, seq, type, tool, content, input_json, output, created_at) VALUES (?,?,?,?,?,?,?,?)",
                        ("t2", base_seq + 1, "text", "", "cross-master-gen", "{}", "",
                         datetime.now(timezone.utc).isoformat()))
                    _db.commit()
                found = False
                async for frame in gen:
                    _f = frame.decode() if isinstance(frame, (bytes, bytearray)) else frame
                    if "cross-master-gen" in _f:
                        found = True
                        break
                assert found, f"tail did not pick up cross-master insert: {seen}"
            finally:
                _tl._TAIL_POLL_S = _orig_poll
        asyncio.run(main())

@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)

class TestTaskLogsAPI:
    def test_messages_requires_auth(self, client):
        assert client.get("/api/task-logs/t1/messages").status_code == 401

    def test_messages_incremental(self, client):
        token = _mk_user_token()
        from src.kernel.auth_sdk.jwt_utils import verify_access_token
        _uid = str((verify_access_token(token.replace("Bearer ", "")) or {}).get("sub") or "1")
        _make_task(user_id=_uid)
        service.report_messages("t1", [{"type": "text", "data": "a"}, {"type": "text", "data": "b"}])
        r = client.get("/api/task-logs/t1/messages?since=1",
                       headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        body = r.json()
        assert [m["seq"] for m in body] == [2]
        assert body[0]["content"] == "b"

    def test_stream_requires_auth(self, client):
        assert client.get("/api/task-logs/t1/stream").status_code == 401

    def test_unknown_task_404(self, client):
        token = _mk_user_token()
        r = client.get("/api/task-logs/nope/messages",
                       headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 404

from src.domains.mgmt.auth import grape_account_db
