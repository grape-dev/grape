"""Issue #5034：A2A 派发 coding 前「最新 QA verdict 与 PR head 对齐」去重门禁。

覆盖验收场景（PR #564 证据链）：
- 首轮 Required（评论 205077434）→ coding 修复说明（205079599，head 708c176）
  → QA 复审通过且 head 不变（205079790 / pipeline seq 138566）
  → 再次派发 coding 被阻断并留痕；
- payload.context 固定取最新一轮 verdict 结论并显式携带对应 head sha；
- 幂等键 (repo, pr, head_sha, verdict) 命中仅留痕，不重复派发；
- verdict 解析失败 → fail-open（保持原派发 + 告警）。
"""
import json

from src.api.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
HEAD_SHORT = HEAD[:7]


class TestQAverdictDispatchGate(A2AGuardTestBase):

    def _body(self, agent="coding", context="Issue #5034 门禁测试", force=False,
              pr=PR):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": pr,
                "context": context,
            },
            "force": force,
        }

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/practice-tag", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD, context="", status="completed",
                 persist_head=True):
        payload = {"issue_number": "5", "pr_number": PR,
                   "context": context or result}
        if persist_head:
            payload["_review_head_sha"] = head
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload=payload, status=status, result=result)

    def _seed_coding(self, context, head=HEAD, status="completed",
                     qa_verdict_seq=0, qa_verdict=""):
        payload = {"issue_number": "5", "pr_number": PR, "context": context,
                   "_review_head_sha": head}
        if qa_verdict_seq:
            payload.update({"_qa_verdict_seq": int(qa_verdict_seq),
                            "_qa_verdict": qa_verdict or "fail",
                            "_qa_verdict_head_sha": head})
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding", payload=payload,
            status=status, result=context)

    def _latest_event(self, agent):
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload, result FROM events WHERE repo_key=? "
                "AND agent_type=? ORDER BY seq DESC LIMIT 1", (REPO_KEY, agent))
            return c.fetchone()

    def test_pass_on_same_head_blocks_coding_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("上轮 2 条 Required 未修复", context="首轮 Required-1/2 清单")
        self._seed_coding(f"已按审查意见完成修改（commit {HEAD_SHORT}，PR head 已更新）")
        pass_seq = self._seed_qa(
            "PR #564 复审通过：上一轮 Required-1/2 与 Optional-1/2 已全部修复，"
            "无新增阻塞；Nit-1 保留另起 Issue；等待用户确认合入",
            context=f"PR #{PR} 已验证，commit {HEAD_SHORT}", persist_head=False)

        resp = client.post("/api/a2a", json=self._body(
            context="首轮 Required-1/2 清单（旧摘要）"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["reason"] == f"qa_verdict_head_aligned:{pass_seq}", data
        assert data["seq"] == 0
        coding_seqs = [r[0] for r in self._events_for("coding")]
        assert len(coding_seqs) == 1, coding_seqs
        skips = self._skips_for()
        assert any(r[0] == f"qa_verdict_head_aligned:{pass_seq}" for r in skips), skips

    def test_fresh_context_carries_latest_verdict_and_head(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("有 1 条 Critical 未处理", context="首轮 Required-1/2 清单")

        old = "首轮 Required-1/2 清单（不得沿用）"
        resp = client.post("/api/a2a", json=self._body(context=old))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data

        row = self._latest_event("coding")
        assert row is not None
        payload = json.loads(row[1])
        ctx = payload["context"]
        assert "最新一轮 QA verdict" in ctx
        assert f"seq={fail_seq}" in ctx
        assert f"head_sha={HEAD}" in ctx
        assert old not in ctx
        assert payload["_qa_verdict_seq"] == fail_seq
        assert payload["_qa_verdict"] == "fail"

    def test_same_verdict_dispatches_coding_once(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("上轮 2 条 Required 未修复")
        existing_seq = self._seed_coding(
            "同一轮 verdict 已派发的修复说明", qa_verdict_seq=fail_seq,
            qa_verdict="fail")

        resp = client.post("/api/a2a", json=self._body(context="重复触发的旧摘要"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_duplicate", data
        assert data["reason"] == f"qa_verdict_duplicate:{fail_seq}", data
        assert data["seq"] == 0
        coding_seqs = [r[0] for r in self._events_for("coding")]
        assert coding_seqs == [existing_seq], coding_seqs

    def test_unparseable_verdict_fail_open_dispatches(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("???", context="无法解析的审查产出")

        resp = client.post("/api/a2a", json=self._body(context="按原逻辑派发"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") not in (
            "qa_verdict_head_aligned", "qa_verdict_duplicate"), data
        assert data["seq"] > 0
        assert len(self._events_for("coding")) == 1

    def test_head_mismatch_keeps_original_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch, sha="a" * 40)
        self._seed_qa("PR #564 复审通过，无 Critical/Required")

        resp = client.post("/api/a2a", json=self._body(context="head 已变化后重派"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") not in (
            "qa_verdict_head_aligned", "qa_verdict_duplicate"), data
        assert data["seq"] > 0
    def test_qa_dispatch_persists_reviewed_head_sha(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)

        resp = client.post("/api/a2a", json=self._body(
            agent="qa", context=f"请复核 PR #{PR}（head {HEAD_SHORT}）"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["seq"] > 0
        row = self._latest_event("qa")
        assert row is not None
        payload = json.loads(row[1])
        assert payload["_review_head_sha"] == HEAD
