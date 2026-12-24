"""Issue #5132：QA 复审派发前的「同 (PR, head_sha) 去重 / 下游 coding 运行中」门禁。

覆盖验收四类场景：
- 同 PR head 未变更且已完成复审 → 幂等跳过，不重复产出审查报告/不重复 A2A；
- 下游 coding running/queued → 合并/延迟；
- head 变更 → 放行；
- 显式复审（force=true）→ 放行，不被幂等逻辑误拦；
- 状态查询异常 → fail-open 放行并告警。
另验证命中标记在事件 payload / 跳过响应中可查询。
"""
import json

from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
OLD_HEAD = "1111222233334444555566667777888899990000"


class TestQAReviewDispatchGate(A2AGuardTestBase):

    def _body(self, agent="qa", context="Issue #5132 复审门禁测试", force=False,
              pr=PR):
        body = {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": pr,
                "context": context,
            },
        }
        if force:
            body["force"] = True
        return body

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/practice-tag", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD, status="completed"):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR, "context": result,
                     "_review_head_sha": head},
            status=status, result=result)

    def _seed_coding(self, status="running", head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "coding 修复中", "_review_head_sha": head},
            status=status, result="coding 修复中")

    def _latest_event(self, agent):
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload, result FROM events WHERE repo_key=? "
                "AND agent_type=? ORDER BY seq DESC LIMIT 1", (REPO_KEY, agent))
            return c.fetchone()

    # ---- endpoint integration ------------------------------------------------

    def test_same_head_completed_qa_skips_duplicate_review(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        seq = self._seed_qa("PR 复审通过：无 Critical/Required")

        resp = client.post("/api/a2a", json=self._body(context="重复触发的复审"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_same_head_duplicate", data
        assert data["seq"] == 0, data
        assert data["reason"] == f"qa_review_same_head_duplicate:{seq}", data
        assert data["head_sha"] == HEAD, data
        assert data["gate"]["_qa_review_gate_action"] == "dedupe"
        qa_seqs = [r[0] for r in self._events_for("qa")]
        assert qa_seqs == [seq], qa_seqs
        skips = self._skips_for()
        assert any(r[0] == f"qa_review_same_head_duplicate:{seq}" for r in skips), skips

    def test_downstream_coding_running_defers_review(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch, sha=HEAD)
        self._seed_qa("上一轮复审完成", head=OLD_HEAD)
        coding_seq = self._seed_coding(status="running")

        resp = client.post("/api/a2a", json=self._body(context="head 更新触发复审"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_downstream_coding_active", data
        assert data["seq"] == 0, data
        assert data["downstream_seq"] == coding_seq, data
        assert data["downstream_status"] == "running", data
        qa_seqs = [r[0] for r in self._events_for("qa")]
        assert len(qa_seqs) == 1, qa_seqs

    def test_force_review_bypasses_same_head_dedupe(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("PR 复审通过：无 Critical/Required")

        resp = client.post("/api/a2a", json=self._body(
            context="用户显式要求复审", force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_same_head_duplicate", data
        assert data["seq"] > 0, data
        row = self._latest_event("qa")
        payload = json.loads(row[1])
        assert payload["_qa_review_gate_action"] == "allow", payload
        assert payload["_qa_review_gate_reason"] == "force_bypass", payload

    # ---- guard unit scenarios ------------------------------------------------

    def _guard(self, monkeypatch, live=HEAD, latest=None, downstream=None):
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard
        from src.domains.runtime import event_store

        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (live, "" if live else "pr_query_failed"))
        monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                            lambda *a, **k: latest or {})
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: downstream or {})
        return guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False)

    def test_head_changed_allows_review(self, monkeypatch):
        latest = {"seq": 9, "status": "completed", "result": "",
                  "summary": "", "payload": {"_review_head_sha": OLD_HEAD}}
        gate = self._guard(monkeypatch, live=HEAD, latest=latest)
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "qa_review_head_changed", gate
        assert gate["last_qa_seq"] == 9, gate

    def test_no_prior_review_allows(self, monkeypatch):
        gate = self._guard(monkeypatch, live=HEAD, latest={})
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "qa_review_no_prior_review", gate

    def test_timeline_self_event_is_not_deduped(self, monkeypatch):
        latest = {"seq": 42, "status": "completed", "result": "",
                  "summary": "", "payload": {"_review_head_sha": HEAD}}
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard
        from src.domains.runtime import event_store
        monkeypatch.setattr(guard, "resolve_live_pr_head", lambda *a, **k: (HEAD, ""))
        monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                            lambda *a, **k: latest)
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: {})
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=42, force=False)
        assert gate["action"] == "allow", gate

    def test_live_head_unresolved_fail_open(self, monkeypatch):
        gate = self._guard(monkeypatch, live="")
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "live_head_unresolved_fail_open", gate

    def test_markers_are_queryable(self):
        from src.domains.runtime.engine.qa_review_dispatch_guard import (
            qa_review_gate_markers,
        )
        markers = qa_review_gate_markers(
            {"action": "delay", "reason": "qa_review_downstream_coding_active",
             "head_sha": HEAD, "last_qa_seq": 3, "downstream_seq": 7})
        assert markers["_qa_review_gate_action"] == "delay"
        assert markers["_qa_review_downstream_seq"] == 7
        assert qa_review_gate_markers({"action": "bogus"}) == {}