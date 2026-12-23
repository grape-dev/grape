# -*- coding: utf-8 -*-
"""Issue #5990：a2a handoff 平台 status 与 VCS state 不一致的判定/报错/恢复。

覆盖 Spec 验收：
- 预校验组合平台 status/stage 与 VCS state，错误回显双态；
- 「平台 cancelled + VCS open」可恢复（force=true 重发）；
- 真实关闭（平台 + VCS 双 closed）与漂移可区分，且 force 不能越过真实关闭；
- 只读一致性校验接口无写副作用。
"""
import uuid

from src.api import a2a_dispatch_idempotency as idem
from src.kernel.repo_key import (
    A2A_ISSUE_CLOSED, A2A_ISSUE_STATUS_DRIFT, A2A_TASK_CANCELLED,
)
from src.api.a2a_dispatch_idempotency import A2A_ISSUE_STATUS_DRIFT_REASON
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
            "status, stage, completed_reason) VALUES (0, 'tester', ?, ?, 'state-drift', ?, ?, ?)",
            (REPO_KEY, ISSUE_NUMBER, status, stage, completed_reason))
        cid = c.lastrowid
        db.commit()
    return cid


def _session_headers(issue_number=ISSUE_NUMBER):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i5990-{issue_number}-{uuid.uuid4().hex}", repo_key=REPO_KEY,
        agent_type="coding", user_id=0)
    return {"Authorization": f"Bearer {tok}"}


