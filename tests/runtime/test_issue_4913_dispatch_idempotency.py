"""Issue #4913：A2A 派发幂等 + closed 拒发 + run_id 唯一 + 时间/附件口径测试。"""
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


class TestStableFingerprint4913:
    """唯一指纹实现 = ``a2a_dispatch_idempotency.compute_dispatch_fingerprint``。"""

    def test_fingerprint_ignores_non_semantic_fields_and_key_order(self):
        from src.api.a2a_dispatch_idempotency import compute_dispatch_fingerprint
        p1 = {"context": "实现幂等", "pr_number": "9", "timestamp": "2026-01-01T00:00:00Z"}
        p2 = {"pr_number": "9", "context": "实现幂等", "request_id": "req-xyz",
              "event_seq": 123, "run_id": "abc"}
        assert compute_dispatch_fingerprint("Owner/Repo", 5, "coding", p1) == \
            compute_dispatch_fingerprint("Owner/Repo", 5, "coding", p2)

    def test_fingerprint_changes_with_semantic_payload(self):
        from src.api.a2a_dispatch_idempotency import compute_dispatch_fingerprint
        assert compute_dispatch_fingerprint("owner/repo", 5, "coding", {"context": "A"}) != \
            compute_dispatch_fingerprint("owner/repo", 5, "coding", {"context": "B"})

    def test_fingerprint_stable_prefix(self):
        from src.api.a2a_dispatch_idempotency import compute_dispatch_fingerprint
        fp = compute_dispatch_fingerprint("owner/repo", "#5", "coding", {})
        assert fp.startswith("a2afp:") and len(fp) == 38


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
            # 事件与指纹台账都回拨 600s（>120s 旧窗口、<1800s 新窗口）：
            # 若仍按 120s 窗口判定则台账会过期放行新事件，本用例即失败；
            # 只有跨 120s 窗口仍按 fingerprint 合并才算真正覆盖 AC1。
            c.execute("UPDATE grape_t_a2a_dispatch_fingerprint "
                      "SET first_seen_at=datetime('now','-600 seconds'), "
                      "last_seen_at=datetime('now','-600 seconds') WHERE repo_key=?",
                      (REPO_KEY,))
            db.commit()

        dup = client.post("/api/a2a", json=self._body())
        data = dup.json()
        # Issue #6531：跨窗同 payload 命中也按幂等成功返回（不再以失败码表达）。
        assert data["already_dispatched"] is True, data
        assert data["handoff_result"] == "ok", data
        assert data["dedup_kind"] in ("duplicate_key", "duplicate_fingerprint"), data
        assert data["dup_of"] == first_seq, data
        assert data["handoff_seq"] == first_seq, data
        assert data["dedup_reason"] == "fingerprint", data
        assert len(self._events_for("coding")) == 1, "同一 payload 跨窗也只允许一个事件"
        # Issue #4913（SPEC-2）：审计 detail 必须可按 dup_of 检索并区分指纹合并。
        skips = self._skips_for()
        detail = [d for r, d in skips
                  if r in (f"duplicate_key:{first_seq}",
                           f"duplicate_fingerprint:{first_seq}")][-1]
        assert f"dup_of={first_seq}" in detail, detail
        assert "dedup_reason=fingerprint" in detail, detail
        assert ("fingerprint=fp:" in detail
                or "fingerprint=a2afp:" in detail), detail

    def test_same_payload_beyond_window_starts_new_event(self):
        # 平台 R2/R3 B2 验证项：1800s 窗口之外的同 payload 重放必须开新事件，
        # 不得合并进旧 seq（dup_of 不得指向旧事件、不建新 task 的故障场景）。
        client = self._setup()
        first = client.post("/api/a2a", json=self._body())
        first_seq = first.json()["seq"]
        assert first_seq > 0
        with db_lock:
            c = db.cursor()
            # 事件与指纹台账都回拨 3700s（> 1800s 窗口上限）：窗口外。
            c.execute("UPDATE events SET status='completed', "
                      "completed_at=datetime('now','-3700 seconds'), "
                      "created_at=datetime('now','-3700 seconds') WHERE seq=?",
                      (first_seq,))
            c.execute("UPDATE grape_t_a2a_dispatch_fingerprint "
                      "SET first_seen_at=datetime('now','-3700 seconds'), "
                      "last_seen_at=datetime('now','-3700 seconds') WHERE repo_key=?",
                      (REPO_KEY,))
            db.commit()

        replay = client.post("/api/a2a", json=self._body())
        data = replay.json()
        assert data["seq"] > 0, data
        assert data["seq"] != first_seq, "窗口外重放必须产生新事件，不得合并旧 seq"
        assert not data.get("skipped"), data
        assert not data.get("dup_of"), data
        assert len(self._events_for("coding")) == 2, "窗口外重放应产生第二个事件"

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

    def test_closed_states_are_terminal(self):
        from src.api.a2a_dispatch_idempotency import is_issue_closed_state
        for state in ("closed", "done", "cancelled", "canceled", "completed", "CLOSED"):
            assert is_issue_closed_state(state) is True, state
        assert is_issue_closed_state("open") is False

    def test_closed_issue_rejected_without_task_and_audited(self, monkeypatch):
        client = self._setup()
        import src.api.a2a_dispatch_idempotency as idem
        # 生产 closed 门禁统一为 ``check_issue_closed`` → reason=issue_closed；
        # 这里注入 closed 状态，验证任意目标 agent 都被拒发且不建 task。
        monkeypatch.setattr(idem, "check_issue_closed",
                            lambda *a, **k: (True, "closed", "test"))

        resp = client.post("/api/a2a", json=self._body(agent="qa"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed", data
        assert data["seq"] == 0
        assert self._events_for("qa") == []
        with db_lock:
            c = db.cursor()
            c.execute("SELECT reason FROM event_skipped WHERE repo_key=? "
                      "ORDER BY rowid DESC LIMIT 1", (REPO_KEY,))
            row = c.fetchone()
        assert row and row[0] == "issue_closed", row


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

    def _conflict(self, monkeypatch):
        import pytest
        import src.domains.runtime.engine.run_identity as ri
        from src.domains.runtime.engine.run_identity import RunIdConflictError

        def _boom(run_id, task_id=""):
            raise RunIdConflictError(f"duplicate {run_id}", attempts=1)
        monkeypatch.setattr(ri, "_register_run_id", _boom)
        return pytest, RunIdConflictError

    def test_ensure_task_run_strict_raises_and_default_degrades(self, monkeypatch):
        pytest, RunIdConflictError = self._conflict(monkeypatch)
        from src.domains.runtime.engine.run_identity import ensure_task_run
        task_id = "t-4913-conflict"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
                "issue_id, repo_key, agent_type, prompt) "
                "VALUES (?, 'sess-guard-coding', 0, 0, '#5', ?, 'coding', 'x')",
                (task_id, REPO_KEY))
            db.commit()
        try:
            with pytest.raises(RunIdConflictError):
                ensure_task_run(task_id, strict=True)
            # 既有降级语义不变：非 strict 仍返回空 run_id、不阻断 claim。
            assert ensure_task_run(task_id) == ("", 0)
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
                db.commit()

    def test_start_takeover_maps_run_id_conflict(self, monkeypatch):
        import time
        import pytest
        import src.domains.runtime.engine.takeover as tk
        import src.kernel.auth_sdk.auth_token as at
        pytest, RunIdConflictError = self._conflict(monkeypatch)
        monkeypatch.setattr(tk, "active_takeover_for", lambda *a, **k: None)
        monkeypatch.setattr(tk, "find_running_task",
                            lambda *a, **k: {"id": "t-4913-conflict", "status": "running",
                                             "agent_type": "coding", "event_seq": 1})
        monkeypatch.setattr(tk, "next_takeover_generation", lambda *a, **k: 1)
        monkeypatch.setattr(at, "issue_takeover_token", lambda **k: {
            "token": "tko_x", "token_sha256": "h", "expires_at": int(time.time()) + 600})
        monkeypatch.setattr(at, "revoke_takeover_token", lambda *a, **k: None)
        task_id = "t-4913-conflict"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
                "issue_id, repo_key, agent_type, prompt) "
                "VALUES (?, 'sess-guard-coding', 0, 1, '#5', ?, 'coding', 'x')",
                (task_id, REPO_KEY))
            db.commit()
        try:
            with pytest.raises(tk.TakeoverError) as ei:
                tk.start_takeover(repo_key=REPO_KEY, issue_number="5", user={"id": "1"})
            assert ei.value.code == "run_id_conflict", ei.value.code
            assert ei.value.extra.get("error_code") == RunIdConflictError.code
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
                db.commit()


