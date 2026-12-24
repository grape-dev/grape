"""Issue #6939：a2a 去重门禁纳入 QA 报告未闭环 Critical/must-fix。

覆盖：
- 放行：verdict=pass_with_mustfix（pass + 未闭环必修>0）同 head 派发 coding 不再被拒；
- 拦截：干净 pass 同 head 仍按 qa_verdict_head_aligned 去重；
- 幂等：同一轮（verdict_seq+head）必修修复已派发过 → qa_verdict_mustfix_duplicate；
- 兼容：pass_with_mustfix 在统计/展示侧按 pass 计，干净 pass 仍为 pass；
- 计数：commit 交接闭环不计未闭环，部分闭环计差额，同句未修复信号不被闭环吞掉；
- 读取：按 PR + head 取最新 QA 事件及其未闭环必修摘要。
"""
import json

from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

PR = "6939"
HEAD = "a1b2c3d4e5f60011223344556677889900aabbcc"
OTHER_HEAD = "ffeeddccbbaa99887766554433221100ffeeddcc"

MUSTFIX_TEXT = "QA verdict=pass。仍 2 项 Required 未修复：A 模块断言、B 模块边界。"
CLEAN_PASS_TEXT = "PR 复审通过：无 Critical/Required 阻塞，可合入。"