class TestLifecycleCombination:
    def teardown_method(self):
        _clean_issue()

    def test_cancelled_plus_vcs_open_is_recoverable_drift(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("cancelled", completed_reason="system_compensation")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "task_cancelled", out
        assert out["platform_status"] == "cancelled", out
        assert out["vcs_state"] == "open", out
        assert out["drift"] is True and out["recoverable"] is True, out
        assert out["task_status"] == "cancelled" and out["issue_state"] == "open", out

    def test_cancelled_plus_vcs_closed_is_real_close(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("cancelled")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "issue_closed", out
        assert out["platform_status"] == "cancelled", out
        assert out["vcs_state"] == "closed", out
        assert out["drift"] is False and out["recoverable"] is False, out

    def test_completed_plus_vcs_open_is_status_drift(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("completed", completed_reason="issue_closed")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == A2A_ISSUE_STATUS_DRIFT_REASON, out
        assert out["drift"] is True and out["recoverable"] is True, out

    def test_vcs_unknown_keeps_backward_compatible_close(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "unknown")
        _seed_issue("completed", completed_reason="issue_closed")
        out = idem.check_issue_lifecycle(REPO_KEY, ISSUE_NUMBER)
        assert out["code"] == "issue_closed", out
        assert out["drift"] is False, out

    def test_consistency_check_is_read_only(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("cancelled")
        out = idem.check_issue_state_consistency(REPO_KEY, ISSUE_NUMBER)
        assert out["platform_status"] == "cancelled", out
        assert out["platform_stage"] == "coding", out
        assert out["vcs_state"] == "open", out
        assert out["drift"] is True and out["recoverable"] is True, out
        assert out["verdict"] == "drift_recoverable", out
        assert out["consistent"] is False and out["guidance"], out
        with db_lock:
            row = db.cursor().execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                (REPO_KEY, ISSUE_NUMBER)).fetchone()
        assert row[0] == "cancelled", "一致性校验不得写平台状态"

    def test_consistency_reader_backfills_platform_closed(self):
        # Issue #5990 QA 复审：注入 state_reader 的提前返回分支也必须回填
        # platform_closed，否则终态平台会被一致性校验误判成 open。
        _seed_issue("cancelled")
        out = idem.check_issue_state_consistency(
            REPO_KEY, ISSUE_NUMBER, state_reader=lambda *a: "open")
        assert out["platform_status"] == "cancelled", out
        assert out["platform_closed"] is True, out
        assert out["drift"] is True and out["recoverable"] is True, out
        assert out["verdict"] == "drift_recoverable", out

    def test_consistency_missing_platform_row_is_open(self):
        # 平台无该 Issue 行 → platform_closed 明确为 False（VCS 权威兜底）。
        _clean_issue()
        out = idem.check_issue_state_consistency(
            REPO_KEY, ISSUE_NUMBER, state_reader=lambda *a: "closed")
        assert out["platform_closed"] is False, out
        assert out["vcs_state"] == "closed", out
        assert out["verdict"] == "platform_open_vcs_closed", out


class TestHandoffErrorAndRecovery(A2AGuardTestBase):
    def _body(self, force=False):
        return {
            "agent": "coding",
            "force": force,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": str(ISSUE_NUMBER),
                "context": "issue-5990 state drift",
            },
        }

    def setup_method(self, method):
        _clean_issue()

    def teardown_method(self):
        _clean_issue()
        super().teardown_method()

    def test_drift_error_echoes_both_states(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("cancelled")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "task_cancelled", data
        assert data["error_code"] == A2A_TASK_CANCELLED, data
        assert data["platform_status"] == "cancelled", data
        assert data["vcs_state"] == "open", data
        assert data["drift"] is True and data["recoverable"] is True, data
        assert "platform_status=cancelled" in data["message"], data
        assert "vcs_state=open" in data["message"], data
        assert self._events_for("coding") == [], "漂移未 force 时不得建任务"

    def test_force_recovers_cancelled_open_drift(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("cancelled")
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body(force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "task_cancelled", data
        assert data.get("error_code") != A2A_TASK_CANCELLED, data
        assert self._events_for("coding"), "force=true 应恢复重发并创建任务"

    def test_force_does_not_bypass_real_close(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        _seed_issue("cancelled")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(force=True)).json()
        assert data["skipped"] == "issue_closed", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        assert data["platform_status"] == "cancelled", data
        assert data["vcs_state"] == "closed", data
        assert data["drift"] is False, data
        assert self._events_for("coding") == [], "真实关闭 force 也不得建任务"

    def test_completed_open_drift_has_distinct_code(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("completed", completed_reason="issue_closed")
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_status_drift", data
        assert data["error_code"] == A2A_ISSUE_STATUS_DRIFT, data
        assert data["platform_status"] == "completed", data
        assert data["vcs_state"] == "open", data
        assert data["drift"] is True, data

    def test_force_recovers_completed_open_drift(self, monkeypatch):
        # Issue #5990 QA 复审：需求明确覆盖 cancelled/completed 两种终态漂移，
        # force 恢复用例此前仅覆盖 cancelled+open，此处补 completed+open。
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        _seed_issue("completed", completed_reason="issue_closed")
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body(force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "issue_status_drift", data
        assert data.get("error_code") != A2A_ISSUE_STATUS_DRIFT, data
        assert self._events_for("coding"), "completed+open 漂移 force=true 应恢复重发"


class TestStatusConsistencyEndpoint:
    def teardown_method(self):
        _clean_issue()

    def test_status_get_include_consistency(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        cid = _seed_issue("cancelled")
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        resp = client.get(
            f"/api/issues/{cid}/status?include_consistency=true",
            headers=_session_headers())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        cons = data["state_consistency"]
        assert cons["platform_status"] == "cancelled", cons
        assert cons["vcs_state"] == "open", cons
        assert cons["drift"] is True and cons["recoverable"] is True, cons
        assert cons["verdict"] == "drift_recoverable", cons

    def test_status_get_default_has_no_consistency(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state",
                            lambda *a: (_ for _ in ()).throw(AssertionError("no vcs read")))
        cid = _seed_issue("cancelled")
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        resp = client.get(f"/api/issues/{cid}/status", headers=_session_headers())
        assert resp.status_code == 200, resp.text
        assert "state_consistency" not in resp.json()
