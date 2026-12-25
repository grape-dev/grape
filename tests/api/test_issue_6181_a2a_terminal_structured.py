# -*- coding: utf-8 -*-
"""Issue #6181：a2a handoff 终态拒单结构化字段与「忽略」错误码。

覆盖 Spec 验收：终态拒单错误体携带 terminal_type / gitcode_state / consistent /
recoverable（+ recovery_action / ignorable / ignore_code），调用方仅凭错误体即可判定
「忽略」还是「人工重开」；不可恢复终态返回稳定 ignore_code=A2A_ISSUE_TERMINAL_IGNORABLE。
"""
import uuid

from src.api import a2a_dispatch_idempotency as idem
from src.kernel.repo_key import (
    A2A_ISSUE_CLOSED, A2A_ISSUE_STATUS_DRIFT, A2A_ISSUE_TERMINAL_IGNORABLE,
    A2A_TASK_CANCELLED,
)
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

ISSUE_NUMBER = 5


def _clean_issue():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO_KEY, ISSUE_NUMBER))
        db.commit()


def _seed_issue(status: str, stage: str = "coding",
                completed_reason: str = "") -> int:
    _clean_issue()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage, completed_reason) VALUES (0, 'tester', ?, ?, 'terminal', ?, ?, ?)",
            (REPO_KEY, ISSUE_NUMBER, status, stage, completed_reason))
        cid = c.lastrowid
        db.commit()
    return cid


def _session_headers(issue_number=ISSUE_NUMBER):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i6181-{issue_number}-{uuid.uuid4().hex}", repo_key=REPO_KEY,
        agent_type="coding", user_id=0)
    return {"Authorization": f"Bearer {tok}"}


