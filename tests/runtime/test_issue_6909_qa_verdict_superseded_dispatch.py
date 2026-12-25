"""Issue #6909：QA pass→需修改 的覆盖放行与 409 可判读字段。

覆盖：
- 同 head 前次 pass、其后新结论含未解决 Required → 放行 coding 整改派发，
  coding context 携带新结论与 Required 清单；
- 无新结论（仅旧 pass）→ 行为不变，仍以 qa_verdict_head_aligned 拒绝；
- 同 head 的新一轮 pass 复述不覆盖旧 pass（不能只看时间判新）；
- 新结论 head 与 live head 不一致 → 不据此放行（不允许过期结论派发）；
- 同轮重新结论重试仍命中 qa_verdict_duplicate，不重复派发；
- 拒绝响应统一携带 conflict_reason + suggestion（action/params/description/
  expected_result）。
"""
import json

from src.domains.runtime.event_store import append_event
from src.domains.runtime import event_store
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "6909"
HEAD = "6909a0b0aa11bb22cc33dd44ee55ff6677889900"
OTHER_HEAD = "beef0000000000000000000000000000000000aa"


class TestQAverdictSupersededDispatch(A2AGuardTestBase):

    def _body(self, context="Issue #6909 门禁测试", issue="5"):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": issue,
                "pr_number": PR,
                "context": context,
            },
        }

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1, **kwargs):
            return {"sha": sha, "ref": "feat/issue-6909", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD, issue="5", status="completed"):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id=f"#{issue}", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload={"issue_number": issue, "pr_number": PR,
                     "context": result, "_review_head_sha": head},
            status=status, result=result)

    def _seed_qa_pass(self, issue="5"):
        return self._seed_qa(
            "PR 复审通过：上一轮 Required-1/2 已全部修复，无新增阻塞",
            issue=issue)

    def _seed_coding_for_verdict(self, verdict_seq, head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "已按上一轮 Required 修复",
                     "_qa_verdict_seq": int(verdict_seq),
                     "_qa_verdict": "fail",
                     "_qa_verdict_head_sha": head},
            status="completed", result="已修复")

    def _latest_coding_payload(self):
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT payload FROM events WHERE repo_key=? AND agent_type='coding' "
                "AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def test_new_conclusion_overrides_pass_and_dispatches(self, monkeypatch):
        """复现：同 head 前次 pass，本轮新结论含 Required → 放行并携带新 Required。

        新轮次结论挂在其它 issue 维度（PR webhook 订阅常见），最新事件读路径会按
        issue 过滤而只看到旧 pass，本用例保证覆盖判定按 PR 维度取增量。
        """
        client = self._setup()
        self._patch_live_head(monkeypatch)
        old_pass = self._seed_qa_pass()
        new_fail = self._seed_qa(
            "同 head 复审取证发现 Required 1 项未修复：修复 A",
            issue="6")

        resp = client.post("/api/a2a", json=self._body(
            context="按新一轮 Required 整改"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") not in (
            "qa_verdict_head_aligned", "qa_verdict_duplicate"), data
        assert data["seq"] > 0, data

        payload = self._latest_coding_payload()
        assert "覆盖前次 pass" in payload["context"], payload
        assert f"旧 pass seq={old_pass}" in payload["context"], payload
        assert "Required 1 项未修复" in payload["context"], payload
        assert payload["_qa_verdict_seq"] == new_fail, payload
        assert payload["_qa_verdict"] == "fail", payload
        assert payload["_qa_verdict_head_sha"] == HEAD, payload

    def test_new_pass_with_mustfix_overrides_old_pass(self, monkeypatch):
        """新结论为 pass + 未闭环必修（pass_with_mustfix）同样覆盖旧 pass（#6939）。

        覆盖判定原先只接受 pass/fail；#6939 把「pass + 未闭环 Required」归一为
        pass_with_mustfix，若不放行，旧 pass 仍按 head 对齐阻断整改派发。
        """
        client = self._setup()
        self._patch_live_head(monkeypatch)
        old_pass = self._seed_qa_pass()
        new_mustfix = self._seed_qa(
            "QA verdict=pass。仍 2 项 Required 未修复：A 模块断言、B 模块边界。",
            issue="6")

        resp = client.post("/api/a2a", json=self._body(
            context="按新一轮必修整改"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") not in (
            "qa_verdict_head_aligned", "qa_verdict_duplicate"), data
        assert data["seq"] > 0, data

        payload = self._latest_coding_payload()
        assert "覆盖前次 pass" in payload["context"], payload
        assert f"旧 pass seq={old_pass}" in payload["context"], payload
        assert "Required 2 项" in payload["context"], payload
        assert payload["_qa_verdict_seq"] == new_mustfix, payload
        assert payload["_qa_verdict"] == "pass_with_mustfix", payload
        assert payload["_qa_verdict_head_sha"] == HEAD, payload

    def test_without_new_conclusion_still_blocks(self, monkeypatch):
        """无新结论时行为不变：仍以 qa_verdict_head_aligned 拒绝。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        pass_seq = self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["reason"] == f"qa_verdict_head_aligned:{pass_seq}", data
        assert data["seq"] == 0, data

    def test_newer_pass_restatement_does_not_supersede(self, monkeypatch):
        """同 head 的新一轮 pass 复述不覆盖旧 pass（不能只看时间判新）。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        pass_seq = self._seed_qa_pass()
        self._seed_qa("复审通过：无 Critical/Required 阻塞", issue="6")

        resp = client.post("/api/a2a", json=self._body(context="再次交办"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["reason"] == f"qa_verdict_head_aligned:{pass_seq}", data

    def test_new_conclusion_on_other_head_not_used(self, monkeypatch):
        """新结论 head 与 live head 不一致时不得据此放行（过期结论不派发）。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        pass_seq = self._seed_qa_pass()
        self._seed_qa(
            "同 head 复审取证发现 Required 1 项未修复：修复 A",
            head=OTHER_HEAD, issue="6")

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["reason"] == f"qa_verdict_head_aligned:{pass_seq}", data

    def test_superseded_retry_hits_duplicate(self, monkeypatch):
        """同一新结论已派发过 → 重试仍命中 qa_verdict_duplicate。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()
        new_fail = self._seed_qa(
            "同 head 复审取证发现 Required 1 项未修复：修复 A",
            issue="6")
        existing = self._seed_coding_for_verdict(new_fail)

        resp = client.post("/api/a2a", json=self._body(context="重复交办"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        assert data["reason"] == f"qa_verdict_duplicate:{new_fail}", data
        assert data["existing_seq"] == existing, data
        coding = [r[0] for r in self._events_for("coding")]
        assert coding == [existing], coding

    def test_rejection_response_carries_conflict_reason_and_suggestion(self, monkeypatch):
        """拒绝响应含 conflict_reason + ≥1 条可照做的 suggestion。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["conflict_reason"] == "qa_verdict_head_aligned", data
        suggestions = data["suggestion"]
        assert isinstance(suggestions, list) and suggestions, data
        for item in suggestions:
            assert item["action"], item
            assert isinstance(item["params"], dict), item
            assert item["description"], item
            assert item["expected_result"], item
        assert data["details"]["conflict_reason"] == "qa_verdict_head_aligned", data
        assert data["details"]["suggestion"], data

    def test_scan_window_narrows_by_pr_before_limit(self):
        """其它 PR 的 QA 事件不得挤占目标 PR 的扫描窗口。

        SQL 必须先按 payload LIKE 收窄再 LIMIT；否则高活跃仓库里旧 pass 之后
        堆积的其它 PR 事件会把目标 PR 的新结论挤出窗口，覆盖判定静默落空并
        退回 qa_verdict_head_aligned 阻断。
        """
        self._clean()
        old_pass = self._seed_qa_pass()
        new_fail = self._seed_qa(
            "同 head 复审取证发现 Required 1 项未修复：修复 A", issue="6")
        for _ in range(3):
            append_event(
                repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
                issue_id="#5", source="a2a", agent_type="qa",
                summary="A2A: → qa",
                payload={"issue_number": "5", "pr_number": "8888",
                         "_review_head_sha": OTHER_HEAD},
                status="completed", result="PR 复审完成")

        events = event_store.find_qa_events_after_seq_by_pr(
            REPO_KEY, PR, old_pass, limit=1)
        assert [e["seq"] for e in events] == [new_fail]

    def test_duplicate_response_carries_structured_suggestion(self, monkeypatch):
        """同类结构化字段在 duplicate 分支同样成立。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("同 head 复审取证发现 Required 1 项未修复：修复 A")
        existing = self._seed_coding_for_verdict(fail_seq)

        resp = client.post("/api/a2a", json=self._body(context="重复交办"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        assert data["conflict_reason"] == "qa_verdict_duplicate", data
        assert data["suggestion"], data
        assert any(
            item["action"] == "wait_existing"
            and item["params"].get("existing_seq") == existing
            for item in data["suggestion"]), data["suggestion"]