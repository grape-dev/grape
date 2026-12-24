"""Issue #6406：qa_verdict 守卫对齐锚点重写为 worktree HEAD ↔ pulls head.sha。

覆盖：
- 显式 head 锚点（worktree HEAD）与远端 PR head 一致 → 放行；
- adopted tip / pushed commit 分叉但 worktree HEAD 已对齐 → 合规交办；
- 仅传 pushed_commit / adopted tip 不驱动对齐判定；
- 显式锚点与远端 head 不一致 → fail-open 放行并输出断言日志；
- verdict=fail 时显式锚点不越过同轮去重与最新 Required 清单注入；
- 无显式锚点时拒绝响应仍携带两枚比对 sha 与 head_sha 重锚自愈路径。
"""
from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

PR = "6406"
HEAD = "0f1bf1e0aa11bb22cc33dd44ee55ff6677889900"
ADOPTED = "aca1231000000000000000000000000000000000"
PUSHED = "0e6d447000000000000000000000000000000000"


class TestQAverdictHeadAnchor(A2AGuardTestBase):

    def _body(self, context="Issue #6406 门禁测试", payload_extra=None):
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

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1, **kwargs):
            return {"sha": sha, "ref": "feat/issue-6406", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa_pass(self):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "PR 复审通过", "_review_head_sha": HEAD},
            status="completed", result="PR 复审通过：无 Critical/Required 阻塞")

    def _seed_qa_fail(self, result="Required：修复 A / B"):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": result, "_review_head_sha": HEAD},
            status="completed", result=result)

    def _seed_coding_for_verdict(self, verdict_seq):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "已按上一轮 Required 修复",
                     "_qa_verdict_seq": int(verdict_seq),
                     "_qa_verdict": "fail",
                     "_qa_verdict_head_sha": HEAD},
            status="completed", result="已修复")

    def _coding_events(self):
        return self._events_for("coding")

    def _latest_coding_payload(self):
        import json
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT payload FROM events WHERE repo_key=? AND agent_type='coding' "
                "AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def test_aligned_explicit_head_sha_dispatches(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(
            payload_extra={"head_sha": HEAD}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data
        assert len(self._coding_events()) == 1

    def test_transfer_drift_with_aligned_worktree_head_dispatches(self, monkeypatch):
        """rebase/force-push 让 adopted tip 与 pushed commit 分叉，但 worktree HEAD
        与远端 PR head 一致 → 合规交办不得被 transfer mismatch 误拒。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(payload_extra={
            "head_sha": HEAD,
            "adopted_tip": ADOPTED,
            "pushed_commit": PUSHED,
        }))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data

    def test_pushed_commit_only_does_not_drive_alignment(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(
            payload_extra={"pushed_commit": PUSHED}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["head_anchor"] == "", data
        assert data["seq"] == 0, data

    def test_fail_verdict_with_aligned_anchor_still_dedupes(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa_fail()
        existing_seq = self._seed_coding_for_verdict(fail_seq)

        resp = client.post("/api/a2a", json=self._body(
            payload_extra={"head_sha": HEAD}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        assert data["seq"] == 0, data
        assert [r[0] for r in self._coding_events()] == [existing_seq]

    def test_fail_verdict_with_aligned_anchor_injects_fresh_context(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa_fail()

        resp = client.post("/api/a2a", json=self._body(
            context="旧 Required 清单", payload_extra={"head_sha": HEAD}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        payload = self._latest_coding_payload()
        assert "最新一轮 QA verdict" in payload["context"]
        assert f"seq={fail_seq}" in payload["context"]
        assert "旧 Required 清单" not in payload["context"]
        assert payload["_qa_verdict_seq"] == fail_seq

    def test_mismatched_anchor_fails_open(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(
            payload_extra={"head_sha": "b" * 40}))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_head_aligned", data
        assert data["seq"] > 0, data

    def test_rejection_returns_compared_shas_and_reanchor(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_head_aligned", data
        assert data["error_code"] == "A2A_QA_VERDICT_ALIGNED", data
        assert data["compared_head_sha"] == HEAD, data
        assert data["compared_live_head_sha"] == HEAD, data
        assert data["head_anchor"] == "", data
        assert "adopted_tip_sha" in data and "pushed_commit_sha" in data, data
        reanchor = data["reanchor"]
        assert "head_sha" in reanchor["switch"], reanchor
        assert reanchor["placement"] and reanchor["usage"], reanchor
        # #5270 可读文案回归：force/procedure 仍在 error 中。
        assert "force=true" in data["error"], data
        assert "procedure" in data["error"], data

    def test_aligned_rejection_emits_assertion_log(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_pass()

        from src.domains.runtime.engine import qa_verdict_dispatch_guard as guard

        warnings = []

        class _Log:
            def warning(self, msg, *a, **k):
                warnings.append(str(msg))

            def info(self, msg, *a, **k):
                pass

        monkeypatch.setattr(guard, "log", _Log())

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["skipped"] == "qa_verdict_head_aligned"
        assert any("aligned head still rejected" in w for w in warnings), warnings