class TestUtcAndAttachmentManifest4913:
    def test_utc_now_iso_has_utc_offset(self):
        from src.kernel.time_utils import utc_now_iso
        assert utc_now_iso().endswith("+00:00")

    def test_canonical_attachments_sorted_and_deduped(self):
        from src.kernel.time_utils import canonical_attachments
        a = canonical_attachments([
            {"url": "https://x/b.png", "name": "b"}, "https://x/a.png",
            {"href": "https://x/b.png", "filename": "b"}])
        assert [x["url"] for x in a] == ["https://x/a.png", "https://x/b.png"]
        assert canonical_attachments(None) == []

    def test_fingerprint_canonicalizes_attachment_order(self):
        from src.api.a2a_dispatch_idempotency import compute_dispatch_fingerprint
        a = [{"url": "https://x/a.png", "name": "a"},
             {"url": "https://x/b.png", "name": "b"}]
        assert compute_dispatch_fingerprint(
            "owner/repo", 5, "coding", {"attachments": a}) == \
            compute_dispatch_fingerprint(
                "owner/repo", 5, "coding", {"attachments": list(reversed(a))})

    def test_event_payload_attachments_kept_raw_in_storage_and_normalized_on_read(self):
        import json
        from unittest.mock import patch
        from src.domains.runtime.event_store import append_event
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.routes.events import get_event_detail
        raw_attachments = ["https://x/b.png",
                           {"url": "https://x/a.png", "name": "a"}]
        seq = append_event(
            repo_key="gitcode:owner/repo4913", event_type="a2a_event",
            title="attachments shape", issue_id="#5", source="a2a",
            agent_type="coding", summary="attachments shape",
            payload={"attachments": list(raw_attachments)}, status="completed")
        with db_lock:
            c = db.cursor()
            stored = c.execute("SELECT payload FROM events WHERE seq=?",
                               (seq,)).fetchone()[0]
        assert json.loads(stored)["attachments"] == raw_attachments, \
            "存储层必须保持存量形状，不在写入时改写为字典"
        with patch("src.api.deps.check_repo_access", return_value=None):
            detail = get_event_detail(seq, user={"id": "test"})
        atts = detail["payload"]["attachments"]
        assert [a["url"] for a in atts] == ["https://x/a.png", "https://x/b.png"]
        assert all(isinstance(a, dict) for a in atts)


