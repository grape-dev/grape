"""Issue #4446：发布前一致性断言的跨 Issue 显式放行通道（allow_cross_issue）。

覆盖三件事：
1. 开关真正可达：4 个请求模型带该字段，7 个 `_release_guard_reject` 调用点透传；
2. 放行收敛：`flag=true` 且目标 Issue 在本仓存在 且 token 属本仓会话才放行，
   探测失败 fail-closed，放行落审计（DB 行 + INFO 日志，写失败不阻断）；
3. 409 文案按因由分流：target/related 提示显式开关，title/anchor 保留原措辞，
   detail 带 `reason`/`hint`。
补充用例（本次 Issue 运营实测）：任务单自身回填正文、正文里引用了别的单（锚点 ≠ 任务）
也会被 anchor 分支 409，带开关后必须能放行。
"""
import sqlite3

from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as git_repo_api
from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.vcs import release_guard
from src.domains.runtime.migrations.release_guard_audit_table import _DDL, _INDEXES

TASK = 4446
CHILD = 4447


def _user(**kw):
    base = {"id": 1, "username": "bot", "auth_type": "session_token",
            "agent_type": "coding", "session_key": "t_4446", "repo_key": "gitcode:o/hello"}
    base.update(kw)
    return base


def _wire(monkeypatch, task_issue=TASK):
    """端点用例公共接线：记录上游调用，session 任务 Issue 固定可解析。"""
    calls = []

    def _fake_vcs_req(*a, **k):
        calls.append((a, k))
        return {"id": 9001, "title": "issue title", "body": "ok"}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_vcs_req)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    if task_issue is not None:
        monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda user: task_issue)
    return calls


def _client(user=None):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: (user or _user())
    return TestClient(app)


def _audit_db(monkeypatch):
    """把审计写入指到临时 sqlite（表来自迁移模块的真实 DDL），返回连接。"""
    # TestClient 在工作线程里跑端点，审计写入跨线程 → 必须放开 check_same_thread
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(_DDL)
    for idx in _INDEXES:
        conn.execute(idx)
    conn.commit()
    lock = __import__("threading").RLock()
    monkeypatch.setattr(release_guard, "_audit_db_target",
                        lambda: (conn, lock, "grape_t_release_guard_cross_issue_audit"))
    return conn


class _LogSpy:
    """收集 release_guard 的结构化日志（INFO 放行行 / WARNING 审计降级行）。"""

    def __init__(self):
        self.messages = []

    def info(self, msg, *a, **k):
        self.messages.append(str(msg))

    def warning(self, msg, *a, **k):
        self.messages.append(str(msg))

    def error(self, msg, *a, **k):
        self.messages.append(str(msg))

    def debug(self, msg, *a, **k):
        self.messages.append(str(msg))


def _rows(conn):
    return conn.execute(
        "SELECT session_key, task_issue, target_issue, operation, repo_key "
        "FROM grape_t_release_guard_cross_issue_audit").fetchall()


# ---------- 契约字段可达 ----------

def test_request_models_expose_allow_cross_issue():
    from src.api.git_repo_api import (
        CommentBody, IssueCreateBody, IssueUpdateBody, PRCreateBody, PRUpdateBody)

    for model in (PRCreateBody, PRUpdateBody, IssueCreateBody, IssueUpdateBody, CommentBody):
        field = model.model_fields.get("allow_cross_issue")
        assert field is not None, f"{model.__name__} 缺少 allow_cross_issue"
        assert field.default is False, f"{model.__name__}.allow_cross_issue 默认必须 False"


def test_all_call_sites_pass_allow_cross_issue():
    """7 个 guard 调用点都必须透传开关（否则又是「能力存在但不可达」）。"""
    import inspect

    src = inspect.getsource(git_repo_api)
    assert len([ln for ln in src.splitlines() if "_release_guard_reject(user," in ln]) == 7
    for op in ('operation="issues create"', 'operation=f"issues update #{number}"',
               'operation="pulls create"', 'operation=f"pulls update #{number}"',
               'operation=f"pulls comment #{number}"'):
        assert op in src, f"缺少 guard 调用点 {op}"
    # 每个调用点两行内必须出现开关透传
    lines = src.splitlines()
    wired = 0
    for i, ln in enumerate(lines):
        if "_release_guard_reject(user," in ln:
            window = "\n".join(lines[i:i + 4])
            if "allow_cross_issue=body.allow_cross_issue" in window:
                wired += 1
    assert wired == 7, f"仅 {wired}/7 个调用点透传 allow_cross_issue"


# ---------- 未带开关：仍然 409，但文案按因由分流 ----------

