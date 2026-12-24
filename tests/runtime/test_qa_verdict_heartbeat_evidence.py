"""QA 派发门禁的证据口径：只认终态事件 + 结构化 verdict。

devbox 全链实测（R8 轮）重复派发 coding：最新 QA 事件是被静默超时回收的 failed
事件，它的 result 是 worker 进度快照/心跳文本，门禁按 status→fail 把它当成审查
结论，于是同一个 PR 又派发一次 coding 整改。这里覆盖三条证据边界：

- failed（心跳文本）盖住了历史 succeeded 结论 → 不得重复派发；
- 运行中事件（进度文本）同样不能当结论；
- completed + 结构化 verdict=fail 仍按真实审查失败派发（正常路径零回归）。
"""
from src.domains.runtime.event_store import append_event, update_event_complete
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"

HEARTBEAT_TEXT = (
    "## 进度快照\n"
    "- 已完成工具调用 12 次，最后一步: grep verdict\n"
    "- heartbeat=30s, silent_window=1800s, elapsed=1750s\n"
    "- 任务仍在运行\n")


class TestQAverdictEvidenceGate(A2AGuardTestBase):

    def _body(self, context="Issue #6939 门禁测试", agent="coding"):
        return {
            "agent": agent,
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

        monkeypatch.setattr(
            repogit, "resolve_pr_head_from_api",
            lambda repo_key, pr_number, attempts=1: {
                "sha": sha, "ref": "feat/evidence", "reason": ""})

    def _qa_payload(self, context=""):
        return {"issue_number": "5", "pr_number": PR,
                "context": context or "qa", "_review_head_sha": HEAD}

    def _seed_completed_qa(self, verdict, head=HEAD, result="QA 结论"):
        seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa", payload=self._qa_payload(result),
            status="running")
        update_event_complete(
            seq, "completed", exit_code=0, result=result,
            structured_output={"verdict": verdict, "conclusion": result})
        return seq

    def _seed_failed_heartbeat(self, head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa", payload=self._qa_payload(HEARTBEAT_TEXT),
            status="failed", result=HEARTBEAT_TEXT)

    def test_failed_heartbeat_after_succeeded_conclusion_does_not_redispatch(
            self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_completed_qa(
            "pass", result="PR 复审通过：Required 已全部修复，等待合入")
        self._seed_failed_heartbeat()

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_inconclusive", data
        assert data["seq"] == 0, data
        assert self._events_for("coding") == []
        assert data.get("retryable") is True, data
        assert data.get("next_step") == "retry_qa", data
        detail = data.get("detail") or {}
        assert detail.get("evidence_status") == "failed", data
        assert "no structured verdict" in (detail.get("evidence_basis") or ""), data
        assert "heartbeat" in (data.get("message") or ""), data
        skips = self._skips_for()
        assert any(str(r[0]).startswith("qa_verdict_inconclusive:") for r in skips), skips

    def test_running_qa_event_progress_text_is_not_a_conclusion(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa", payload=self._qa_payload(HEARTBEAT_TEXT),
            status="running", result=HEARTBEAT_TEXT)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_inconclusive", data
        assert data["seq"] == 0, data
        assert (data.get("detail") or {}).get("evidence_status") == "running", data
        assert self._events_for("coding") == []

    def test_completed_structured_fail_still_dispatches_coding(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_completed_qa(
            "fail", result="PR 复审未通过：2 条 Required 未修复")

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        assert len(self._events_for("coding")) == 1