class TestSkipResponseSemantics4913(A2AGuardTestBase):
    """Issue #4913 S3：仅重复合并分支透传 dup_of；活跃分支标 dedup_reason=active。"""

    def _skip(self, kind, info):
        import json
        from src.domains.runtime.routes.webhook import _a2a_guard_skip_response
        self._setup()
        resp = _a2a_guard_skip_response(
            REPO_KEY, "5", "coding", "default", kind, dict(info))
        return json.loads(bytes(resp.body).decode())

    def test_active_dispatch_marks_dedup_reason_active_without_dup_of(self):
        data = self._skip("active_dispatch",
                          {"seq": 77, "status": "running", "agent": "qa"})
        # Issue #6531：活跃命中是幂等成功；仍保留 dedup_reason=active 归因。
        assert data["already_dispatched"] is True, data
        assert data["dedup_kind"] == "active_dispatch", data
        assert data["dedup_reason"] == "active", data
        assert "dup_of" not in data, data
        assert "handoff_seq" not in data, data

    def test_downstream_running_marks_dedup_reason_active_without_dup_of(self):
        data = self._skip("downstream_running",
                          {"seq": 88, "status": "running", "agent": "qa"})
        assert data["skipped"] == "downstream_running", data
        assert data["dedup_reason"] == "active", data
        assert "dup_of" not in data, data
        assert "handoff_seq" not in data, data

    def test_duplicate_merge_still_transmits_dup_of(self):
        data = self._skip("duplicate_key",
                          {"seq": 99, "status": "running", "agent": "qa",
                           "dedup_reason": "fingerprint",
                           "fingerprint": "fp:abc"})
        assert data["dup_of"] == 99, data
        assert data["handoff_seq"] == 99, data
        assert data["dedup_reason"] == "fingerprint", data
