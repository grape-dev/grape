"""Issue #6540：QA 同 head 判重区分「真实重复审查」与「仅评论/登记类整改回推复审」。

验收覆盖：
- head 未变、仅评论/登记类整改（未改代码）的 qa 派发放行并留痕；
- 普通「复审」语义（无整改声明）仍按真实重复审查拦截，幂等不被整体削弱；
- ``qa_review_same_head_duplicate`` 拒绝响应附可执行 ``force`` 指引
  （字段名 / 放置位置 / 示例 / 判重原因）。
"""
import json

from src.api.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
KEY_R5 = "coding-pr564-fix-qa-r5"


def _append_qa_event(result="QA 复审完成", head=HEAD, status="completed",
                     key="", extra_payload=None):
    payload = {"issue_number": "5", "pr_number": PR, "context": result}
    if head:
        payload["_review_head_sha"] = head
    if key:
        payload["idempotency_key"] = key
    if extra_payload:
        payload.update(extra_payload)
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
        payload=payload, status=status, result=result,
        idempotency_key=(key or ""))


class TestQACommentOnlyRectificationGuard(A2AGuardTestBase):

    def _guard(self, monkeypatch, context, latest=None, key=""):
        from src.domains.runtime import event_store
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard

        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (HEAD, ""))
        monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                            lambda *a, **k: latest or {})
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: {})
        payload = {"pr_number": PR, "context": context}
        if key:
            payload["idempotency_key"] = key
        return guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False, idempotency_key=key,
            dispatch_payload=payload)

    def _latest(self):
        return {"seq": 9, "status": "completed", "result": "QA 复审完成",
                "summary": "", "idempotency_key": KEY_R5,
                "payload": {"_review_head_sha": HEAD}}

    def test_comment_only_rectification_allows_same_head(self, monkeypatch):
        gate = self._guard(
            monkeypatch, "后续复审：仅登记 Issue 号段预留，未引入任何代码改动",
            latest=self._latest())
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "qa_review_comment_only_rectification", gate
        assert gate["rectification_source"], gate
        assert gate["last_qa_seq"] == 9, gate

    def test_no_code_change_without_followup_does_not_exempt(self, monkeypatch):
        gate = self._guard(monkeypatch, "无代码改动", latest=self._latest())
        assert gate["action"] == "dedupe", gate

    def test_cross_field_semantics_do_not_compose(self, monkeypatch):
        # 「登记类」与「整改」分处两字段不应拼成整改声明而放行。
        from src.domains.runtime import event_store
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard
        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (HEAD, ""))
        monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                            lambda *a, **k: self._latest())
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: {})
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False,
            dispatch_payload={"pr_number": PR, "context": "登记类",
                              "message": "整改"})
        assert gate["action"] == "dedupe", gate
        assert gate["rectification_source"] == "", gate

    def test_plain_re_review_mentioning_comment_category_dedupes(self, monkeypatch):
        gate = self._guard(
            monkeypatch, "请复审 PR 评论类问题并确认修复", latest=self._latest())
        assert gate["action"] == "dedupe", gate
        assert gate["reason"] == "qa_review_same_head_duplicate", gate
        assert gate["rectification_source"] == "", gate

    def test_plain_re_review_mentioning_registration_category_dedupes(
            self, monkeypatch):
        gate = self._guard(
            monkeypatch, "复审：检查登记类功能是否正常", latest=self._latest())
        assert gate["action"] == "dedupe", gate
        assert gate["reason"] == "qa_review_same_head_duplicate", gate

    def test_registration_feature_nouns_do_not_exempt(self, monkeypatch):
        # 号码登记/号段预留等是业务对象名称，不是整改声明，普通复审仍判重。
        for context in (
            "请复审号码登记功能",
            "复审：号段预留是否符合规范",
            "检查登记预留功能",
        ):
            gate = self._guard(monkeypatch, context, latest=self._latest())
            assert gate["action"] == "dedupe", (context, gate)
            assert gate["rectification_source"] == "", (context, gate)

    def test_same_idempotency_key_rectification_does_not_exempt(
            self, monkeypatch):
        # 同一幂等键回带整改文本仍是同一请求的重放，不能被豁免翻成 allow。
        gate = self._guard(
            monkeypatch, "仅评论整改，未改代码，请复审",
            latest=self._latest(), key=KEY_R5)
        assert gate["action"] == "dedupe", gate
        assert gate["idempotency_key_hit"] is True, gate

    def test_stale_low_round_rectification_does_not_exempt(self, monkeypatch):
        # 低轮收敛（#5202）命中不能被整改文本翻成 allow，否则低轮覆盖高轮结论。
        from src.domains.runtime import event_store
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard

        latest = self._latest()
        latest["payload"] = {"_review_head_sha": HEAD, "idempotency_key": KEY_R5}
        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (HEAD, ""))
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: {})
        monkeypatch.setattr(
            event_store, "find_latest_qa_event_by_pr",
            lambda *a, **k: {} if k.get("round_number") else latest)
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False,
            idempotency_key="coding-pr564-fix-qa-r4",
            dispatch_payload={"pr_number": PR,
                              "context": "仅评论整改，未改代码，请复审",
                              "idempotency_key": "coding-pr564-fix-qa-r4"})
        assert gate["action"] == "dedupe", gate
        assert gate["round"] == 4 and gate["last_qa_round"] == 5, gate


