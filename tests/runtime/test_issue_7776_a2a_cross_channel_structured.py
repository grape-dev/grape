# -*- coding: utf-8 -*-
"""Issue #7776：/api/a2a 命中跨通道在途事件时返回结构化冲突字段。

覆盖：
- issue_comment 先触发 issue 站任务后，a2a handoff 到同 issue+agent 返回 409 +
  existing_seq / existing_status / agent_type / trigger_channel / suggested_action，
  且在 issue 节点在途互斥下不输出排队提示；
- 触发通道按既有事件类型归一（a2a_event → a2a，其它事件类型 → unknown）；
- 未绑定事件的阶段守卫 → unknown + pending_claim；
- 无在途事件时正常交办路径不变。
"""
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


class TestIssue7776StructuredCrossChannel(A2AGuardTestBase):
    def _body(self, context="handoff after issue_comment", queue=False):
        body = {"agent": "issue", "payload": {
            "repository": "owner/repo", "account": "owner/repo",
            "issue_number": "5", "context": context}}
        if queue:
            body["queue"] = True
        return body

    def test_issue_comment_then_a2a_handoff_returns_structured_conflict(self):
        from src.domains.runtime.event_store import append_event

        client = self._setup()
        holder_seq = append_event(
            repo_key=REPO_KEY, event_type="issue_comment", title="issue #5 comment",
            issue_id="#5", agent_type="issue", status="running",
            payload={"issue_number": "5", "context": "issue_comment"})
        assert holder_seq > 0

        resp = client.post("/api/a2a", json=self._body(queue=True))
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active", data
        assert data["error_code"] == "A2A_GATE_CROSS_CHANNEL_ACTIVE", data
        assert data["existing_seq"] == holder_seq, data
        assert data["existing_status"] == "running", data
        assert data["agent_type"] == "issue", data
        assert data["trigger_channel"] == "issue_comment", data
        assert data["suggested_action"] == "wait_or_skip", data
        assert data["detail"]["trigger_channel"] == "issue_comment", data
        assert data["detail"]["suggested_action"] == "wait_or_skip", data
        assert data["detail"].get("mutex_reason") == "issue_node_inflight_mutex", data
        assert data["queueable"] is False, data
        assert data.get("retry_with_queue") is False, data
        assert data.get("action") != "retry_with_queue_true", data
        assert not data.get("suggested_actions"), data
        assert data["queue"] is False, data
        assert data.get("queued") is not True, data
        assert "returns skipped=queued" not in data["message"], data
        assert self._events_for("issue") == [], "同阶段在跑时不得新建 a2a 事件"

    def test_trigger_channel_normalizes_a2a_event_type(self):
        client = self._setup()
        holder_seq = self._seed_event(
            agent="issue", status="running", scene_id="issue7776-other")
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active", data
        assert data["trigger_channel"] == "a2a", data
        assert data["existing_seq"] == holder_seq, data
        assert data["agent_type"] == "issue", data
        assert data["existing_status"] == "running", data
        assert data["suggested_action"] == "wait_or_skip", data
        assert data["queueable"] is False, data

    def test_trigger_channel_normalizes_non_channel_event_type(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event

        labeled_seq = append_event(
            repo_key=REPO_KEY, event_type="issue_labeled", title="issue #5 labeled",
            issue_id="#5", agent_type="issue", status="running",
            payload={"issue_number": "5", "context": "issue_labeled"})
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active", data
        assert data["trigger_channel"] == "unknown", data
        assert data["existing_seq"] == labeled_seq, data
        assert data["suggested_action"] == "wait_or_skip", data

    def test_unbound_stage_guard_reports_pending_claim(self):
        client = self._setup()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO event_active_guard "
                "(repo_key, issue_id, agent_type, seq, created_at) "
                "VALUES (?, '#5', 'issue', 0, datetime('now'))",
                (REPO_KEY,))
            db.commit()

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active", data
        assert data["existing_seq"] == 0, data
        assert data["trigger_channel"] == "unknown", data
        assert data["agent_type"] == "issue", data
        assert data["suggested_action"] == "wait_or_skip", data
        assert data["details"]["pending_claim"] is True, data

    def test_normal_handoff_without_inflight_event_unchanged(self):
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body("normal handoff"))
        assert resp.status_code in (200, 201, 202), resp.text
        data = resp.json()
        assert data.get("skipped") != "cross_channel_active", data
        events = self._events_for("issue")
        assert events, "无在途事件时正常交办应创建 a2a 事件"
