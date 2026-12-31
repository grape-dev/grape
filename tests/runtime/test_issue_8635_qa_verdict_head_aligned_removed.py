import json

from src.domains.runtime.event_store import append_event
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "8635"
HEAD = "8635a0b0aa11bb22cc33dd44ee55ff6677889900"


class TestQaVerdictHeadAlignedRemoved(A2AGuardTestBase):

    def _body(self, context="Issue #8635 门禁回归", force=False):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": PR,
                "context": context,
            },
            "force": force,
        }

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1, **kwargs):
            return {"sha": sha, "ref": "feat/issue-8635", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD, issue="5"):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id=f"#{issue}", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload={"issue_number": issue, "pr_number": PR,
                     "context": result, "_review_head_sha": head},
            status="completed", result=result)

    def _seed_coding(self, verdict_seq, head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "已按上一轮 QA 结论修复",
                     "_qa_verdict_seq": int(verdict_seq),
                     "_qa_verdict": "fail",
                     "_qa_verdict_head_sha": head},
            status="completed", result="已修复")

    def _latest_coding_payload(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT payload FROM events WHERE repo_key=? AND agent_type='coding' "
                "AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def test_clean_pass_same_head_dispatches_coding(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("PR 复审通过：无 Critical/Required 阻塞，可合入。")

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data
        assert len(self._events_for("coding")) == 1

    def test_dual_track_failure_with_latest_pass_dispatches_coding(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("合规审查不通过：2 项 Required 待整改。")
        self._seed_qa("架构审查通过：可合并。")

        resp = client.post("/api/a2a", json=self._body(
            context="按双轨审查 Required 整改"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data
        payload = self._latest_coding_payload()
        assert payload["context"] == "按双轨审查 Required 整改"
        assert len(self._events_for("coding")) == 1

    def test_fail_verdict_same_head_dispatches_remediation(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        qa_seq = self._seed_qa("Required：修复 A / B")

        resp = client.post("/api/a2a", json=self._body(context="旧摘要"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data
        payload = self._latest_coding_payload()
        assert "最新一轮 QA verdict" in payload["context"]
        assert f"seq={qa_seq}" in payload["context"]
        assert payload["_qa_verdict_seq"] == qa_seq

    def test_fail_verdict_duplicate_still_dedupes(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        qa_seq = self._seed_qa("Required：修复 A / B")
        existing = self._seed_coding(qa_seq)

        resp = client.post("/api/a2a", json=self._body(context="重复交办"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        assert data["seq"] == 0, data
        assert data["existing_seq"] == existing, data
        assert [r[0] for r in self._events_for("coding")] == [existing]

    def test_head_aligned_skip_code_deprecated_legacy_in_contract(self):
        from src.kernel.a2a_skip_contract import A2A_SKIP_REASONS
        schema = json.load(open(
            "contracts/a2a_handoff_response.schema.json", encoding="utf-8"))
        schema_enum = set(schema["properties"]["skipped"]["enum"])
        assert "qa_verdict_head_aligned" in A2A_SKIP_REASONS
        assert "qa_verdict_head_aligned" in schema_enum
        assert "qa_verdict_baseline_evidence_duplicate" in A2A_SKIP_REASONS
        assert "qa_verdict_baseline_evidence_duplicate" in schema_enum

    def test_legacy_response_fields_in_schema(self):
        schema = json.load(open(
            "contracts/a2a_handoff_response.schema.json", encoding="utf-8"))
        props = schema["properties"]
        for field in ("head_anchor", "head_anchor_source",
                       "adopted_tip_sha", "pushed_commit_sha", "reanchor"):
            assert field in props, field
        assert "head_anchor" not in schema.get("required", [])
        assert "reanchor" not in schema.get("required", [])

    def test_suggestion_action_has_legacy_values(self):
        schema = json.load(open(
            "contracts/a2a_handoff_response.schema.json", encoding="utf-8"))
        action_desc = schema["properties"]["suggestion"]["items"][
            "properties"]["action"]["description"]
        assert "reanchor_head" in action_desc
        assert "procedure_dispatch" in action_desc