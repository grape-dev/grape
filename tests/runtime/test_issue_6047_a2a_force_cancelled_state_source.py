# -*- coding: utf-8 -*-
"""Issue #6047：A2A 失败路径区分 VCS closed / 平台 task cancelled，并支持 force 重发。

验收覆盖：
- 平台任务 cancelled 且 VCS open → ``task_cancelled``，``state_source=platform_task``
  且 hint 显式给出 ``force=true`` 逃生口；
- 同一组合带 ``force=true`` → 越过取消门禁并成功建事件（不整批短路）；
- VCS closed 的 Issue 即使 ``force=true`` 也一律拒绝，语义不回退；
- 批量逐个调用返回可判别结果并逐 Issue 留痕（不整批共用同一失败）。
"""
from src.kernel.repo_key import A2A_ISSUE_CLOSED, A2A_TASK_CANCELLED
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean_issue_rows():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number IN (5, 6)", (REPO_KEY,))
        db.commit()


def _seed_issue(number: int, status: str, completed_reason: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason) VALUES (0, 'tester', ?, ?, 'lifecycle6047', ?, ?)",
            (REPO_KEY, number, status, completed_reason))
        db.commit()


def _body(issue_number="5", *, force=False):
    body = {
        "agent": "coding",
        "payload": {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": str(issue_number),
            "context": f"Issue #6047 lifecycle test {issue_number}",
        },
    }
    if force:
        body["force"] = True
    return body


class TestA2AForceCancelledStateSource6047(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_issue_rows()

    def teardown_method(self):
        _clean_issue_rows()
        super().teardown_method()

    def test_cancelled_reports_platform_task_source_and_force_hint(self):
        _clean_issue_rows()
        _seed_issue(5, "cancelled", "user_cancelled")
        client = self._setup()
        resp = client.post("/api/a2a", json=_body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "task_cancelled", data
        assert data["error_code"] == A2A_TASK_CANCELLED, data
        assert data["state_source"] == "platform_task", data
        assert data["detail"]["state_source"] == "platform_task", data
        assert data["detail"]["state_source_detail"] == "issue.status", data
        assert "force=true" in data["hint"], data
        assert data["retryable"] is False, data
        assert self._events_for("coding") == [], "非 force 重试不得创建任务"
        assert any(r[0] == "task_cancelled" for r in self._skips_for())

    def test_force_redispatch_cancelled_open_issue(self, monkeypatch):
        from src.api import a2a_dispatch_idempotency as _idem
        monkeypatch.setattr(_idem, "_vcs_issue_state", lambda *a, **k: "open")
        _clean_issue_rows()
        _seed_issue(5, "cancelled", "user_cancelled")
        client = self._setup()
        resp = client.post("/api/a2a", json=_body(force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data
        assert int(data.get("seq") or 0) > 0, data
        assert data.get("skipped") != "task_cancelled", data
        assert len(self._events_for("coding")) == 1, "force 重发应创建新任务"

    def test_force_does_not_bypass_vcs_closed(self, monkeypatch):
        from src.api import a2a_dispatch_idempotency as _idem
        monkeypatch.setattr(_idem, "_vcs_issue_state", lambda *a, **k: "closed")
        _clean_issue_rows()
        _seed_issue(5, "cancelled", "user_cancelled")
        client = self._setup()
        resp = client.post("/api/a2a", json=_body(force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        assert data["state_source"] == "vcs", data
        assert data["issue_state"] == "closed", data
        assert "重新打开" in data["message"], data
        assert self._events_for("coding") == [], "VCS closed 不得被 force 放行"
        assert any(r[0] == "issue_closed" for r in self._skips_for())

    def test_vcs_closed_source_normalized_to_vcs(self, monkeypatch):
        from src.api import a2a_dispatch_idempotency as _idem
        from src.api.a2a_dispatch_idempotency import check_issue_lifecycle
        monkeypatch.setattr(_idem, "_vcs_issue_state", lambda *a, **k: "closed")
        _clean_issue_rows()
        _seed_issue(5, "processing")
        out = check_issue_lifecycle(REPO_KEY, 5)
        assert out["code"] == "issue_closed", out
        assert out["state_source"] == "vcs", out
        assert out["state_source_detail"] == "vcs", out

    def test_ordinary_db_closed_source_normalized_to_vcs(self):
        from src.api.a2a_dispatch_idempotency import check_issue_lifecycle
        for status in ("closed", "done", "completed"):
            _clean_issue_rows()
            _seed_issue(5, status)
            out = check_issue_lifecycle(REPO_KEY, 5)
            assert out["code"] == "issue_closed", (status, out)
            assert out["state_source"] == "vcs", (status, out)
            assert out["state_source_detail"] == "issue.status", (status, out)

    def test_batch_each_issue_returns_discriminated_result(self):
        _clean_issue_rows()
        _seed_issue(5, "cancelled", "user_cancelled")
        _seed_issue(6, "completed", "issue_closed")
        client = self._setup()
        first = client.post("/api/a2a", json=_body("5")).json()
        second = client.post("/api/a2a", json=_body("6")).json()
        assert first["skipped"] == "task_cancelled", first
        assert first["state_source"] == "platform_task", first
        assert second["skipped"] == "issue_closed", second
        assert second["state_source"] == "vcs", second
        assert second["detail"]["state_source_detail"] == "issue.status", second
        assert first["skipped"] != second["skipped"], "逐 Issue 结果必须可判别"
        assert any(r[0] == "task_cancelled" for r in self._skips_for("#5"))
        assert any(r[0] == "issue_closed" for r in self._skips_for("#6"))
        assert any("state_source_detail=issue.status" in r[1]
                   for r in self._skips_for("#6")), "审计行须保留原始来源"
        assert self._events_for("coding", issue_id="#5") == []
        assert self._events_for("coding", issue_id="#6") == []