class TestLifecycleTerminalFields:
    def teardown_method(self):
        _clean_issue()

    def test_terminal_type_mapping(self):
        assert idem._terminal_type_of("closed") == "closed"
        assert idem._terminal_type_of("completed") == "closed"
        assert idem._terminal_type_of("done") == "closed"
        assert idem._terminal_type_of("cancelled") == "cancelled"
        assert idem._terminal_type_of("invalid") == "invalid"
        assert idem._terminal_type_of("open") == ""
        assert idem._terminal_type_of("coding") == ""

    def test_closed_both_sides_is_consistent_ignorable(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("completed", completed_reason="issue_closed")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "issue_closed", out
        assert out["terminal_type"] == "closed", out
        assert out["gitcode_state"] == "closed", out
        assert out["consistent"] is True, out
        assert out["recoverable"] is False, out
        assert out["ignorable"] is True, out
        assert out["ignore_code"] == "A2A_ISSUE_TERMINAL_IGNORABLE", out
        assert out["recovery_action"] == "reopen", out

    def test_cancelled_both_sides_is_consistent_ignorable(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("cancelled")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "issue_closed", out
        assert out["terminal_type"] == "cancelled", out
        assert out["gitcode_state"] == "closed", out
        assert out["consistent"] is True, out
        assert out["ignorable"] is True, out
        assert out["recovery_action"] == "reopen", out

    def test_completed_open_drift_is_inconsistent_recoverable(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("completed", completed_reason="issue_closed")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == idem.A2A_ISSUE_STATUS_DRIFT_REASON, out
        assert out["terminal_type"] == "closed", out
        assert out["gitcode_state"] == "open", out
        assert out["consistent"] is False, out
        assert out["recoverable"] is True, out
        assert out["ignorable"] is False, out
        assert out["recovery_action"] == "force_retry", out

    def test_cancelled_open_is_inconsistent_recoverable(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("cancelled")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "task_cancelled", out
        assert out["terminal_type"] == "cancelled", out
        assert out["gitcode_state"] == "open", out
        assert out["consistent"] is False, out
        assert out["recoverable"] is True, out
        assert out["recovery_action"] == "force_retry", out
        assert out["ignorable"] is False, out

    def test_platform_open_vcs_closed_is_inconsistent_ignorable(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("coding")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "issue_closed", out
        assert out["terminal_type"] == "", out
        assert out["gitcode_state"] == "closed", out
        assert out["consistent"] is False, out
        assert out["ignorable"] is True, out
        assert out["recovery_action"] == "reopen", out

    def test_vcs_unknown_is_inconsistent_ignorable(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "unknown")
        _seed_issue("completed", completed_reason="issue_closed")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "issue_closed", out
        assert out["terminal_type"] == "closed", out
        assert out["gitcode_state"] == "unknown", out
        assert out["consistent"] is False, out
        assert out["ignorable"] is True, out

    def test_consistency_check_exposes_terminal_fields(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("completed", completed_reason="issue_closed")
        out = idem.check_issue_state_consistency(REPO_KEY, ISSUE_NUMBER)
        assert out["terminal_type"] == "closed", out
        assert out["gitcode_state"] == "closed", out
        assert out["consistent"] is True, out
        assert out["ignorable"] is True, out
        assert out["ignore_code"] == "A2A_ISSUE_TERMINAL_IGNORABLE", out


class TestHandoffTerminalStructuredResponse(A2AGuardTestBase):
    def _body(self, force=False):
        return {
            "agent": "coding",
            "force": force,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": str(ISSUE_NUMBER),
                "context": "issue-6181 terminal",
            },
        }

    def setup_method(self, method):
        _clean_issue()

    def teardown_method(self):
        _clean_issue()
        super().teardown_method()

    def test_issue_closed_returns_ignorable_structured_body(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("completed", completed_reason="issue_closed")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_closed", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        assert data["terminal_type"] == "closed", data
        assert data["gitcode_state"] == "closed", data
        assert data["consistent"] is True, data
        assert data["recoverable"] is False, data
        assert data["recovery_action"] == "reopen", data
        assert data["ignorable"] is True, data
        assert data["ignore_code"] == A2A_ISSUE_TERMINAL_IGNORABLE, data
        assert data["detail"]["ignore_code"] == A2A_ISSUE_TERMINAL_IGNORABLE, data
        assert "terminal_type=closed" in data["message"], data
        assert "gitcode_state=closed" in data["message"], data
        assert "consistent=True" in data["message"], data
        assert A2A_ISSUE_TERMINAL_IGNORABLE in data["hint"], data
        assert self._events_for("coding") == [], "真实关闭不得建任务"

    def test_drift_returns_recoverable_structured_body(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("completed", completed_reason="issue_closed")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_status_drift", data
        assert data["error_code"] == A2A_ISSUE_STATUS_DRIFT, data
        assert data["terminal_type"] == "closed", data
        assert data["gitcode_state"] == "open", data
        assert data["consistent"] is False, data
        assert data["recoverable"] is True, data
        assert data["recovery_action"] == "force_retry", data
        assert data["ignorable"] is False, data
        assert not data.get("ignore_code"), data
        assert "gitcode_state=open" in data["message"], data
        assert self._events_for("coding") == [], "漂移未 force 时不得建任务"

    def test_force_does_not_bypass_real_close(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("cancelled")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(force=True)).json()
        assert data["skipped"] == "issue_closed", data
        assert data["ignorable"] is True, data
        assert data["ignore_code"] == A2A_ISSUE_TERMINAL_IGNORABLE, data
        assert data["terminal_type"] == "cancelled", data
        assert self._events_for("coding") == [], "真实关闭 force 也不得建任务"

    def test_task_cancelled_response_has_no_ignore_code(self, monkeypatch):
        # 平台 cancelled + VCS closed 会升级为 issue_closed（真实关闭），不是 task_cancelled；
        # 这里验证 force 恢复前的 cancelled 响应仍透出 terminal_type=closed。
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("cancelled")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "task_cancelled", data
        assert data["error_code"] == A2A_TASK_CANCELLED, data
        assert data["terminal_type"] == "cancelled", data
        assert data["gitcode_state"] == "open", data
        assert data["recoverable"] is True, data
        assert data["ignorable"] is False, data