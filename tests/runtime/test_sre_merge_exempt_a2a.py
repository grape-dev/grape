# -*- coding: utf-8 -*-
"""A2A 关闭码门禁对 sre 的定向放行（sre_merge_exempt）行为用例。

同一入口两种输入：合入自动关单 + 真实合入证据 → 放行；人工关单 → 仍拒绝。
"""
import json
import uuid

from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=5", (REPO_KEY,))
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=? AND event_type='pull_request_merged'",
                  (REPO_KEY,))
        db.commit()


def _seed(merge_driven: bool):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason, stage, owner_agent) "
            "VALUES (0, 'tester', ?, 5, 'closed after merge', 'completed', 'issue_closed', "
            "'pending_review', 'issue_closed')", (REPO_KEY,))
        if merge_driven:
            c.execute(
                "INSERT INTO grape_t_pr_issue_auto_close (repo_key, issue_number, pr_number, "
                "status, reason) VALUES (?, 5, 9001, 'closed', 'merged')", (REPO_KEY,))
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, payload) "
                "VALUES (?, '#5', 'pull_request_merged', 'sre', 'completed', ?)",
                (REPO_KEY, json.dumps({"object_attributes": {"iid": 9001, "action": "merge"}})))
        nodes = [{"tag": "sre", "id": "sre", "skill": "sre-cli", "enabled": True}]
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, "
            "is_active, pr_subscription_enabled) VALUES (?,?,?,?,1,0)",
            ("scene-sre-" + uuid.uuid4().hex[:6], "sre-only", REPO_KEY, json.dumps(nodes)))
        db.commit()


class TestSreClosedIssueA2A(A2AGuardTestBase):
    def _body(self):
        return {
            "agent": "sre",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "context": "release handoff",
            },
        }

    def setup_method(self, method):
        _clean()

    def teardown_method(self):
        _clean()
        super().teardown_method()

    def test_merge_autoclosed_issue_allows_release_handoff(self):
        _seed(merge_driven=True)
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "issue_closed", data
        assert data.get("reason_code") != "issue_closed", data

    def test_manual_close_without_merge_evidence_is_still_blocked(self):
        _seed(merge_driven=False)
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "issue_closed", data
