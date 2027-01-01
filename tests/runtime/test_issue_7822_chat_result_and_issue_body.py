import asyncio
import importlib
import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException

gra = importlib.import_module("src.api.git_repo_api")
issues_mod = importlib.import_module("src.domains.runtime.routes.issues")
ics = importlib.import_module("src.domains.runtime.issues_center")
fields = importlib.import_module("src.domains.runtime.vcs.issue_create_fields")
rd = importlib.import_module("src.domains.runtime.engine.result_display")
sm = importlib.import_module("src.kernel.session_manager")
chat_mod = importlib.import_module("src.domains.runtime.routes.chat")

_USER = {"auth_type": "session_token", "id": "7", "username": "alice"}


def test_normalize_chat_result_keeps_summary_and_structured():
    raw = json.dumps({
        "actions": ["修改代码", "运行测试"],
        "conclusion": "已完成修复，测试通过",
        "artifacts": ["PR #12"],
        "next_step": "a2a_review",
        "issue_summary": "修复完成 | 待审查",
    }, ensure_ascii=False)
    summary, structured = rd.normalize_chat_result(raw)
    assert summary == "已完成修复，测试通过"
    assert structured["actions"] == ["修改代码", "运行测试"]
    assert structured["artifacts"] == ["PR #12"]
    assert structured["next_step"] == "a2a_review"
    plain = "普通文本结论"
    assert rd.normalize_chat_result(plain) == (plain, None)
    broken = '{"actions": ["broken"'
    assert rd.normalize_chat_result(broken) == (broken, None)
    action_only = json.dumps({"actions": ["修改代码", "运行测试"]}, ensure_ascii=False)
    action_summary, action_structured = rd.normalize_chat_result(action_only)
    assert action_summary == "修改代码\n运行测试"
    assert "；" not in action_summary
    assert action_structured["actions"] == ["修改代码", "运行测试"]
    verdict_only = json.dumps({"verdict": "pass", "test_evidence": {"total": 3}})
    verdict_summary, verdict_structured = rd.normalize_chat_result(verdict_only)
    assert verdict_summary == ""
    assert verdict_structured == {"verdict": "pass", "test_evidence": {"total": 3}}


def test_chat_message_structured_result_roundtrip():
    conv_id = sm.create_conversation(990078, "gitcode:test/i7822", title="Issue #7822")
    structured = {"actions": ["a1"], "conclusion": "done", "artifacts": ["PR #1"]}
    sm.add_message(conv_id, "agent", "[ISSUE Agent] done",
                   structured_result=structured)
    msgs = sm.get_messages(conv_id, limit=10)
    msg = [m for m in msgs if m["conversation_id"] == conv_id and m["role"] == "agent"][-1]
    assert msg["content"] == "[ISSUE Agent] done"
    assert msg["structured_result"]["conclusion"] == "done"
    assert msg["structured_result"]["artifacts"] == ["PR #1"]
    sm.add_message(conv_id, "agent", "plain")
    plain = [m for m in sm.get_messages(conv_id, limit=10) if m["role"] == "agent"][-1]
    assert plain["structured_result"] is None


def _patch_gitrepo(monkeypatch, handler):
    calls = []

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"provider": provider, "method": method, "url": url, "payload": payload})
        return handler(method, url, payload, len(calls))

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def test_gitrepo_create_accepts_description_alias_and_verifies_body(monkeypatch):
    state = {"gets": 0}

    def handler(method, url, payload, n):
        if method == "POST":
            return {"number": 7822}
        state["gets"] += 1
        return {"number": 7822, "body": "需求正文\n<!-- grape-auto-comment -->"}

    calls = _patch_gitrepo(monkeypatch, handler)
    resp = gra.create_issue(
        "grape-dev", "grape",
        gra.IssueCreateBody(title="t", description="需求正文"),
        user=_USER, p="gitcode")
    assert resp["number"] == 7822
    post = [c for c in calls if c["method"] == "POST"][0]
    assert post["payload"]["body"].startswith("需求正文")
    assert state["gets"] == 1


def test_gitrepo_create_compensates_missing_body(monkeypatch):
    state = {"gets": 0, "patches": []}

    def handler(method, url, payload, n):
        if method == "POST":
            return {"number": 7823}
        if method == "PATCH":
            state["patches"].append(payload)
            return {"ok": True}
        state["gets"] += 1
        if state["gets"] == 1:
            return {"number": 7823, "body": ""}
        return {"number": 7823, "body": "需求正文\n<!-- grape-auto-comment -->"}

    _patch_gitrepo(monkeypatch, handler)
    resp = gra.create_issue(
        "grape-dev", "grape",
        gra.IssueCreateBody(title="t", body="需求正文"),
        user=_USER, p="gitcode")
    assert resp["number"] == 7823
    assert state["patches"], "missing body should trigger compensation write"
    assert "需求正文" in state["patches"][0]["body"]


