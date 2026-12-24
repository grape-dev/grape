import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6383.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

import src.api.auth_caps as auth_caps
import src.api.git_repo_api as gra
from src.api.db_setup import init_database
from src.api.main import app

init_database()
_client = TestClient(app)

_PATH = "/api/git-repo/{owner}/{repo}/pulls/{number}"
_URL = "/api/git-repo/example-user/demo/pulls/1"
_DENIED_CODE = auth_caps.SESSION_TOKEN_SCOPE_DENIED

_SESSION_USER = {
    "id": "u-worker",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-6383",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}
_TAKEOVER_USER = {
    "id": "u-takeover",
    "username": "takeover",
    "auth_type": "takeover",
    "session_key": "takeover:t-6383",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}


def _pull_update_op() -> dict:
    app.openapi_schema = None
    schema = app.openapi()
    return schema["paths"][_PATH]["patch"]


class TestContractDerivesFromRuntimeTable:

    def test_contract_write_fields_equal_runtime_table(self):
        op = _pull_update_op()
        assert op["x-session-token-write-fields"] == sorted(gra._AGENT_PR_UPDATABLE_FIELDS)

    def test_scope_note_is_generated_and_embedded(self):
        op = _pull_update_op()
        note = gra._agent_pull_update_scope_note()
        assert note in (op.get("description") or "")
        for _field in gra._AGENT_PR_UPDATABLE_FIELDS:
            assert _field in note, f"可写字段 {_field} 未进入契约说明"
        for _field in gra._AGENT_PR_USER_ONLY_FIELDS:
            assert _field in note, f"用户级字段 {_field} 未进入契约说明"
        assert _DENIED_CODE in note, "契约未声明越权拒绝码"

    def test_write_face_and_user_only_face_are_disjoint(self):
        assert not (set(gra._AGENT_PR_UPDATABLE_FIELDS) & set(gra._AGENT_PR_USER_ONLY_FIELDS))

    def test_update_body_fields_covered_by_write_and_user_only_faces(self):
        body_fields = set(gra.PRUpdateBody.model_fields)
        writable = set(gra._AGENT_PR_UPDATABLE_FIELDS)
        user_only = set(gra._AGENT_PR_USER_ONLY_FIELDS)
        assert body_fields == writable | user_only, (
            f"未归类字段: {body_fields - (writable | user_only)}；"
            f"字段表多出: {(writable | user_only) - body_fields}")

    def test_operation_stays_session_only(self):
        assert _pull_update_op()["x-token-scope"] == "session_only"


def _override(user):
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(user)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"


def _wire(monkeypatch, tmp_path, pr_detail=None, captured=None, origin_task=""):
    import sqlite3

    from src.kernel import session_manager as _sm

    db_file = tmp_path / "sessions.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, issue_id TEXT, env_extra TEXT DEFAULT '{}')")
        conn.execute("INSERT INTO agent_tasks (id, issue_id) VALUES ('task:t-6383', '#6383')")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(_sm, "_db_path", str(db_file))

    detail = pr_detail if pr_detail is not None else {"number": 1, "issues": [{"number": 6383}],
                                                      "head": {"ref": "feat/issue-6383"}}

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        if method == "GET":
            return dict(detail)
        if captured is not None and payload is not None:
            captured.append(payload)
        return {"number": 1, "title": (payload or {}).get("title", ""),
                "body": (payload or {}).get("body", "")}

    monkeypatch.setattr(gra, "_vcs_req", _fake_vcs)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gra, "_pr_origin_task", lambda *a, **k: origin_task)
    from src.kernel import outbound_ledger as _ledger
    monkeypatch.setattr(_ledger, "session_touched_pr", lambda *a, **k: False)


def _patch(monkeypatch, tmp_path, json_body, *, pr_detail=None, origin_task=""):
    captured = []
    _override(_SESSION_USER)
    _wire(monkeypatch, tmp_path, pr_detail=pr_detail, captured=captured,
          origin_task=origin_task)
    try:
        r = _client.patch(_URL, json=json_body)
    finally:
        app.dependency_overrides.clear()
    return r, captured


class TestSessionTokenAllowMatrix:
    def test_body_only_update_succeeds(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path,
                             {"body": "## 概述\n\n自动实现 Issue #6383"})
        assert r.status_code == 200, r.text
        assert captured and captured[-1]["body"] == "## 概述\n\n自动实现 Issue #6383"
        assert "state" not in captured[-1]

    def test_title_only_update_succeeds(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"title": "fix: #6383 更正标题"})
        assert r.status_code == 200, r.text
        assert captured and captured[-1]["title"] == "fix: #6383 更正标题"

    def test_ownership_by_head_branch_when_no_issue_link(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"body": "正文更正（无 Issue 主语）"},
                             pr_detail={"number": 1, "issues": [], "body": "",
                                        "head": {"ref": "feat/issue-6383"}})
        assert r.status_code == 200, r.text
        assert captured


class TestSessionTokenDenyMatrix:
    @pytest.mark.parametrize("state", ["closed", "open"])
    def test_state_denied(self, monkeypatch, tmp_path, state):
        r, captured = _patch(monkeypatch, tmp_path, {"body": "x", "state": state})
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == _DENIED_CODE
        assert detail["required_credential"] == "user_level"
        assert detail["next_step"]
        assert captured == []

    def test_allow_cross_issue_denied(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"title": "改他单 PR", "allow_cross_issue": True})
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == _DENIED_CODE
        assert "allow_cross_issue" in detail["message"]
        assert detail["required_credential"] == "user_level"
        assert captured == []

    def test_labels_denied_even_with_title(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path,
                             {"title": "fix: #6383 标题", "labels": "auto-pr"})
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == _DENIED_CODE
        assert "labels" in detail["message"]
        assert detail["required_credential"] == "user_level"
        assert captured == []

    def test_foreign_origin_task_denied(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"body": "正文更正"},
                             pr_detail={"number": 1, "issues": [], "body": "",
                                        "head": {"ref": "feat/issue-9999"}},
                             origin_task="task:t-other")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == _DENIED_CODE
        assert captured == []

    def test_unattributable_pr_denied(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"title": "改外部 PR"},
                             pr_detail={"number": 1, "issues": [], "body": "",
                                        "head": {"ref": "main"}})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == _DENIED_CODE
        assert captured == []

    def test_body_mention_without_explicit_link_denied(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"title": "hijack foreign PR"},
                             pr_detail={"number": 1, "issues": [],
                                        "body": "顺手改一下 #6383 的标题",
                                        "head": {"ref": "main"}})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == _DENIED_CODE
        assert captured == []

    def test_foreign_linked_issue_still_blocked_by_consistency_guard(self, monkeypatch, tmp_path):
        r, captured = _patch(monkeypatch, tmp_path, {"title": "hijack title"},
                             pr_detail={"number": 1, "issues": [{"number": 9999}],
                                        "head": {"ref": "feat/issue-9999"}})
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["error_code"] == "ISSUE_ASSERT_MISMATCH"
        assert captured == []


class TestTakeoverStillDenied:
    def test_takeover_cannot_patch_pull(self, monkeypatch, tmp_path):
        _override(_TAKEOVER_USER)
        _wire(monkeypatch, tmp_path)
        try:
            r = _client.patch(_URL, json={"body": "x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "takeover_governance_denied"
