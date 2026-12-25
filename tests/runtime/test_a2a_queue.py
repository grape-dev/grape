import json, os
import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service


class TestA2AQueue:
    def _clean(self):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks")
            c.execute("DELETE FROM events WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
            try:
                c.execute("DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
            except Exception:
                pass
            c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%' OR id LIKE 'sess-a2a-%'")
            c.execute("DELETE FROM agent_runtimes WHERE credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'a2a-cred-%')")
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'a2a-cred-%'")
            try:
                c.execute("DELETE FROM managed_repos WHERE repo_key='gitcode:owner/repo'")
            except Exception:
                pass
            try:
                c.execute("DELETE FROM issue WHERE repo_key='gitcode:owner/repo'")
            except Exception:
                pass
            db.commit()

    def _seed_managed_repo(self):
        with db_lock:
            c = db.cursor()
            try:
                c.execute(
                    "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                    "VALUES ('gitcode:owner/repo', 'owner', 'repo', 'owner/repo')")
                c.execute(
                    "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage, "
                    "owner_agent, scene_id, assignee) "
                    "VALUES (1, 'gitcode:owner/repo', 5, 'A2A 队列测试', 'processing', 'coding', "
                    "'coding', 'default', '')")
                db.commit()
            except Exception:
                pass

    def _a2a_body(self, agent="coding", issue_number="5"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": issue_number,
                "pr_number": "",
                "context": "测试 A2A 交办",
            },
        }

    def _seed_engine_and_session(self, agent="coding"):
        import uuid
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                "VALUES (?,?,?, 'global', 'tester', 'active')",
                ("h" + uuid.uuid4().hex, "a2a-cred-" + agent, "a2a-dev-" + agent))
            _cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                "VALUES ('opencode','opencode',?, 'online', datetime('now'), 'global', '', 1, 1)", (_cid,))
            _rid = c.lastrowid
            c.execute(
                "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable) "
                "VALUES (?, 'gitcode:owner/repo', ?, ?, 'idle', 1)",
                ("sess-a2a-" + agent, agent, _rid))
            db.commit()

    def teardown_method(self):
        os.environ.pop("DEVOPS_EXECUTION_MODE", None)

    def _post_a2a(self, client, body):
        return client.post("/api/a2a", json=body)

    def _task_counts(self):
        with db_lock:
            c = db.cursor()
            return {
                "tasks": c.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0],
                "a2a_events": c.execute("SELECT COUNT(*) FROM events WHERE event_type='a2a_event'").fetchone()[0],
            }

    def _latest_task(self):
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT id, event_seq, issue_id, agent_type, status, server_url "
                "FROM agent_tasks ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return {"id": row[0], "event_seq": row[1], "issue_id": row[2],
                "agent_type": row[3], "status": row[4], "server_url": row[5] or ""}

    def test_t1_queue_mode_enqueues(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        self._clean()
        self._seed_managed_repo()
        self._seed_engine_and_session()
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        client = TestClient(app)
        r = self._post_a2a(client, self._a2a_body())
        assert r.status_code == 200, r.text
        assert r.json().get("status") == "ok", r.text
        assert r.json().get("seq", 0) > 0, r.text
        t = self._latest_task()
        assert t is not None, "queue 模式应创建 agent_tasks"
        assert t["agent_type"] == "coding"
        assert t["issue_id"] == "#5"
        assert t["status"] in ("queued", "dispatched", "running")
        assert t["server_url"], "task 应带 server_url"

    def test_t2_direct_mode_no_task(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        self._clean()
        self._seed_managed_repo()
        os.environ["DEVOPS_EXECUTION_MODE"] = "direct"
        client = TestClient(app)
        before = self._task_counts()["tasks"]
        r = self._post_a2a(client, self._a2a_body())
        assert r.status_code == 200, r.text
        after = self._task_counts()
        assert after["tasks"] == before, "direct 模式不应创建 agent_tasks"
        assert after["a2a_events"] >= 1, "direct 模式仍应创建 a2a event"

    def test_t3_task_event_link(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        self._clean()
        self._seed_managed_repo()
        self._seed_engine_and_session()
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        client = TestClient(app)
        self._post_a2a(client, self._a2a_body())
        t = self._latest_task()
        assert t and t["event_seq"], "task 应有 event_seq"
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT seq, issue_id, agent_type FROM events WHERE seq=?", (t["event_seq"],)).fetchone()
        assert row, "event_seq 应存在对应 event"
        assert row[2] == "coding"
        from src.domains.mgmt.user.db import get_server_base_url
        assert t["server_url"] == get_server_base_url()

    def test_t5_worker_complete_writes_event(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.runtime.engine import service as svc
        self._clean()
        self._seed_managed_repo()
        self._seed_engine_and_session()
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        client = TestClient(app)
        self._post_a2a(client, self._a2a_body())
        t = self._latest_task()
        assert t, "应已入队"
        svc.complete_task(t["id"], '{"conclusion": "test done"}', exit_code=0)
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status FROM events WHERE seq=?", (t["event_seq"],)).fetchone()
            task = c.execute("SELECT status FROM agent_tasks WHERE id=?", (t["id"],)).fetchone()
        assert task[0] == "completed"
        assert row[0] == "completed", "events 应回写 completed"

    def test_t6_remote_mode_enqueues(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        self._clean()
        self._seed_managed_repo()
        self._seed_engine_and_session()
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        client = TestClient(app)
        self._post_a2a(client, self._a2a_body())
        assert self._latest_task() is not None, "queue_remote 应创建 agent_tasks"

    def test_t7_pipeline_executing(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.runtime.routes.pipeline import _running_issue_ids
        self._clean()
        self._seed_managed_repo()
        self._seed_engine_and_session()
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        client = TestClient(app)
        self._post_a2a(client, self._a2a_body())
        running = _running_issue_ids("gitcode:owner/repo")
        assert "#5" in running, f"A2A 入队后 _running_issue_ids 应含 #5, got {running}"

    def test_t8_webhook_still_enqueues(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        import src.domains.runtime.pipeline.event_pipeline as ep
        self._clean()
        self._seed_engine_and_session(agent="issue")
        os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
        raw = json.dumps({
            "event_type": "issue_comment",
            "payload": {"issue": {"number": 5, "title": "t", "body": "x"}, "action": "comment"},
            "issue_id": "#5",
            "repository": "owner/repo",
        }).encode()
        headers = {"X-GitCode-Event": "Note Hook"}
        with db_lock:
            db.cursor().execute(
                "INSERT OR REPLACE INTO event_route_config (repo_key, event_type, skill) VALUES (?,?,?)",
                ("", "issue_comment", "issue"))
            db.commit()
        ep.run_pipeline(raw, headers, account="owner/repo")
        with db_lock:
            tasks = db.cursor().execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0]
        assert tasks >= 1, "webhook queue 模式仍应入队（回归）"
