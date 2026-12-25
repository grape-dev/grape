"""Issue #4553：A2A 终态放行与结构化未派发回执回归。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


class TestA2ATerminalRelease4553(A2AGuardTestBase):
    def _body(self, *, agent="coding", context="Issue #4553 新派发",
              idempotency_key="", force=False):
        body = {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": "",
                "context": context,
            },
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if force:
            body["force"] = True
        return body

    def test_completed_event_allows_new_handoff_without_force(self):
        client = self._setup()
        old_seq = self._seed_event(agent="coding", status="completed")
        resp = client.post(
            "/api/a2a", json=self._body(context="用户新评论要求继续处理"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0 and data["seq"] != old_seq, data
        assert len(self._events_for("coding")) == 2

    def test_running_event_still_blocks_and_reports_structured_fields(self):
        client = self._setup()
        old_seq = self._seed_event(agent="coding", status="running")
        resp = client.post(
            "/api/a2a", json=self._body(context="新评论触发的另一诉求"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("dispatched") is False, data
        assert data.get("existing_seq") == old_seq, data
        assert data.get("existing_status") == "running", data
        assert data.get("reason"), data
        assert len(self._events_for("coding")) == 1

    def test_successful_dispatch_carries_dispatched_true(self):
        """正向回归：成功派发路径的响应携带 dispatched=True（#4553）。"""
        client = self._setup()
        self._seed_event(agent="coding", status="completed")
        with patch("src.domains.runtime.a2a_dispatch._enforce_dispatch_pre_gates",
                   return_value=None), \
                patch("src.domains.runtime.pipeline.event_pipeline."
                      "_enqueue_pipeline_task", return_value="fake-tid"), \
                patch("src.api.a2a_dispatch_rate_limit.admit",
                      return_value={"allowed": True}), \
                patch("src.kernel.prompt_builder.build_devops_agent_prompt",
                      return_value="fake-prompt"):
            resp = client.post(
                "/api/a2a", json=self._body(context="新评论触发派发"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("dispatched") is True, data

    def test_explicit_key_completed_replays_with_force(self):
        """A14 兼容：completed 默认不重派，需 force=true 放行。"""
        client = self._setup()
        from src.domains.runtime.event_store import append_event, update_event_complete
        key = "issue-5-a2a-coding"
        old_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "上一轮"},
            status="completed", idempotency_key=key)
        assert old_seq > 0
        update_event_complete(old_seq, "completed", result="上一轮完成")

        # A14: completed without force → idempotent hit (no new event)
        resp = client.post(
            "/api/a2a", json=self._body(context="用户新评论追加诉求",
                                       idempotency_key=key))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("idempotent"), data

        # A14: completed with force=true → replay and supersede old event
        resp = client.post(
            "/api/a2a", json=self._body(context="用户新评论追加诉求",
                                       idempotency_key=key, force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0 and data["seq"] != old_seq, data
        assert not data.get("idempotent"), data
        from src.domains.runtime.event_store import find_event_by_seq
        old = find_event_by_seq(REPO_KEY, old_seq)
        assert old and old.get("status") == "superseded", old

    def test_window_duplicate_does_not_match_completed(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate
        self._clean()
        seq = self._seed_event(agent="coding", status="completed")
        assert find_window_duplicate(REPO_KEY, "5", "coding", "default") == {}
        assert seq > 0


def test_skip_response_carries_dispatched_false_and_existing_status():
    from src.domains.runtime.routes.webhook import _a2a_guard_skip_response
    with patch("src.api.a2a_dispatch_guard.record_skip"), \
            patch("src.api.a2a_dispatch_guard.detect_dispatch_storm"):
        resp = _a2a_guard_skip_response(
            REPO_KEY, "5", "coding", "default", "duplicate_key",
            {"seq": 77, "status": "running"})
    data = json.loads(resp.body)
    assert data["dispatched"] is False, data
    assert data["existing_seq"] == 77, data
    assert data["existing_status"] == "running", data
    assert data["reason"], data


def test_contract_and_docs_declare_dispatched_and_terminal_release():
    root = Path(__file__).resolve().parents[2]
    schema = json.loads((root / "contracts" / "a2a_handoff_response.schema.json").read_text())
    assert "dispatched" in schema["properties"]
    req_schema = json.loads((root / "contracts" / "a2a_handoff.schema.json").read_text())
    assert "4553" in req_schema["properties"]["idempotency_key"]["description"]
    for rel in ("docs/openapi/12-a2a.md", "help/api/12-a2a.md"):
        text = (root / rel).read_text()
        assert "dispatched" in text and "#4553" in text, rel