class TestQACommentOnlyRectificationEndpoint(A2AGuardTestBase):

    def _body(self, context, key="", force=False):
        body = {
            "agent": "qa",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": PR,
                "context": context,
            },
        }
        if key:
            body["idempotency_key"] = key
        if force:
            body["force"] = True
        return body

    def _patch_live_head(self, monkeypatch):
        from src.domains.runtime.engine import repogit

        monkeypatch.setattr(
            repogit, "resolve_pr_head_from_api",
            lambda repo_key, pr_number, attempts=1: {
                "sha": HEAD, "ref": "feat/practice-tag", "reason": ""})

    def _patch_window_off(self, monkeypatch):
        # 时间窗去重（#1770）是独立门禁；本用例只验证同 head 判重豁免，关闭窗口
        # 以免 120s 内 completed 事件抢先拦成 duplicate_key。
        from src.api import a2a_dispatch_guard
        monkeypatch.setattr(a2a_dispatch_guard,
                            "A2A_IDEMPOTENCY_WINDOW_SECONDS", 0)

    def _latest_qa_payload(self):
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT payload FROM events WHERE repo_key=? AND agent_type='qa' "
                "ORDER BY seq DESC LIMIT 1", (REPO_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def test_comment_only_dispatch_is_allowed_and_traced(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._patch_window_off(monkeypatch)
        _append_qa_event("PR 复审通过", key=KEY_R5)

        resp = client.post("/api/a2a", json=self._body(
            context="后续复审：仅评论整改，未引入任何代码改动",
            key="issue-6540-qa-rectification"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_same_head_duplicate", data
        assert data["seq"] > 0, data
        payload = self._latest_qa_payload()
        assert payload["_qa_review_gate_action"] == "allow", payload
        assert payload["_qa_review_gate_reason"] == (
            "qa_review_comment_only_rectification"), payload
        assert payload["_qa_review_rectification_source"], payload

    def test_plain_duplicate_still_blocked_with_force_guidance(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._patch_window_off(monkeypatch)
        seq = _append_qa_event("PR 复审通过", key=KEY_R5)

        resp = client.post("/api/a2a", json=self._body(
            context="再触发一次相同的 QA 复审",
            key="issue-6540-qa-duplicate"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_same_head_duplicate", data
        assert data["reason"] == f"qa_review_same_head_duplicate:{seq}", data
        force = data.get("force")
        assert isinstance(force, dict), data
        assert force["field"] == "force", force
        assert force["switch"] == "force=true", force
        assert force["reason"] == f"qa_review_same_head_duplicate:{seq}", force
        assert force["criterion"], force
        assert force["command"].startswith("grape a2a handoff"), force
        example = force["example"]
        assert example["force"] is True, example
        assert example["agent"] == "qa", example
        assert example["payload"]["pr_number"] == PR, example
        assert "force" in data.get("hint", "").lower(), data
        qa_seqs = [r[0] for r in self._events_for("qa")]
        assert qa_seqs == [seq], qa_seqs