"""Issue #5270：qa_verdict 守卫区分纯工序交办 + 结构化拒绝 + force 审计。

覆盖：
- QA pass + head 一致时，纯 rebase/squash（不改代码）交办放行；
- 真实代码修复（仅 rebase / 改了代码）仍按 qa_verdict_head_aligned 拒绝；
- 拒绝响应携带 verdict_head / pr_live_head / aligned / criterion / force 边界；
- force=true 越过本门禁时写 a2a_qa_verdict_force_bypass 审计留痕。
"""
import json

from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "5270"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"


class TestQAverdictProcedureDispatch(A2AGuardTestBase):

    def _body(self, context="Issue #5270 门禁测试", force=False, payload_extra=None):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": "5",
            "pr_number": PR,
            "context": context,
        }
        if payload_extra:
            payload.update(payload_extra)
        return {"agent": "coding", "payload": payload, "force": force}

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/issue-5270", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa_pass(self):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "PR 复审通过", "_review_head_sha": HEAD},
            status="completed", result="PR 复审通过：无 Critical/Required 阻塞")

    def _coding_events(self):
        return self._events_for("coding")

    def test_pure_procedure_context_is_allowed(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(
            context="rebase+squash 完成，未引入任何代码改动，仅同步基线"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data.get("skipped") != "qa_verdict_duplicate", data
        assert data["seq"] > 0, data
        assert len(self._coding_events()) == 1

    def test_explicit_procedure_task_kind_is_allowed(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(
            context="按工序交办", payload_extra={"task_kind": "procedure"}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        assert data.get("skipped") not in (
            "qa_verdict_head_aligned", "qa_verdict_duplicate"), data

    def test_code_fix_context_still_blocked(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(
            context="rebase 后修复冲突，改了 3 个文件，请继续处理"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_head_aligned", data
        assert data["seq"] == 0

    def test_rejection_returns_structured_diagnostics(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["verdict_head"] == HEAD, data
        assert data["pr_live_head"] == HEAD, data
        assert data["aligned"] is True, data
        assert data["criterion"], data
        force = data["force"]
        assert force["switch"] == "force=true", force
        assert force["placement"], force
        assert force["boundary"], force
        assert force["audit"], force
        assert data["procedure_hint"], data

    def test_rejection_message_and_error_are_readable(self, monkeypatch):
        """Issue #5270 复审：message/error 不得退化为裸 reason 码。

        message 属 _A2A_SKIP_RESERVED_KEYS，放 extra 会被过滤；且 CLI 取
        error→skipped→message，skipped 裸码优先，故必须补顶层可读 error。
        """
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        message = str(data.get("message") or "")
        error = str(data.get("error") or "")
        assert message and message != data["reason"], data
        assert error and error != data["skipped"], data
        # force / criterion / 工序正路 均应进可见文案。
        assert "force=true" in error, data
        assert "procedure" in error, data
        assert "criterion" in data, data
        assert data["error_message"] != data["reason"], data

    def test_duplicate_message_and_error_are_readable(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "有 1 条 Critical 未处理",
                     "_review_head_sha": HEAD},
            status="completed", result="有 1 条 Critical 未处理")
        # 已有同轮 verdict（fail）派发过 coding → 幂等键命中 duplicate。
        append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding", summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "同一轮 verdict 已派发的修复说明",
                     "_review_head_sha": HEAD, "_qa_verdict_seq": fail_seq,
                     "_qa_verdict": "fail", "_qa_verdict_head_sha": HEAD},
            status="completed", result="同一轮 verdict 已派发的修复说明")

        resp = client.post("/api/a2a", json=self._body(context="重复触发的旧摘要"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        message = str(data.get("message") or "")
        error = str(data.get("error") or "")
        assert message and message != data["reason"], data
        assert error and error != data["skipped"], data
        assert "force=true" in error, data

    def test_force_true_bypass_writes_gate_audit(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        calls = []
        import src.domains.mgmt.public as mgmt_public

        def _fake_audit(event_type, user_id=0, operator_id=0, ip="", detail=None):
            calls.append((event_type, detail or {}))

        monkeypatch.setattr(mgmt_public, "log_audit", _fake_audit)

        resp = client.post("/api/a2a", json=self._body(
            context="人工确认纯工序，强制放行", force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        assert len(self._coding_events()) == 1

        bypass = [c for c in calls if c[0] == "a2a_qa_verdict_force_bypass"]
        assert len(bypass) == 1, calls
        detail = bypass[0][1]
        assert detail["pr_number"] == PR, detail
        assert detail["verdict_head_sha"] == HEAD, detail
        assert detail["live_head_sha"] == HEAD, detail
        assert detail["action"] == "block", detail

    def test_procedure_intent_detector_requires_both_signals(self):
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            detect_procedure_intent,
        )

        assert detect_procedure_intent(
            {"context": "rebase+squash 完成，未引入任何代码改动"})
        assert detect_procedure_intent({"task_kind": "procedure"})
        assert detect_procedure_intent({"no_code_change": True})
        assert detect_procedure_intent({"code_changes": False})
        assert detect_procedure_intent(
            {"context": "rebase 后修复冲突，改了 3 个文件"}) == ""
        assert detect_procedure_intent(
            {"context": "rebase 完成，但仍需修改代码"}) == ""
        assert detect_procedure_intent({"context": "常规代码修复"}) == ""

    def test_procedure_intent_accepts_verb_object_word_order(self):
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            detect_procedure_intent,
        )

        # Issue #5270 复审：webhook 指引要求写「未改动代码」，动宾语序也必须命中。
        assert detect_procedure_intent(
            {"context": "rebase 完成，未改动代码"})
        assert detect_procedure_intent(
            {"context": "rebase 完成，未修改代码"})
        assert detect_procedure_intent(
            {"context": "squash 完成，未变更代码"})
        assert detect_procedure_intent(
            {"context": "rebase 完成，未改动任何代码"})
        # 仅工序语义、无「无代码改动」语义仍不命中。
        assert detect_procedure_intent(
            {"context": "rebase 完成，随后改动代码修复冲突"}) == ""

    def test_force_bypass_event_type_is_registered(self):
        from src.domains.mgmt.auth.audit import EVENT_TYPES

        assert "a2a_qa_verdict_force_bypass" in EVENT_TYPES