"""Issue #7686：qa_verdict 去重门禁纳入基线侧证据（base sha / mergeable / conflict）。

覆盖：
- head 未变、基线 base sha 前进 → 放行一次冲突同步派发并落证据审计；
- head 未变、mergeable 变为 false → 同样放行；
- head 与基线证据均未变 → 仍按 qa_verdict_head_aligned 拦截；
- 同一基线证据二次派发 → qa_verdict_baseline_evidence_duplicate 幂等去重；
- 显式 task_kind=procedure 放行不回归；
- 基线证据不可得 → 保持原保守拦截，不 fail-open。
"""
import json

from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "7686"
HEAD = "a1b2c3d4e5f60011223344556677889900aabbcc"
OLD_BASE = "1111111" + "b" * 33
NEW_BASE = "2222222" + "c" * 33
PASS_TEXT = "PR 复审通过：无 Critical/Required 阻塞，可合入。"


class TestQAVerdictBaselineEvidence(A2AGuardTestBase):

    def _body(self, context="Issue #7686 门禁测试", payload_extra=None):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": "5",
            "pr_number": PR,
            "context": context,
        }
        if payload_extra:
            payload.update(payload_extra)
        return {"agent": "coding", "payload": payload}

    def _patch_pr(self, monkeypatch, *, head=HEAD, base=OLD_BASE,
                  mergeable=True, conflict_passed=None):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1, with_base=False, **kwargs):
            out = {"sha": head, "ref": "feat/issue-7686", "reason": ""}
            if with_base:
                out.update(base_sha=base, base_ref="weekly-mys",
                           mergeable=mergeable, conflict_passed=conflict_passed)
            return out

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa_pass(self, base=OLD_BASE, head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": PASS_TEXT, "_review_head_sha": head,
                     "target_base_sha": base},
            status="completed", result=PASS_TEXT)

    def _latest_coding_payload(self):
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT payload FROM events WHERE repo_key=? AND agent_type='coding' "
                "AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def test_base_sha_advanced_allows_conflict_sync(self, monkeypatch):
        client = self._setup()
        self._patch_pr(monkeypatch, base=NEW_BASE, mergeable=True)
        self._seed_qa_pass(base=OLD_BASE)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        assert data["conflict_reason"] == "qa_verdict_baseline_changed_dispatch", data
        assert data["verdict_base_sha"] == OLD_BASE, data
        assert data["live_base_sha"] == NEW_BASE, data

        payload = self._latest_coding_payload()
        assert payload["_qa_dispatch_baseline_evidence"] == "base_sha_advanced"
        assert payload["_qa_dispatch_baseline_base_sha"] == NEW_BASE
        assert payload["_qa_dispatch_baseline_mergeable"] is True
        assert payload["_qa_dispatch_baseline_conflict_passed"] is None
        assert NEW_BASE in payload["context"]
        assert "conflict_passed=-" in payload["context"]

    def test_mergeable_false_allows_conflict_sync(self, monkeypatch):
        client = self._setup()
        self._patch_pr(monkeypatch, base=OLD_BASE, mergeable=False,
                       conflict_passed=False)
        self._seed_qa_pass(base=OLD_BASE)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        assert data["conflict_reason"] == "qa_verdict_baseline_changed_dispatch", data
        payload = self._latest_coding_payload()
        assert "mergeable_false" in payload["_qa_dispatch_baseline_evidence"]
        assert "conflict_passed_false" in payload["_qa_dispatch_baseline_evidence"]

    def test_head_and_baseline_unchanged_still_dedupes(self, monkeypatch):
        client = self._setup()
        self._patch_pr(monkeypatch, base=OLD_BASE, mergeable=True)
        self._seed_qa_pass(base=OLD_BASE)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["seq"] == 0, data

    def test_same_baseline_evidence_is_deduped(self, monkeypatch):
        client = self._setup()
        self._patch_pr(monkeypatch, base=NEW_BASE, mergeable=True)
        self._seed_qa_pass(base=OLD_BASE)
        existing_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "已按新基线完成冲突同步",
                     "_qa_dispatch_baseline_evidence": "base_sha_advanced",
                     "_qa_dispatch_baseline_head_sha": HEAD,
                     "_qa_dispatch_baseline_base_sha": NEW_BASE,
                     "_qa_dispatch_baseline_mergeable": True,
                     "_qa_dispatch_baseline_conflict_passed": None},
            status="completed", result="已按新基线完成冲突同步")

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_baseline_evidence_duplicate", data
        assert data["conflict_reason"] == "qa_verdict_baseline_evidence_duplicate", data
        assert data["seq"] == 0, data
        with db_lock:
            c = db.cursor()
            seqs = [r[0] for r in c.execute(
                "SELECT seq FROM events WHERE repo_key=? AND agent_type='coding' "
                "AND event_type='a2a_event' ORDER BY seq", (REPO_KEY,)).fetchall()]
        assert seqs == [existing_seq], seqs

    def test_procedure_dispatch_still_allowed(self, monkeypatch):
        client = self._setup()
        self._patch_pr(monkeypatch, base=OLD_BASE, mergeable=True)
        self._seed_qa_pass(base=OLD_BASE)

        resp = client.post("/api/a2a", json=self._body(
            context="按工序交办", payload_extra={"task_kind": "procedure"}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        payload = self._latest_coding_payload()
        assert "_qa_dispatch_baseline_evidence" not in payload, payload

    def test_baseline_unavailable_keeps_conservative_block(self, monkeypatch):
        client = self._setup()
        self._patch_pr(monkeypatch, base="", mergeable=None, conflict_passed=None)
        self._seed_qa_pass(base=OLD_BASE)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["seq"] == 0, data
        assert self._events_for("coding") == []