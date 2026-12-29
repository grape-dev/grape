"""Issue #7490：QA 复审派发守卫以 PR 实时 head 为唯一比对基准。

覆盖：head 前移无 force 放行、同 head 同轮折叠、派发锚点不污染已审 head、
live head 解析失败 fail-open 留痕。
"""
import json

from src.domains.runtime.event_store import append_event
from src.domains.runtime import event_store
from src.domains.runtime.engine import qa_review_dispatch_guard as guard
from src.domains.runtime.engine import qa_verdict_dispatch_guard as verdict_guard
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "601"
OLD_HEAD = "5330d00eaf12bc34de56fa78bc90de12fa34bc56"
NEW_HEAD = "673a6dfa1234567890abcdef1234567890abcdef"


class TestQAReviewLiveHeadGuard(A2AGuardTestBase):

    def _seed_qa(self, status="completed", payload=None, result="PR 复审完成",
                 key=""):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload=payload or {"issue_number": "5", "pr_number": PR,
                                "_review_head_sha": NEW_HEAD},
            status=status, result=result, idempotency_key=key)

    def _event_payload(self, seq):
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT payload, status FROM events WHERE seq=?",
                            (seq,)).fetchone()
        return json.loads(row[0] or "{}"), row[1]

    def _gate(self, monkeypatch, live, latest=None, key="new-key-7490",
              force=False):
        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (live, "" if live else "pr_query_failed"))
        if latest is not None:
            monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                                lambda *a, **k: latest)
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: {})
        return guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=force,
            idempotency_key=key)

    def test_head_advanced_allows_without_force(self, monkeypatch):
        self._clean()
        self._seed_qa(payload={"issue_number": "5", "pr_number": PR,
                               "reviewed_head_sha": OLD_HEAD})
        gate = self._gate(monkeypatch, live=NEW_HEAD)
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "qa_review_head_changed", gate

    def test_same_head_same_round_still_dedupes(self, monkeypatch):
        self._clean()
        seq = self._seed_qa(payload={"issue_number": "5", "pr_number": PR,
                                     "reviewed_head_sha": NEW_HEAD})
        gate = self._gate(monkeypatch, live=NEW_HEAD, key="new-key-7490")
        assert gate["action"] == "dedupe", gate
        assert gate["reason"] == "qa_review_same_head_duplicate", gate
        assert gate["last_qa_seq"] == seq, gate

    def test_dispatch_anchor_does_not_count_as_reviewed_head(self, monkeypatch):
        self._clean()
        # 现场轨迹：队列 drain 时 delivery_sha 对齐到新 head，但实际被审的是旧
        # head（_review_head_sha）。已审判定不得被派发锚点污染。
        self._seed_qa(payload={"issue_number": "5", "pr_number": PR,
                               "delivery_sha": NEW_HEAD,
                               "_review_head_sha": OLD_HEAD,
                               "reviewed_head_sha": OLD_HEAD})
        gate = self._gate(monkeypatch, live=NEW_HEAD)
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "qa_review_head_changed", gate

    def test_delivery_only_event_is_not_treated_as_reviewed(self, monkeypatch):
        self._clean()
        self._seed_qa(payload={"issue_number": "5", "pr_number": PR,
                               "delivery_sha": NEW_HEAD})
        assert verdict_guard.derive_reviewed_head_sha(
            {"delivery_sha": NEW_HEAD}) == ""
        gate = self._gate(monkeypatch, live=NEW_HEAD)
        assert gate["action"] == "allow", gate

    def test_live_head_unresolved_fails_open(self, monkeypatch):
        self._clean()
        self._seed_qa(payload={"issue_number": "5", "pr_number": PR,
                               "reviewed_head_sha": NEW_HEAD})
        gate = self._gate(monkeypatch, live="", key="new-key-7490")
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "live_head_unresolved_fail_open", gate

    def test_live_head_unresolved_does_not_fall_back_to_key_dedupe(self, monkeypatch):
        self._clean()
        self._seed_qa(payload={"issue_number": "5", "pr_number": PR,
                               "reviewed_head_sha": NEW_HEAD},
                      key="same-key-7490")
        gate = self._gate(monkeypatch, live="", key="same-key-7490")
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "live_head_unresolved_fail_open", gate

    def test_completion_does_not_persist_dispatch_anchor(self):
        self._clean()
        seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "delivery_sha": NEW_HEAD,
                     "_review_head_sha": OLD_HEAD},
            status="running")
        event_store.update_event_complete(seq, "completed",
                                          result="PR 复审完成，未记录被审 head")
        payload, status = self._event_payload(seq)
        assert status == "completed"
        assert "reviewed_head_sha" not in payload, payload
        assert "_reviewed_head_sha" not in payload, payload