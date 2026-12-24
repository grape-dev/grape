# -*- coding: utf-8 -*-
"""Issue #5339：A2A 同 issue+agent 活跃去重的可读原因与可执行恢复建议。

覆盖验收：
- 409 冲突响应含可读 message、机器可读 dedup_reason_code 与 suggested_actions；
- message/reason/suggested_actions 同步进 detail，兼容仅解析 detail 的存量 CLI；
- 至少一条恢复建议（queue=true）可执行，按建议调用返回 skipped=queued。
"""
import json

from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean_all():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:owner/repo%'")
        c.execute("DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:owner/repo%'")
        c.execute("DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:owner/repo%'")
        db.commit()


def _action_names(data):
    return {a.get("action") for a in (data.get("suggested_actions") or [])}


class TestActiveDedupRecovery5339(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_all()

    def teardown_method(self, method):
        _clean_all()
        super().teardown_method()

    def _body(self, context="issue stage cross-channel", **extra):
        body = {"agent": "issue", "payload": {
            "repository": "owner/repo", "account": "owner/repo",
            "issue_number": "5", "context": context}}
        body.update(extra)
        return body

    def _seed_running_issue_updated(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.event_store import (
            claim_event_guard, update_event_guard_seq)
        seq = append_event(
            repo_key=REPO_KEY, event_type="issue_updated", title="issue #5 updated",
            issue_id="#5", agent_type="issue", status="running",
            payload={"issue_number": "5", "context": "issue_updated"})
        assert seq > 0
        assert claim_event_guard(REPO_KEY, "#5", "issue") is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", seq)
        return seq

    def test_cross_channel_409_exposes_readable_reason_and_suggestions(self):
        client = self._setup()
        holder_seq = self._seed_running_issue_updated()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active"
        assert data["existing_seq"] == holder_seq
        assert data["message"], "409 必须有可读 message"
        assert str(holder_seq) in data["message"]
        assert data["dedup_reason_code"] == "duplicate_active_event"
        # 存量 CLI 只读 detail.message：服务端必须镜像，避免回落到 request failed。
        assert data["detail"]["message"] == data["message"]
        assert data["detail"]["reason_code"] == data["reason_code"]
        actions = data["suggested_actions"]
        assert actions, "必须给出至少一条可执行恢复建议"
        names = _action_names(data)
        assert {"queue", "allow_queue", "idempotency_key"} <= names, names
        queue_action = next(a for a in actions if a["action"] == "queue")
        assert queue_action["params"]["queue"] is True
        assert "queued" in queue_action["expected_result"]

    def test_follow_queue_suggestion_returns_skipped_queued(self):
        client = self._setup()
        holder_seq = self._seed_running_issue_updated()
        conflict = client.post("/api/a2a", json=self._body()).json()
        queue_action = next(
            a for a in conflict["suggested_actions"] if a["action"] == "queue")
        # 按建议调用：params 原样并入请求体。
        resp = client.post("/api/a2a", json=self._body(**queue_action["params"]))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "queued", data
        assert data["queued"] is True
        assert data["existing_seq"] == holder_seq
        assert data["queue_seq"] > 0

    def test_duplicate_a2a_response_mirrors_detail_message(self):
        from src.domains.runtime.routes.webhook import _duplicate_a2a_skip_response
        resp = _duplicate_a2a_skip_response("coding", REPO_KEY, 424242)
        data = json.loads(resp.body)
        assert data["skipped"] == "duplicate_a2a"
        assert data["dedup_reason_code"] == "duplicate_active_event"
        assert data["detail"]["message"] == data["message"]
        assert "queue=true" in data["message"]
        assert {"queue", "allow_queue", "idempotency_key"} <= _action_names(data)