class TestQAVerdictMustfixDispatch(A2AGuardTestBase):

    def _body(self, context="Issue #6939 门禁测试"):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": PR,
                "context": context,
            },
        }

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1, **kwargs):
            return {"sha": sha, "ref": "feat/issue-6939", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR, "context": result,
                     "_review_head_sha": head, "_qa_review_round": 3},
            status="completed", result=result)

    def _seed_coding_for_verdict(self, verdict_seq, verdict="pass_with_mustfix"):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "已按上一轮必修修复",
                     "_qa_verdict_seq": int(verdict_seq),
                     "_qa_verdict": verdict,
                     "_qa_verdict_head_sha": HEAD},
            status="completed", result="已修复")

    def _coding_events(self):
        return self._events_for("coding")

    def _latest_coding_payload(self):
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT payload FROM events WHERE repo_key=? AND agent_type='coding' "
                "AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def test_mustfix_unresolved_allows_dispatch_with_criteria(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        qa_seq = self._seed_qa(MUSTFIX_TEXT)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data
        assert data["conflict_reason"] == "qa_verdict_mustfix_unresolved", data
        assert data["mustfix_unresolved"] == 2, data
        assert data["qa_verdict"] == "pass_with_mustfix", data
        assert data["qa_verdict_seq"] == qa_seq, data
        assert data["qa_round"] == 3, data
        assert data["suggestion"], data

        payload = self._latest_coding_payload()
        assert "未闭环必修 2 项" in payload["context"], payload["context"]
        assert f"head_sha={HEAD}" in payload["context"], payload["context"]
        assert payload["_qa_verdict_seq"] == qa_seq
        assert payload["_qa_verdict"] == "pass_with_mustfix"

    def test_clean_pass_same_head_still_blocks(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        qa_seq = self._seed_qa(CLEAN_PASS_TEXT)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["reason"] == f"qa_verdict_head_aligned:{qa_seq}", data
        assert data["seq"] == 0, data
        assert data["conflict_reason"] == "qa_verdict_head_aligned", data
        assert data["suggestion"], data
        assert self._coding_events() == [], self._coding_events()

    def test_same_round_mustfix_dispatch_is_deduped(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        qa_seq = self._seed_qa(MUSTFIX_TEXT)
        existing_seq = self._seed_coding_for_verdict(qa_seq)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_mustfix_duplicate", data
        assert data["seq"] == 0, data
        assert data["conflict_reason"] == "qa_verdict_mustfix_duplicate", data
        assert [r[0] for r in self._coding_events()] == [existing_seq]

    def test_verdict_split_and_stats_compat(self):
        from src.domains.runtime.qa_gate import _qa_verdict_source, evaluate_qa_conclusion
        from src.domains.runtime.pipeline.verdict_comment import verdict_from_qa

        mustfix = evaluate_qa_conclusion("completed", MUSTFIX_TEXT)
        assert mustfix["verdict"] == "pass_with_mustfix", mustfix
        assert mustfix["mustfix_unresolved"] == 2, mustfix
        assert "Required 未修复" in mustfix["mustfix_summary"], mustfix

        clean = evaluate_qa_conclusion("completed", CLEAN_PASS_TEXT)
        assert clean["verdict"] == "pass", clean
        assert clean["mustfix_unresolved"] == 0, clean

        # 统计/展示侧按 pass 计：底层取值仍为 pass，终裁词为「已通过」。
        assert _qa_verdict_source("completed", MUSTFIX_TEXT)[0] == "pass"
        assert verdict_from_qa("completed", MUSTFIX_TEXT) != "未通过"

        # watchdog 终态判定把 pass_with_mustfix 按 pass 计。
        from src.api.watchdog_redispatch_guard import evaluate_pipeline_terminal
        _row = (1, "qa", "completed", MUSTFIX_TEXT, None, "2026-12-15T00:00:00")
        _term = evaluate_pipeline_terminal(
            status="open", stage="qa", segments=[_row])
        assert _term["qa_passed"] is True, _term

    def test_commit_closed_mustfix_not_counted(self):
        from src.domains.runtime.qa_gate import count_unresolved_required

        # 已由 commit 交接闭环的 Required 不得计为未闭环（干净 pass 误判防护）；
        # 部分闭环的差额仍需计入。
        assert count_unresolved_required(
            "round 12 Required F1（a）已由 commit abc123 闭环；Required 0 项") == 0
        assert count_unresolved_required(
            "Required 2 项已由 commit abc123 修复 1 项") == 1

    def test_commit_closed_with_unresolved_signal_same_sentence(self):
        from src.domains.runtime.qa_gate import count_unresolved_required, evaluate_qa_conclusion

        # 同句既声明 commit 闭环又保留未修复信号时，闭环不得吞掉残留必修项。
        mixed = ("QA verdict=pass。A 模块断言已由 commit abc123 修复，"
                 "但 Required 2 项 B/C 仍未修复。")
        assert count_unresolved_required(mixed) == 2
        assert evaluate_qa_conclusion("completed", mixed)["verdict"] == "pass_with_mustfix"

    def test_commit_closed_with_synonym_failure_signal_same_sentence(self):
        from src.domains.runtime.qa_gate import count_unresolved_required, evaluate_qa_conclusion

        # commit 闭环承接语把 需/待/违/缺/失/不 声明为失败信号停接符，同句出现这
        # 些同义信号时闭环同样不得吞掉残留项（Issue 原症状的同义表述回归）。
        cases = (
            "QA verdict=pass。Required 2 项已由 commit abc123 处理，剩余 1 项待处理。",
            "QA verdict=pass。Required 2 项已由 commit abc123 修复，但 B/C 仍需修改。",
            "QA verdict=pass。Required 2 项已由 commit abc123 修复，但 B/C 待修复。",
            "QA verdict=pass。Required 2 项已由 commit abc123 修复，但仍存在 1 项缺失。",
        )
        for text in cases:
            assert count_unresolved_required(text) == 2, text
            assert evaluate_qa_conclusion(
                "completed", text)["verdict"] == "pass_with_mustfix", text

    def test_commit_closed_with_negated_signal_stays_clean(self):
        from src.domains.runtime.qa_gate import count_unresolved_required

        # 被否定的失败信号（无待处理 / 未发现失败 / 无缺失）不构成残留。
        for text in (
                "Required 2 项已由 commit abc123 修复，无任何待处理项。",
                "Required 2 项已由 commit abc123 修复，未发现失败。",
                "Required 2 项已由 commit abc123 修复，无违规、无缺失。"):
            assert count_unresolved_required(text) == 0, text

    def test_descriptive_failure_word_not_counted(self):
        from src.domains.runtime.qa_gate import count_unresolved_required, evaluate_qa_conclusion

        # 描述性命中的裸失败词（“违规样本”）不是残留必修：同句无残留指示时
        # 不得计未闭环，干净 pass 不能被判 fail（#2429 回归）。
        text = ("复审通过，无 Critical/Required，PR #181 已自动合入 arch-weekly-11"
                "（merge sha 16ca6a73c）；上轮 2 条 Required 均已闭环，"
                "真跑 4 passed / 0 skipped，违规样本 2/2+2/2 会红。")
        assert count_unresolved_required(text) == 0
        assert evaluate_qa_conclusion("completed", text)["verdict"] == "pass"

    def test_event_store_reads_mustfix_by_pr_head(self):
        from src.domains.runtime.event_store import find_latest_qa_event_by_pr
        self._clean()
        self._seed()
        qa_seq = self._seed_qa(MUSTFIX_TEXT)

        evt = find_latest_qa_event_by_pr(REPO_KEY, PR, head_sha=HEAD)
        assert evt.get("seq") == qa_seq, evt
        assert evt.get("mustfix_unresolved") == 2, evt
        assert "Required 未修复" in evt.get("mustfix_summary"), evt

        assert find_latest_qa_event_by_pr(
            REPO_KEY, PR, head_sha=OTHER_HEAD) == {}