def test_gitrepo_create_reports_body_not_applied(monkeypatch):
    def handler(method, url, payload, n):
        if method == "POST":
            return {"number": 7824}
        if method == "PATCH":
            raise RuntimeError("patch unsupported")
        return {"number": 7824, "body": ""}

    _patch_gitrepo(monkeypatch, handler)
    with pytest.raises(HTTPException) as exc:
        gra.create_issue(
            "grape-dev", "grape",
            gra.IssueCreateBody(title="t", description="需求正文"),
            user=_USER, p="gitcode")
    assert exc.value.status_code == 422
    detail = exc.value.detail
    assert detail["error_code"] == "issue_body_not_applied"
    assert detail["created"] is True
    assert detail["issue_number"] == 7824


def _run_create_task(monkeypatch, get_issue_seq, update_body_side_effect=None,
                     readback_error=False):
    captured = {}
    get_calls = {"n": 0}

    def fake_get_issue(self, number, timeout=30.0):
        if readback_error:
            raise RuntimeError("readback unavailable")
        idx = get_calls["n"]
        get_calls["n"] += 1
        return get_issue_seq[min(idx, len(get_issue_seq) - 1)]

    def fake_update_body(self, number, body, title="", timeout=30):
        captured["update_body"] = (number, body, title)
        if update_body_side_effect is not None:
            return update_body_side_effect()
        return {"ok": True}

    def fake_create_unified(api_token, provider, owner, repo, title, body_text="", **kw):
        captured["create_args"] = (title, body_text)
        return {"number": 7825}

    def fake_ensure(repo_key, issue_num, title, description="", **kw):
        captured["ensure"] = (repo_key, issue_num, title, description)
        return (11, True) if kw.get("return_created") else 11

    def fake_pipeline(*a, **k):
        return {"seq": 0}

    def fake_warm(*a, **k):
        return None

    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)
    monkeypatch.setattr(ics, "_create_issue_unified", fake_create_unified)
    monkeypatch.setattr(ics, "ensure_issue_task", fake_ensure)
    monkeypatch.setattr(ics, "_attach_list", lambda *a, **k: [])
    monkeypatch.setattr(ics, "_get_user_id_by_gitcode", lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scenes", lambda *a, **k: [{"id": "s"}])
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.public.ensure_issue_card", lambda *a, **k: None)
    monkeypatch.setattr("src.api.session_store.set_issue_stage", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline", fake_pipeline)
    monkeypatch.setattr("src.domains.runtime.engine.service.warm_knowledge_cache", fake_warm)
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue", fake_get_issue)
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.update_issue_body",
                        fake_update_body)
    body = ics.TaskCreateBody(repo_key="gitcode:test/i7822", title="Chat 建单",
                              description="Chat 任务描述")
    user = {"id": 1, "username": "alice", "auth_type": "internal", "token": "tok"}
    return body, user, captured


def test_create_task_body_passthrough_and_compensation(monkeypatch):
    body, user, captured = _run_create_task(
        monkeypatch,
        [{"number": 7825, "body": ""}, {"number": 7825, "body": "Chat 任务描述"}],
    )
    result = asyncio.run(ics.create_task_via_issue(body, user))
    assert result["ok"] is True
    assert captured["create_args"][1] == "Chat 任务描述"
    assert captured["update_body"][1] == "Chat 任务描述"
    assert captured["ensure"][3] == "Chat 任务描述"
    assert result["issue_number"] == 7825


def test_create_task_body_mismatch_returns_422(monkeypatch):
    body, user, captured = _run_create_task(
        monkeypatch,
        [{"number": 7825, "body": ""}, {"number": 7825, "body": ""}],
        update_body_side_effect=lambda: {"error": "unsupported"},
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ics.create_task_via_issue(body, user))
    assert exc.value.status_code == 422
    assert exc.value.detail["error_code"] == "issue_body_not_applied"
    assert exc.value.detail["created"] is True
    assert exc.value.detail["issue_number"] == 7825
    assert captured["create_args"][1] == "Chat 任务描述"


def test_create_task_body_readback_unavailable_warns_and_succeeds(monkeypatch, caplog):
    body, user, captured = _run_create_task(
        monkeypatch, [{"number": 7825, "body": "Chat 任务描述"}], readback_error=True)
    result = asyncio.run(ics.create_task_via_issue(body, user))
    assert result["ok"] is True
    assert captured["create_args"][1] == "Chat 任务描述"
    assert "update_body" not in captured
    assert any("readback unavailable" in rec.message for rec in caplog.records)


def test_gitrepo_create_body_readback_unavailable_warns_and_succeeds(monkeypatch, caplog):
    def handler(method, url, payload, n):
        if method == "POST":
            return {"number": 7827}
        raise RuntimeError("readback unavailable")

    _patch_gitrepo(monkeypatch, handler)
    resp = gra.create_issue(
        "grape-dev", "grape",
        gra.IssueCreateBody(title="t", description="需求正文"),
        user=_USER, p="gitcode")
    assert resp["number"] == 7827
    assert any("readback unavailable" in rec.message for rec in caplog.records)


def test_issue_create_verification_reports_problems_with_semantic_fields():
    report = fields.verify_issue_create_result(
        9,
        sent_body="正文",
        priority=3,
        issue_type="",
        read_issue=lambda: {"number": 9, "priority": 1, "body": "正文"},
        update_body=lambda: None,
        warn=lambda msg: None)
    assert report.field_problem["priority"] == {"requested": 3, "actual": 1}
    assert report.body_problem is None
    assert report.body_compensated is False


def test_chat_agent_message_and_done_payload_normalize_structured_result(monkeypatch):
    captured = []

    def fake_add_message(*args, **kwargs):
        captured.append((args, kwargs))
        return 1

    monkeypatch.setattr(chat_mod, "add_message", fake_add_message)
    raw = json.dumps({
        "actions": ["修改代码"],
        "conclusion": "已完成修复",
        "next_step": "a2a_qa",
        "artifacts": ["PR #9"],
    }, ensure_ascii=False)
    chat_mod._add_agent_message("conv1", raw, task_id="chat_t1", generate_status=2, plugins=["p"])
    args, kwargs = captured[0]
    assert args[:3] == ("conv1", "agent", "已完成修复")
    assert kwargs["structured_result"]["next_step"] == "a2a_qa"
    assert "；" not in args[2]
    payload = chat_mod._chat_done_payload(raw, conversation_id="conv1")
    assert payload["text"] == "已完成修复"
    assert payload["structured_result"]["actions"] == ["修改代码"]


def test_chat_task_manager_carries_structured_result_in_done_event():
    from src.api.chat_task_manager import ChatTask

    task = ChatTask("chat_t2", "conv2", "1", "alice")
    task.push_event("done", {"text": "已完成", "structured_result": {"verdict": "pass"}})
    assert task.structured_result == {"verdict": "pass"}
    assert "structured_result" in task.events[-1]


def test_chat_done_payload_for_verdict_only_keeps_structured_without_raw_json():
    raw = json.dumps({"verdict": "pass", "test_evidence": {"total": 2}})
    payload = chat_mod._chat_done_payload(raw)
    assert payload["text"] == ""
    assert payload["structured_result"]["verdict"] == "pass"
    assert "verdict" not in payload["text"]


def test_create_task_real_unified_path_persists_body_and_gitrepo_reads_same_body(monkeypatch):
    store = {"issue": None, "calls": []}

    class FakeVcs:
        def __init__(self, provider, token, owner, repo):
            self.provider = provider

        def create_issue(self, title, body="", assignee="", timeout=30,
                         priority=None, issue_type=""):
            store["issue"] = {"number": 7828, "title": title, "body": body}
            store["calls"].append(("create", body))
            return {"number": 7828}

        def get_issue(self, number, timeout=30.0):
            return dict(store["issue"] or {"number": number, "body": ""})

        def update_issue_body(self, number, body, title="", timeout=30):
            store["issue"]["body"] = body
            store["calls"].append(("update", body))
            return {"ok": True}

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.VcsApiClient", FakeVcs)
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)
    monkeypatch.setattr(ics, "ensure_issue_task", lambda *a, **k: ((11, True) if k.get("return_created") else 11))
    monkeypatch.setattr(ics, "_attach_list", lambda *a, **k: [])
    monkeypatch.setattr(ics, "_get_user_id_by_gitcode", lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scenes", lambda *a, **k: [{"id": "s"}])
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.public.ensure_issue_card", lambda *a, **k: None)
    monkeypatch.setattr("src.api.session_store.set_issue_stage", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0})
    monkeypatch.setattr("src.domains.runtime.engine.service.warm_knowledge_cache",
                        lambda *a, **k: None)
    body = ics.TaskCreateBody(repo_key="gitcode:test/i7822", title="Chat 建单",
                              description="Chat 任务描述")
    user = {"id": 1, "username": "alice", "auth_type": "internal", "token": "tok"}
    result = asyncio.run(ics.create_task_via_issue(body, user))
    assert result["ok"] is True
    assert store["issue"]["body"] == "Chat 任务描述"
    assert not [c for c in store["calls"] if c[0] == "update"]

    def fake_req(provider, method, url, token, payload=None):
        assert method == "GET"
        return dict(store["issue"])

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    read = gra.get_issue("test", "i7822", 7828, user=_USER, p="gitcode")
    assert read["body"] == "Chat 任务描述"


