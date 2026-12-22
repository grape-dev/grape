"""Issue #7018：同 head 判重的 200 跳过信封主文案补齐 force 解除指引。

事件命中（``last_qa_seq>0``）与平台锚点命中（``last_qa_seq=0``）两条 dedupe
路径的 ``message`` / ``detail.message`` 都给出顶层 ``force`` 与
``payload.force`` 两份可复制命令及合规边界；force 仍经实际请求路径放行。
"""
from src.domains.runtime.pr_review_anchor import SOURCE_PLATFORM, upsert_anchor
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import (
    REPO_KEY, A2AGuardTestBase, append_qa_event,
)

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
KEY_R5 = "coding-pr564-fix-qa-r5"


class TestQASameHeadForceMessage(A2AGuardTestBase):

    def _body(self):
        return {
            "agent": "qa",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": PR,
                "context": "再触发一次相同的 QA 复审",
            },
        }

    def _patch_live_head(self, monkeypatch):
        from src.domains.runtime.engine import repogit

        monkeypatch.setattr(
            repogit, "resolve_pr_head_from_api",
            lambda repo_key, pr_number, attempts=1: {
                "sha": HEAD, "ref": "feat/practice-tag", "reason": ""})

    def _patch_window_off(self, monkeypatch):
        from src.api import a2a_dispatch_guard
        monkeypatch.setattr(a2a_dispatch_guard,
                            "A2A_IDEMPOTENCY_WINDOW_SECONDS", 0)

    def _clear_anchor(self):
        with db_lock:
            db.cursor().execute(
                "DELETE FROM grape_t_pr_review_anchor WHERE repo_key=?",
                (REPO_KEY,))
            db.commit()

    def _assert_force_guide_in_message(self, data):
        message = data["message"]
        force = data["force"]
        assert isinstance(force, dict), data
        assert message == data["detail"]["message"] == data["details"]["message"]
        assert force["command"] in message, message
        assert force["command_payload_force"] in message, message
        assert '"force":true' in force["command"], force
        assert '"force":true' in force["command_payload_force"], force
        assert "payload.force" in message, message
        assert force["boundary"] in message, message

    def test_event_hit_skip_message_and_detail_carry_force_guide(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._patch_window_off(monkeypatch)
        seq = append_qa_event("PR 复审通过", key=KEY_R5)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["skipped"] == "qa_review_same_head_duplicate", data
        assert data["reason"] == f"qa_review_same_head_duplicate:{seq}", data
        assert data["reason_code"] == "qa_review_same_head_duplicate", data
        assert data["retryable"] is False, data
        assert data["ok"] is False, data
        assert isinstance(data["hint"], str) and data["hint"], data
        assert data["dedupe_kind"] == "same_head_same_round", data
        assert data["reuse_event_seq"] == seq, data
        assert data["reuse_conclusion"] is True, data
        self._assert_force_guide_in_message(data)

        assert [r[0] for r in self._events_for("qa")] == [seq]

    def test_anchor_only_skip_message_and_detail_carry_force_guide(self, monkeypatch):
        client = self._setup()
        self._clear_anchor()
        upsert_anchor(REPO_KEY, PR, HEAD, anchor_source=SOURCE_PLATFORM)
        self._patch_live_head(monkeypatch)
        self._patch_window_off(monkeypatch)
        try:
            resp = client.post("/api/a2a", json=self._body())
            assert resp.status_code == 200, resp.text
            data = resp.json()

            assert data["skipped"] == "qa_review_same_head_duplicate", data
            assert data["dedupe_kind"] == "platform_anchor", data
            assert data["reuse_event_seq"] == 0, data
            assert data["reuse_conclusion"] is False, data
            assert data["anchor_source"] == SOURCE_PLATFORM, data
            assert ("No completed QA event conclusion is reused."
                    in data["message"]), data
            self._assert_force_guide_in_message(data)
            assert not self._events_for("qa")
        finally:
            self._clear_anchor()

    def test_payload_force_bypasses_same_head_dedupe(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._patch_window_off(monkeypatch)
        append_qa_event("PR 复审通过", key=KEY_R5)

        body = self._body()
        body["payload"]["force"] = True
        resp = client.post("/api/a2a", json=body)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_same_head_duplicate", data
        assert data["seq"] > 0, data