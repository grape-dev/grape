import json, os
import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.pipeline import event_pipeline
from src.domains.runtime.engine import service
from src.domains.runtime.event_store import append_event


def _evt_body(issue_id="#5", etype="issue_opened"):
    return {
        "event_type": etype,
        "payload": {"issue": {"number": 5, "title": "登录超时", "body": "x"}, "action": "opened"},
        "issue_id": issue_id,
        "repository": "owner/repo",
    }


class TestExecutionModeSwitch:
    def teardown_method(self):
        os.environ.pop("DEVOPS_EXECUTION_MODE", None)

    def _clean(self):
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks")
            db.cursor().execute("DELETE FROM events WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
            db.cursor().execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%' OR id LIKE 'sess-m2-%'")
            db.cursor().execute("DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:owner/repo%'")
            db.cursor().execute("DELETE FROM agent_runtimes WHERE credential_id>0")
            db.cursor().execute("DELETE FROM runtime_credentials")
            db.commit()

    def test_mode_getter_meta(self, monkeypatch):
        monkeypatch.delenv("DEVOPS_EXECUTION_MODE", raising=False)
        self._clean()
        service.set_execution_mode("queue_remote")
        assert service.get_execution_mode() == "queue_remote"
        service.set_execution_mode("direct")
        assert service.get_execution_mode() == "direct"
        service.set_execution_mode("")

    def test_queue_mode_enqueues_not_executes(self):
        self._clean()
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        import src.domains.runtime.pipeline.event_pipeline as ep
        raw = json.dumps(_evt_body()).encode()
        headers = {"X-GitCode-Event": "Issue Hook"}
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO event_route_config (repo_key, event_type, skill) VALUES (?,?,?)",
                ("", "issue_opened", "issue"))
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                "VALUES ('hm2q','m2-cred','m2-dev','global','tester','active')")
            _cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                "VALUES ('opencode','opencode',?, 'online', datetime('now'), 'global', '', 1, 1)", (_cid,))
            _rid = c.lastrowid
            c.execute(
                "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable) "
                "VALUES ('sess-m2-q', 'gitcode:owner/repo', 'issue', ?, 'idle', 1)", (_rid,))
            db.commit()
        result = ep.run_pipeline(raw, headers, account="owner/repo")
        with db_lock:
            tasks = db.cursor().execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0]
            events = db.cursor().execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert tasks >= 1, "queue 模式应入队 agent_tasks"
        assert events >= 1, "应写 events 表"

    def test_direct_mode_executes(self):
        self._clean()
        os.environ["DEVOPS_EXECUTION_MODE"] = "direct"
        raw = json.dumps(_evt_body()).encode()
        headers = {"X-GitCode-Event": "Issue Hook"}
        ep_result = event_pipeline.run_pipeline(raw, headers, account="owner/repo")
        with db_lock:
            tasks = db.cursor().execute("SELECT COUNT(*) FROM agent_tasks WHERE status NOT IN ('failed')").fetchone()[0]
        assert tasks == 0, "direct 模式不应有非 failed 的 agent_tasks（引擎不可用时只创建 failed 快照）"


class TestTaskStatusAPI:
    def test_status_endpoint(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user
        import uuid
        def _fake_user():
            return {"id": 1, "username": "tester", "nickname": "T"}
        app.dependency_overrides[get_current_user] = _fake_user
        client = TestClient(app)
        tid = service.enqueue_task(
            agent_session_id="sess-api", runtime_id=1, prompt="p",
            repo_key="test/repo", agent_type="chat",
        )
        r = client.get(f"/api/runtime/tasks/{tid}/status")
        assert r.status_code == 200
        assert r.json()["status"] == "queued"
        r404 = client.get("/api/runtime/tasks/t_nonexistent/status")
        assert r404.status_code == 404
        app.dependency_overrides.clear()
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks")
            db.commit()

    def test_cancel_endpoint(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user
        def _fake_user():
            return {"id": 1, "username": "tester"}
        app.dependency_overrides[get_current_user] = _fake_user
        client = TestClient(app)
        tid = service.enqueue_task(
            agent_session_id="sess-cancel", runtime_id=1, prompt="p",
            repo_key="test/repo", agent_type="chat",
        )
        r = client.post(f"/api/runtime/tasks/{tid}/cancel")
        assert r.status_code == 200
        t = service.get_task(tid)
        assert t["status"] == "cancelled"
        app.dependency_overrides.clear()
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks")
            db.commit()
