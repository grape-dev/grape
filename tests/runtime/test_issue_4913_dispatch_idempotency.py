"""Issue #4913：A2A 派发幂等 + closed 拒发 + run_id 唯一 + 时间/附件口径测试。"""
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


class TestStableFingerprint4913:
    def test_fingerprint_ignores_non_semantic_fields_and_key_order(self):
        from src.api.a2a_context import a2a_fingerprint
        base = {"repository": "Owner/Repo", "issue_number": 5, "agent": "coding"}
        p1 = {"context": "实现幂等", "pr_number": "9", "timestamp": "2026-01-01T00:00:00Z"}
        p2 = {"pr_number": "9", "context": "实现幂等", "request_id": "req-xyz",
              "event_seq": 123, "run_id": "abc"}
        assert a2a_fingerprint(**base, payload=p1) == a2a_fingerprint(**base, payload=p2)

    def test_fingerprint_changes_with_semantic_payload(self):
        from src.api.a2a_context import a2a_fingerprint
        base = {"repository": "owner/repo", "issue_number": 5, "agent": "coding"}
        assert a2a_fingerprint(**base, payload={"context": "A"}) != \
            a2a_fingerprint(**base, payload={"context": "B"})

    def test_fingerprint_stable_prefix(self):
        from src.api.a2a_context import a2a_fingerprint
        fp = a2a_fingerprint("owner/repo", "#5", "coding", "a2a_event", {})
        assert fp.startswith("fp:") and len(fp) == 35


class TestDispatchFingerprintDedup4913(A2AGuardTestBase):
    def _body(self, agent="coding", context="Issue #4913 幂等测试"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": "",
                "context": context,
            },
        }

    def test_same_payload_across_window_merges_with_dup_of(self):
        client = self._setup()
        first = client.post("/api/a2a", json=self._body())
        first_seq = first.json()["seq"]
        assert first_seq > 0
        # 直接置 completed（派发无可用引擎时事件可能先落 failed，不参与指纹合并）
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET status='completed', "
                      "completed_at=datetime('now','-600 seconds'), "
                      "created_at=datetime('now','-600 seconds') WHERE seq=?",
                      (first_seq,))
            db.commit()

        dup = client.post("/api/a2a", json=self._body())
        data = dup.json()
        assert data["skipped"] == "duplicate_key", data
        assert data["dup_of"] == first_seq, data
        assert data["handoff_seq"] == first_seq, data
        assert data["dedup_reason"] == "fingerprint", data
        assert len(self._events_for("coding")) == 1, "同一 payload 跨窗也只允许一个事件"

    def test_different_payload_is_not_fingerprint_merged(self):
        client = self._setup()
        first = client.post("/api/a2a", json=self._body(context="第一轮")).json()
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET status='completed', "
                      "completed_at=datetime('now','-600 seconds'), "
                      "created_at=datetime('now','-600 seconds') WHERE seq=?",
                      (first["seq"],))
            db.commit()
        second = client.post("/api/a2a", json=self._body(context="第二轮不同内容")).json()
        assert second.get("skipped") != "duplicate_key", second
        assert second["seq"] > 0 and second["seq"] != first["seq"]


class TestClosedIssueGuard4913(A2AGuardTestBase):
    def _body(self, agent="coding"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": "",
                "context": "closed issue guard",
            },
        }

    def test_closed_state_is_terminal(self):
        from src.api.a2a_terminal_guard import evaluate_terminal_state
        state = evaluate_terminal_state(["bug"], issue_state="closed")
        assert state["terminal"] is True
        assert state["state_closed"] is True
        assert "issue_state_closed" in state["triggers"]

    def test_closed_issue_rejected_without_task_and_audited(self, monkeypatch):
        client = self._setup()
        import src.api.a2a_terminal_guard as guard
        monkeypatch.setattr(guard, "_fetch_vcs_state", lambda *a, **k: {
            "available": True, "labels": ["bug"], "issue_texts": [],
            "carrier_comments": {}, "effective_pr": 0, "manual_override": {},
            "issue_state": "closed",
        })
        guard.clear_cache()

        resp = client.post("/api/a2a", json=self._body(agent="qa"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed_terminal", data
        assert data["seq"] == 0
        assert self._events_for("qa") == []
        with db_lock:
            c = db.cursor()
            c.execute("SELECT reason FROM event_skipped WHERE repo_key=? "
                      "ORDER BY rowid DESC LIMIT 1", (REPO_KEY,))
            row = c.fetchone()
        assert row and row[0] == "issue_closed_terminal", row


class TestRunIdAllocation4913:
    def test_run_id_conflict_is_explicit_error(self, monkeypatch):
        import src.domains.runtime.engine.run_identity as ri
        from src.domains.runtime.engine.run_identity import (
            RunIdConflictError, allocate_run_id)

        monkeypatch.setattr(ri, "new_run_id", lambda: "collision")
        def _boom(run_id, task_id=""):
            raise RunIdConflictError(f"duplicate {run_id}", attempts=1)
        monkeypatch.setattr(ri, "_register_run_id", _boom)
        try:
            allocate_run_id(task_id="t1", max_attempts=3)
        except RunIdConflictError as exc:
            assert exc.code == "RUN_ID_CONFLICT"
        else:
            raise AssertionError("run_id conflict must be explicit")

    def test_allocate_returns_stable_registered_candidate(self, monkeypatch):
        import src.domains.runtime.engine.run_identity as ri
        monkeypatch.setattr(ri, "_register_run_id", lambda run_id, task_id="": True)
        monkeypatch.setattr(ri, "new_run_id", lambda: "candidate")
        assert ri.allocate_run_id(task_id="t1") == "candidate"


class TestUtcAndAttachmentManifest4913:
    def test_normalize_utc_outputs_utc_iso(self):
        from datetime import datetime, timedelta, timezone
        from src.kernel.time_utils import normalize_utc
        cst = timezone(timedelta(hours=8))
        assert normalize_utc(datetime(2026, 1, 1, 8, 0, tzinfo=cst)).startswith(
            "2026-01-01T00:00:00")
        assert "Z" not in normalize_utc(datetime(2026, 1, 1, tzinfo=timezone.utc)).replace(
            "00:00:00", "")
        assert normalize_utc("2026-01-01T00:00:00+00:00").endswith("+00:00")

    def test_canonical_attachments_sorted_and_deduped(self):
        from src.kernel.time_utils import canonical_attachments
        a = canonical_attachments([
            {"url": "https://x/b.png", "name": "b"}, "https://x/a.png",
            {"href": "https://x/b.png", "filename": "b"}])
        assert [x["url"] for x in a] == ["https://x/a.png", "https://x/b.png"]
        assert canonical_attachments(None) == []
