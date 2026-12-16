"""Issue #6383：`pulls update` 会话 token 权限口径对齐（契约/help ↔ 运行时）。

缺陷：契约/help 只声明「session (tk_) only」，不声明 tk_ 的可写字段面；运行时由端点内
字段表裁决，于是出现「文档允许、运行 403」。同族还有两处越界通道：
`allow_cross_issue` 可绕过本链 PR 绑定，以及未声明关联 Issue 且台账无来源任务的 PR
对任意 tk_ 可写。

验收：
- 契约 description 与 `x-session-token-write-fields` 由运行时字段表派生（防漂移）；
- 本任务 PR body-only / title-only PATCH 放行，字段逐字节透传；
- 非本任务 PR、`state`、`allow_cross_issue`、白名单外字段：403 + 稳定码 + 降级路径，零上游写；
- tko_ 仍不能 PATCH PR。
"""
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
    """当前契约里 `pulls update` 的 operation（清缓存，防其它用例先建过一次）。"""
    app.openapi_schema = None
    schema = app.openapi()
    return schema["paths"][_PATH]["patch"]


class TestContractDerivesFromRuntimeTable:
    """契约/help 与运行时裁决共用同一份字段表——两处各写一份就是本 Issue 的起因。"""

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
        """`PRUpdateBody` 每个字段必须归入可写面或用户级面——漏一项就是半收敛的字段面。"""
        body_fields = set(gra.PRUpdateBody.model_fields)
        writable = set(gra._AGENT_PR_UPDATABLE_FIELDS)
        user_only = set(gra._AGENT_PR_USER_ONLY_FIELDS)
        assert body_fields == writable | user_only, (
            f"未归类字段: {body_fields - (writable | user_only)}；"
            f"字段表多出: {(writable | user_only) - body_fields}")

    def test_operation_stays_session_only(self):
        """tk_ 是该端点的既有通道（#6025），本次只收口字段面，不改 scope 口径。"""
        assert _pull_update_op()["x-token-scope"] == "session_only"


def _override(user):
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(user)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"


def _wire(monkeypatch, tmp_path, pr_detail=None, captured=None, origin_task=""):
    """真实守卫链：只 stub 上游 IO、凭据解析与台账旁证。

    `_capability_guard`、router 级 `_deny_takeover_mutations`、`_release_guard_reject`、
    `resolve_session_task_issue` 全部真实执行；任务 Issue 经独立 sqlite 快照解析
    （`agent_tasks(id, issue_id)` 最小表，口径同 tests/runtime/test_issue_2225_release_guard.py）。
    """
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
    # Issue #6911 新增「同会话成功写事件」来源：本套用例覆写同一会话仓/同一 PR，
    # 台账会跨用例残留；这里隔离该来源，继续只验证 #6383 的三条归属信号。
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
        """平台未写关联 Issue、台账也无来源任务：head 分支是本任务分支即认作本任务 PR。"""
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
        """`allow_cross_issue` 是同仓跨单的显式旁路，会话通道不得携带。"""
        r, captured = _patch(monkeypatch, tmp_path, {"title": "改他单 PR", "allow_cross_issue": True})
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == _DENIED_CODE
        assert "allow_cross_issue" in detail["message"]
        assert detail["required_credential"] == "user_level"
        assert captured == []

    def test_labels_denied_even_with_title(self, monkeypatch, tmp_path):
        """Spec v2 把 labels 划出会话写面（仍属用户级）：与 title 同发仍 403，零上游写。"""
        r, captured = _patch(monkeypatch, tmp_path,
                             {"title": "fix: #6383 标题", "labels": "auto-pr"})
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == _DENIED_CODE
        assert "labels" in detail["message"]
        assert detail["required_credential"] == "user_level"
        assert captured == []

    def test_foreign_origin_task_denied(self, monkeypatch, tmp_path):
        """PR 无关联 Issue、台账来源是别的任务 → 非本任务 PR，403 且零上游写。"""
        r, captured = _patch(monkeypatch, tmp_path, {"body": "正文更正"},
                             pr_detail={"number": 1, "issues": [], "body": "",
                                        "head": {"ref": "feat/issue-9999"}},
                             origin_task="task:t-other")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == _DENIED_CODE
        assert captured == []

    def test_unattributable_pr_denied(self, monkeypatch, tmp_path):
        """三信号皆无（无关联 Issue / 无台账来源 / 分支不是本任务）→ 403。"""
        r, captured = _patch(monkeypatch, tmp_path, {"title": "改外部 PR"},
                             pr_detail={"number": 1, "issues": [], "body": "",
                                        "head": {"ref": "main"}})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == _DENIED_CODE
        assert captured == []

    def test_body_mention_without_explicit_link_denied(self, monkeypatch, tmp_path):
        """正文提及本任务、但无显式 issues 关联且无归属信号 → 403，零上游写。

        归属只认显式关联 / 台账来源 / 任务分支三信号；正文 `#N` 是弱信号，不得据此
        把外部 PR 认作本任务 PR（否则等于放开非本任务 PR 的写权限）。
        """
        r, captured = _patch(monkeypatch, tmp_path, {"title": "hijack foreign PR"},
                             pr_detail={"number": 1, "issues": [],
                                        "body": "顺手改一下 #6383 的标题",
                                        "head": {"ref": "main"}})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == _DENIED_CODE
        assert captured == []

    def test_foreign_linked_issue_still_blocked_by_consistency_guard(self, monkeypatch, tmp_path):
        """声明的关联 Issue 是他号：既有 409 一致性断言语义不变（不降级、不改码）。"""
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