def test_result_field_schema_shared_between_backend_and_frontend():
    import pathlib
    import re

    view = pathlib.Path(__file__).resolve().parents[2] / (
        "src/api/frontend/app/src/views/ChatView.vue")
    text = view.read_text(encoding="utf-8")
    keys = tuple(re.findall(
        r"\{ key: '([a-z_]+)', label: 'result\.[a-z_]+' \}", text))
    assert keys == rd.RESULT_FIELDS
    assert "verdict" in keys and "test_evidence" in keys


def test_chat_message_columns_single_source():
    rt = importlib.import_module("src.domains.runtime.public")
    assert rt._MSG_COLS == ", ".join(rt.CHAT_MESSAGE_COLUMNS)
    assert "structured_result" in rt.CHAT_MESSAGE_COLUMNS
    assert "structured_result" in rt._MSG_BASE_INSERT_COLUMNS
    assert "structured_result" in rt._MSG_TASK_INSERT_COLUMNS
    assert rt._insert_sql("chat_messages", rt._MSG_BASE_INSERT_COLUMNS).count("?") == 5
    from src.domains.runtime import schema_ddl
    for column in rt.CHAT_MESSAGE_COLUMNS:
        assert column in schema_ddl._CHAT_MESSAGES_DDL


def test_chat_route_stream_persists_structured_result_and_done_payload(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    from src.kernel.session_manager import db, db_lock

    uid = 990079

    def fake_user():
        return {"id": uid, "username": "i7822_chat"}

    app.dependency_overrides[get_current_user] = fake_user
    app.dependency_overrides[get_current_user_or_api_key] = fake_user
    client = TestClient(app)
    raw = json.dumps({
        "actions": ["修改代码"],
        "conclusion": "Chat 完成",
        "next_step": "a2a_qa",
        "artifacts": ["PR #18"],
    }, ensure_ascii=False)

    def fake_stream_agent(prompt, cwd, session_id="", **kw):
        yield ("text", raw)
        yield ("done", {"exit_code": 0, "text": raw, "oc_session_id": ""})

    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT id FROM agent_runtimes WHERE credential_id=0 "
                "AND lower(name)='opencode' AND healthy=1").fetchone()
            if row:
                rid = row[0]
            else:
                c.execute(
                    "INSERT INTO agent_runtimes (name, display_name, credential_id, "
                    "installed, healthy, status, scope, owner_id) "
                    "VALUES ('opencode','i7822_local',0,1,1,'online','global','')")
                db.commit()
                rid = c.lastrowid
        with patch("src.domains.runtime.routes.chat._get_chat_config",
                   return_value={"backend": "opencode", "runtime_id": rid}), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent",
                   side_effect=fake_stream_agent):
            r = client.post("/api/chat/send/stream", json={"message": "hi"})
        assert r.status_code == 200
        done = None
        for line in r.text.splitlines():
            if line.startswith("data: "):
                evt = json.loads(line[len("data: "):])
                if evt.get("type") == "done":
                    done = evt
        assert done is not None
        assert done["text"] == "Chat 完成"
        assert done["structured_result"]["next_step"] == "a2a_qa"
        cid = done["conversation_id"]
        listed = client.get(f"/api/chat/messages/{cid}").json()["messages"]
        agent = [m for m in listed if m["role"] == "agent"][-1]
        assert agent["content"] == "Chat 完成"
        assert agent["structured_result"]["actions"] == ["修改代码"]
    finally:
        app.dependency_overrides.clear()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM chat_messages WHERE conversation_id IN "
                      "(SELECT id FROM chat_conversations WHERE user_id=?)", (uid,))
            c.execute("DELETE FROM chat_conversations WHERE user_id=?", (uid,))
            c.execute("DELETE FROM agent_runtimes WHERE display_name='i7822_local'")
            db.commit()