def test_comment_on_child_issue_without_flag_is_409_with_target_reason(monkeypatch):
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "子单取证结论"})
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["error_code"] == "ISSUE_ASSERT_MISMATCH"
        assert detail["reason"] == "target"
        assert detail["hint"]
        # target 分支不再归因「暂存被其他会话覆写」
        assert "暂存" not in detail["message"]
        assert "allow_cross_issue" in detail["message"]
        assert calls == []
    finally:
        app.dependency_overrides.clear()


def test_anchor_reason_keeps_original_wording(monkeypatch):
    """补实测用例：本单回填正文（目标=任务）但正文锚点是他单 → anchor 409。"""
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.patch(f"/api/git-repo/o/hello/issues/{TASK}",
                            json={"body": "本文引用 Issue #2225 作为断言来源"})
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["reason"] == "anchor"
        assert "暂存文件被其他会话覆写" in detail["message"]
        assert "allow_cross_issue" in detail["hint"]
        assert calls == []
    finally:
        app.dependency_overrides.clear()


def test_title_reason_and_related_reason(monkeypatch):
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post("/api/git-repo/o/hello/pulls",
                           json={"title": "feat: #2085 wrong", "head": "h", "base": "b",
                                 "body": ""})
        assert resp.status_code == 409
        assert resp.json()["detail"]["reason"] == "title"
        assert "暂存" in resp.json()["detail"]["message"]

        resp = client.post("/api/git-repo/o/hello/pulls",
                           json={"title": "feat: #4446 ok", "head": "h", "base": "b",
                                 "body": "", "related_issue_nums": [2085]})
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["reason"] == "related"
        assert "其他会话" in detail["message"]
        assert "allow_cross_issue" in detail["message"]
    finally:
        app.dependency_overrides.clear()


# ---------- 带开关：收敛条件 ----------

def test_flag_true_with_existing_target_allows_and_audits(monkeypatch):
    conn = _audit_db(monkeypatch)
    spy = _LogSpy()
    monkeypatch.setattr(release_guard, "log", spy)
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "子单取证结论", "allow_cross_issue": True})
        assert resp.status_code == 200, resp.text
        assert calls, "放行后必须真的写上游"
        rows = _rows(conn)
        assert len(rows) == 1
        session_key, task_issue, target_issue, operation, repo_key = rows[0]
        assert (session_key, task_issue, target_issue, repo_key) == (
            "t_4446", str(TASK), str(CHILD), "gitcode:o/hello")
        assert "issues comment" in operation
        assert any("release guard cross-issue allow" in m for m in spy.messages)
    finally:
        app.dependency_overrides.clear()


def test_flag_true_but_target_missing_is_409(monkeypatch):
    """目标 Issue 不在本仓（探测 404）→ 不放行，文案说明不存在。"""
    _wire(monkeypatch)

    def _not_found(*a, **k):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Not Found"})

    monkeypatch.setattr(git_repo_api, "_vcs_req", _not_found)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _not_found)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "子单取证结论", "allow_cross_issue": True})
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["reason"] == "target"
        assert "在本仓不存在" in detail["message"]
    finally:
        app.dependency_overrides.clear()


def test_flag_true_but_probe_failure_is_fail_closed(monkeypatch):
    _wire(monkeypatch)

    def _boom(*a, **k):
        raise RuntimeError("upstream 502")

    monkeypatch.setattr(git_repo_api, "_vcs_req", _boom)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _boom)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "子单取证结论", "allow_cross_issue": True})
        assert resp.status_code == 409
        assert "fail-closed" in resp.json()["detail"]["message"]
    finally:
        app.dependency_overrides.clear()


def test_flag_true_with_foreign_scope_is_cross_repo_denied(monkeypatch):
    """token 的会话作用域不是本仓 → 跨仓语义（Issue #4844 起独立错误码 403）。

    #4446 时该场景统一 409 `ISSUE_ASSERT_MISMATCH`，与跨单一致性冲突不可区分；
    #4844 把「未授权跨仓」拆成 403 `CROSS_REPO_DENIED`（`reason=cross_repo`），
    文案仍写明会话作用域，便于调用方定位。
    """
    _wire(monkeypatch)
    client = _client(_user(repo_key="gitcode:o/other"))
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "子单取证结论", "allow_cross_issue": True})
        assert resp.status_code == 403
        detail = resp.json()["detail"]
        assert detail["error_code"] == "CROSS_REPO_DENIED"
        assert detail["reason"] == "cross_repo"
        assert "仓库作用域" in detail["message"]
    finally:
        app.dependency_overrides.clear()


