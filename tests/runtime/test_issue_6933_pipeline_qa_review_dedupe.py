"""Issue #6933：pull_request_updated 的 pipeline QA 派发按「实际已审 head」去重。

``run_a2a_dispatch`` 的 #6675 折叠只覆盖 A2A 端点与队列 drain；pipeline 阶段派发
与 PR 订阅绕过它。同 head 的 PR 更新若不再折叠，就会再起一个 QA 会话空转。
"""
from src.domains.runtime.event_store import append_event
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "3856"
HEAD = "9a19e00a11112222333344445555666677778888"
NEW_HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"


class TestPipelineQaReviewDedupe(A2AGuardTestBase):

    def _seed_completed_qa(self, head=HEAD, idempotency_key=""):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "_review_head_sha": head},
            status="completed", result="PR 复审完成",
            idempotency_key=idempotency_key)

    def _evt(self, event_type="pull_request_updated", payload=None):
        return {
            "type": event_type,
            "payload": payload or {
                "pull_request": {"number": int(PR), "head": {"sha": HEAD}},
            },
        }

    def _fold(self, evt, anchor=HEAD, seq=999999):
        from src.domains.runtime.pipeline.event_pipeline import (
            _qa_review_pipeline_dedupe,
        )
        return _qa_review_pipeline_dedupe(
            REPO_KEY, seq, evt, {"GRAPE_REVIEW_HEAD_SHA": anchor})

    def test_same_head_pull_request_update_is_folded(self):
        self._clean()
        self._seed()
        covered = self._seed_completed_qa()
        got = self._fold(self._evt())
        assert got.get("fold") is True
        assert got.get("covered_by_seq") == covered

    def test_advanced_head_is_not_folded(self):
        self._clean()
        self._seed()
        self._seed_completed_qa()
        evt = self._evt(payload={
            "pull_request": {"number": int(PR), "head": {"sha": NEW_HEAD}}})
        assert self._fold(evt, anchor=NEW_HEAD) == {}

    def test_higher_round_same_head_is_not_folded(self):
        self._clean()
        self._seed()
        self._seed_completed_qa(idempotency_key="coding-pr3856-fix-qa-r5")
        evt = self._evt(payload={
            "pull_request": {"number": int(PR), "head": {"sha": HEAD}},
            "qa_round": 6,
        })
        assert self._fold(evt) == {}

    def test_non_pull_request_updated_event_is_ignored(self):
        self._clean()
        self._seed()
        self._seed_completed_qa()
        assert self._fold(self._evt(event_type="pull_request_opened")) == {}

    def test_comment_only_rectification_is_allowed(self):
        self._clean()
        self._seed()
        self._seed_completed_qa()
        evt = self._evt(payload={
            "pull_request": {"number": int(PR), "head": {"sha": HEAD}},
            "context": "仅评论/登记类整改，未改代码",
        })
        assert self._fold(evt) == {}

    def test_enqueue_path_applies_dedupe_before_task_creation(self):
        """行为断言：同 head 的 QA 派发经 _enqueue_pipeline_task 被去重折叠，
        不创建 task（enqueue_task 未调用）；不同 head 放行（enqueue_task 调用）。"""
        from unittest.mock import patch
        from src.domains.runtime.pipeline.event_pipeline import _enqueue_pipeline_task
        from src.kernel.session_manager import db, db_lock

        self._clean()
        self._seed()

        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT id FROM agent_runtimes WHERE name='opencode' "
                "ORDER BY id DESC LIMIT 1").fetchone()
        assert row, "seed should create a runtime"
        runtime_id = row[0]

        # 种一条已完成的 QA 审查事件（同 head）
        self._seed_completed_qa()

        # 同 head → 去重折叠，不创建 task
        evt_same = self._evt()
        seq_same = append_event(
            repo_key=REPO_KEY, event_type="pull_request_updated",
            title="PR update", issue_id="#5", source="pipeline",
            agent_type="qa", summary="QA review",
            payload={"issue_number": "5", "pr_number": PR,
                     "pull_request": {"number": int(PR), "head": {"sha": HEAD}}},
            status="pending")

        with patch("src.domains.runtime.engine.service.enqueue_task") as mock_enqueue, \
                patch("src.domains.runtime.pipeline.event_pipeline."
                      "_card_node_retry_decision", return_value=None), \
                patch("src.kernel.prompt_builder.build_devops_agent_prompt",
                      return_value="fake-prompt"):
            result = _enqueue_pipeline_task(
                REPO_KEY, seq_same, "qa", "opencode", "", evt_same,
                0, "", runtime_id, issue_id="#5")

        assert result == "", f"same-head QA should be deduped, got {result!r}"
        mock_enqueue.assert_not_called()

        # 不同 head → 放行，创建 task
        evt_diff = self._evt(payload={
            "pull_request": {"number": int(PR), "head": {"sha": NEW_HEAD}}})
        seq_diff = append_event(
            repo_key=REPO_KEY, event_type="pull_request_updated",
            title="PR update", issue_id="#5", source="pipeline",
            agent_type="qa", summary="QA review",
            payload={"issue_number": "5", "pr_number": PR,
                     "pull_request": {"number": int(PR), "head": {"sha": NEW_HEAD}}},
            status="pending")

        with patch("src.domains.runtime.engine.service.enqueue_task",
                   return_value="fake-tid") as mock_enqueue2, \
                patch("src.domains.runtime.pipeline.event_pipeline."
                      "_card_node_retry_decision", return_value=None), \
                patch("src.kernel.prompt_builder.build_devops_agent_prompt",
                      return_value="fake-prompt"):
            result2 = _enqueue_pipeline_task(
                REPO_KEY, seq_diff, "qa", "opencode", "", evt_diff,
                0, "", runtime_id, issue_id="#5")

        assert result2 != "", "different-head QA should not be deduped"
        mock_enqueue2.assert_called_once()