def test_flag_true_on_own_issue_allows_anchor_backfill(monkeypatch):
    """实测回归：本单元数据回填带正文（含他单锚点）→ 开关放行，不做存在性探测。"""
    conn = _audit_db(monkeypatch)
    calls = _wire(monkeypatch)
    probed = []

    def _spy_exists(*a, **k):
        probed.append(a)
        return True

    monkeypatch.setattr(git_repo_api, "_release_guard_issue_exists", _spy_exists)
    client = _client()
    try:
        resp = client.patch(f"/api/git-repo/o/hello/issues/{TASK}",
                            json={"body": "本文引用 Issue #2225 作为断言来源",
                                  "allow_cross_issue": True})
        assert resp.status_code == 200, resp.text
        assert calls
        assert probed == [], "目标即当前任务时不应触发存在性探测"
        assert _rows(conn) == [], "非跨单写入不落审计（审计只记跨单放行）"
    finally:
        app.dependency_overrides.clear()


def test_audit_write_failure_does_not_block_write(monkeypatch):
    spy = _LogSpy()
    monkeypatch.setattr(release_guard, "log", spy)
    _wire(monkeypatch)

    def _broken():
        raise RuntimeError("audit table missing")

    monkeypatch.setattr(release_guard, "_audit_db_target", _broken)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "子单取证结论", "allow_cross_issue": True})
        assert resp.status_code == 200, resp.text
        assert any("audit write failed" in m for m in spy.messages)
        assert any("cross-issue allow" in m for m in spy.messages)
    finally:
        app.dependency_overrides.clear()


def test_pull_create_flag_is_wired(monkeypatch):
    """pulls create 无「目标 Issue」维度：开关即本请求显式不校验（title/related 全放行）。"""
    conn = _audit_db(monkeypatch)
    _wire(monkeypatch)
    client = _client()
    try:
        body = {"title": "feat: #4446 impl", "head": "h", "base": "b",
                "body": "实现 Issue #4446", "related_issue_nums": [CHILD]}
        resp = client.post("/api/git-repo/o/hello/pulls", json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["reason"] == "related"

        resp = client.post("/api/git-repo/o/hello/pulls",
                           json={**body, "allow_cross_issue": True})
        assert resp.status_code == 200, resp.text
    finally:
        app.dependency_overrides.clear()
    assert _rows(conn) == []


# ---------- authorize_cross_issue 单元语义 ----------

def test_authorize_allows_when_target_is_task_itself():
    allow, msg, reason = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=TASK, issue_exists=None)
    assert allow, msg
    assert reason == ""


def test_authorize_fail_open_without_task_issue():
    for task in (None, 0, "#0"):
        allow, _, _ = release_guard.authorize_cross_issue(
            task_issue=task, target_issue=CHILD, issue_exists=None)
        assert allow


def test_authorize_requires_probe_and_existence():
    allow, msg, reason = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=CHILD, issue_exists=None)
    assert not allow and reason == "target" and "探测通道" in msg

    allow, msg, _ = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=CHILD, issue_exists=lambda n: False)
    assert not allow and "在本仓不存在" in msg

    allow, msg, _ = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=CHILD, issue_exists=lambda n: True)
    assert allow, msg


def test_check_with_reason_returns_three_tuple_and_legacy_two_tuple():
    two = release_guard.check_issue_consistency(
        task_issue=TASK, target_issue=CHILD, body="正文", operation="issues update")
    assert len(two) == 2 and two[0] is False
    three = release_guard.check_issue_consistency(
        task_issue=TASK, target_issue=CHILD, body="正文", operation="issues update",
        with_reason=True)
    assert three[0] is False and three[2] == "target"


def test_reason_hints_cover_all_branches():
    for reason in ("target", "anchor", "title", "related"):
        assert release_guard.reason_hint(reason)
    assert release_guard.reason_hint("nonsense") == ""


def test_409_detail_always_carries_reason_and_hint(monkeypatch):
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/hello/issues/{CHILD}/comments",
                           json={"body": "x"})
        detail = resp.json()["detail"]
        assert {"code", "error_code", "message", "reason", "hint"} <= set(detail)
    finally:
        app.dependency_overrides.clear()


class TestMissingColumnClassification:
    """`_is_missing_column` 的三条分支：只有「真缺列」才允许回退旧列插入。"""

    def test_message_containing_1054_but_not_missing_column_is_false(self):
        # 行号/ID 里出现 1054 不能被当成缺列信号（旧实现裸子串匹配会误判）
        exc = Exception("row 1054 failed: duplicate entry for key")
        assert release_guard._is_missing_column(exc) is False

    def test_structured_errorcode_1054_is_true(self):
        exc = Exception(1054, "Unknown column 'x' in 'field list'")
        assert release_guard._is_missing_column(exc) is True

    def test_unknown_error_is_false(self):
        assert release_guard._is_missing_column(Exception("connection reset")) is False
        assert release_guard._is_missing_column(Exception("no such column: y")) is True
