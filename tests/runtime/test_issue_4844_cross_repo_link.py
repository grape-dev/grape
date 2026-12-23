"""Issue #4844：跨仓归并/转交时在目标仓既有 Issue 留痕（受控跨仓入口）。

覆盖五件事：
1. 契约可达：`CommentBody` / `IssueCreateBody` 带 `cross_link` / `source_repo` /
   `source_issue`（默认关闭）；
2. 跨仓拒绝语义细分：源仓会话写目标仓 Issue，未走受控入口 → 403
   `CROSS_REPO_DENIED`（`reason=cross_repo`），与跨单一致性冲突的 409
   `ISSUE_ASSERT_MISMATCH` 区分；
3. 受控放行：`cross_link=true` 时服务端按会话 token 的 repo_key 派生来源仓，在目标仓
   探测目标 Issue 存在性（fail-closed），放行并回填来源链接 `owner/repo#N`；
4. 防伪造：客户端声明的 `source_repo` / `source_issue` 与会话不一致 → 403；
5. 审计：放行落 `source_repo_key` / `target_repo_key`，存量库缺列时退回旧列写入。
"""
import sqlite3
import threading

from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as git_repo_api
from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.migrations.release_guard_audit_table import _DDL, _INDEXES
from src.domains.runtime.vcs import release_guard

SRC_REPO = "gitcode:o/src"
TASK = 12042
DST_CHILD = 465


def _user(**kw):
    base = {"id": 1, "username": "bot", "auth_type": "session_token",
            "agent_type": "coding", "session_key": "t_4844", "repo_key": SRC_REPO}
    base.update(kw)
    return base


def _wire(monkeypatch, task_issue=TASK):
    calls = []

    def _fake_vcs_req(*a, **k):
        calls.append((a, k))
        return {"id": 9001, "body": "ok"}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_vcs_req)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    if task_issue is not None:
        monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda user: task_issue)
    return calls


def _sent_body(calls):
    """上游写入请求的正文（探测 GET 无正文，跳过；写入 payload 在位置参数里）。"""
    for a, k in calls:
        for item in a:
            if isinstance(item, dict) and "body" in item:
                return item["body"]
    return ""


def _client(user=None):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: (user or _user())
    return TestClient(app)


def _audit_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(_DDL)
    for idx in _INDEXES:
        conn.execute(idx)
    conn.commit()
    lock = threading.RLock()
    monkeypatch.setattr(release_guard, "_audit_db_target",
                        lambda: (conn, lock, "grape_t_release_guard_cross_issue_audit"))
    return conn


def _rows(conn):
    return conn.execute(
        "SELECT task_issue, target_issue, repo_key, source_repo_key, target_repo_key "
        "FROM grape_t_release_guard_cross_issue_audit").fetchall()


# ---------- 契约字段 ----------

def test_request_models_expose_cross_repo_fields():
    from src.api.git_repo_api import CommentBody, IssueCreateBody

    for model in (CommentBody, IssueCreateBody):
        for name in ("cross_link", "source_repo", "source_issue"):
            field = model.model_fields.get(name)
            assert field is not None, f"{model.__name__} 缺少 {name}"
        assert model.model_fields["cross_link"].default is False
        assert model.model_fields["source_repo"].default == ""
        assert model.model_fields["source_issue"].default == ""
    # 既有本仓开关仍在（不破坏 #4446 契约）
    assert CommentBody.model_fields["allow_cross_issue"].default is False


# ---------- 未走受控入口：403 独立错误码 ----------

def test_cross_repo_comment_without_entry_is_403_cross_repo_denied(monkeypatch):
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "归并来源与回归证据"})
        assert resp.status_code == 403, resp.text
        detail = resp.json()["detail"]
        assert detail["error_code"] == "CROSS_REPO_DENIED"
        assert detail["reason"] == "cross_repo"
        assert detail["hint"]
        assert calls == [], "未授权跨仓不得触达上游写入"
    finally:
        app.dependency_overrides.clear()


def test_cross_repo_allow_cross_issue_alone_is_not_enough(monkeypatch):
    """allow_cross_issue 只覆盖同仓跨单：跨仓仍然 403（语义细分而非静默放行）。"""
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "allow_cross_issue": True})
        assert resp.status_code == 403
        assert resp.json()["detail"]["error_code"] == "CROSS_REPO_DENIED"
    finally:
        app.dependency_overrides.clear()


def test_cross_repo_same_number_other_repo_is_still_cross_repo(monkeypatch):
    """不同仓库的同号 Issue 是两张单：不能被 target==task 的早退放行。"""
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{TASK}/comments",
                           json={"body": "x"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["error_code"] == "CROSS_REPO_DENIED"
    finally:
        app.dependency_overrides.clear()


# ---------- 受控放行 ----------

def test_cross_link_allows_builds_source_link_and_audits(monkeypatch):
    conn = _audit_db(monkeypatch)
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "归并来源与回归证据", "cross_link": True})
        assert resp.status_code == 200, resp.text
        assert calls, "放行后必须真的写上游"
        sent = _sent_body(calls)
        assert "`o/src#12042`" in sent, sent
        assert "归并来源与回归证据" in sent
        row = _rows(conn)
        assert len(row) == 1
        task_issue, target_issue, repo_key, src_key, dst_key = row[0]
        assert (task_issue, target_issue) == (str(TASK), str(DST_CHILD))
        assert src_key == SRC_REPO
        assert dst_key == "gitcode:o/dst"
        assert repo_key == "gitcode:o/dst"
    finally:
        app.dependency_overrides.clear()


def test_cross_link_is_idempotent_for_source_marker(monkeypatch):
    _audit_db(monkeypatch)
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "已含来源 `o/src#12042` 的留痕", "cross_link": True})
        assert resp.status_code == 200, resp.text
        sent = _sent_body(calls)
        assert sent.count("`o/src#12042`") == 1
    finally:
        app.dependency_overrides.clear()


def test_explicit_source_repo_and_issue_are_accepted_when_matching(monkeypatch):
    _audit_db(monkeypatch)
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "留痕", "source_repo": "o/src",
                                 "source_issue": "#12042"})
        assert resp.status_code == 200, resp.text
        assert calls
    finally:
        app.dependency_overrides.clear()


def test_create_issue_with_cross_link_backfills_source_link(monkeypatch):
    conn = _audit_db(monkeypatch)
    calls = _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post("/api/git-repo/o/dst/issues",
                           json={"title": "归并目标单", "body": "承接来源",
                                 "cross_link": True})
        assert resp.status_code == 200, resp.text
        assert calls
        sent = _sent_body(calls)
        assert "`o/src#12042`" in sent
        assert "<!-- grape-auto-comment -->" in sent
        assert _rows(conn) == [], "建单无目标号，不落跨单审计"
    finally:
        app.dependency_overrides.clear()


def test_create_issue_cross_repo_without_entry_keeps_legacy_behavior(monkeypatch):
    """建单（无目标号）不在本次收紧范围：保持既有可建，不注入来源链接。"""
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post("/api/git-repo/o/dst/issues",
                           json={"title": "新单", "body": "正文"})
        assert resp.status_code == 200, resp.text
    finally:
        app.dependency_overrides.clear()


# ---------- 防伪造 ----------

def test_source_repo_mismatch_is_403(monkeypatch):
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "source_repo": "o/other",
                                 "source_issue": str(TASK)})
        assert resp.status_code == 403
        detail = resp.json()["detail"]
        assert detail["error_code"] == "CROSS_REPO_DENIED"
        assert "source_repo_mismatch" in detail["message"]
    finally:
        app.dependency_overrides.clear()


def test_source_issue_mismatch_is_403(monkeypatch):
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "source_repo": "o/src",
                                 "source_issue": "999"})
        assert resp.status_code == 403
        assert "source_issue_mismatch" in resp.json()["detail"]["message"]
    finally:
        app.dependency_overrides.clear()


# ---------- 服务端无任务 Issue：客户端声明不能充当已核验来源 ----------

def _no_task_issue(monkeypatch):
    """会话存在但服务端解析不到任务 Issue（chat / 无任务上下文 / 伪 Issue id）。"""
    calls = _wire(monkeypatch)
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda user: None)
    return calls


def test_declared_source_without_server_task_issue_is_403_and_no_write(monkeypatch):
    """服务端解析不到任务号时，客户端自称 source_issue 不得被当作已核验来源。"""
    calls = _no_task_issue(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "伪造归并留痕", "source_repo": "o/src",
                                 "source_issue": "99999"})
        assert resp.status_code == 403, resp.text
        detail = resp.json()["detail"]
        assert detail["error_code"] == "CROSS_REPO_DENIED"
        assert "source_issue_unknown" in detail["message"]
        assert calls == [], "未核验来源不得触达上游写入（探测/写入）"
    finally:
        app.dependency_overrides.clear()


def test_chat_session_declared_source_without_task_issue_is_403(monkeypatch):
    """chat 会话 resolve 恒为 None：声明的跨仓来源同样不可采信。"""
    calls = _no_task_issue(monkeypatch)
    client = _client(_user(agent_type="chat"))
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "source_repo": "o/src", "source_issue": "99999"})
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["error_code"] == "CROSS_REPO_DENIED"
        assert calls == []
    finally:
        app.dependency_overrides.clear()


def test_cross_link_without_server_task_issue_is_403(monkeypatch):
    """cross_link 需服务端派生任务号；无任务号时无法产出可追溯来源 → fail-closed。"""
    calls = _no_task_issue(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "cross_link": True})
        assert resp.status_code == 403, resp.text
        assert "source_issue_unknown" in resp.json()["detail"]["message"]
        assert calls == []
    finally:
        app.dependency_overrides.clear()


def test_declared_source_without_task_issue_does_not_inject_on_create(monkeypatch):
    """建单无目标号：服务端无任务号时不回填来源块（不给伪造留痕的落点）。"""
    calls = _no_task_issue(monkeypatch)
    client = _client()
    try:
        resp = client.post("/api/git-repo/o/dst/issues",
                           json={"title": "归并目标单", "body": "正文",
                                 "source_repo": "o/src", "source_issue": "99999"})
        assert resp.status_code == 403, resp.text
        assert calls == []
    finally:
        app.dependency_overrides.clear()


def test_cross_repo_ctx_without_task_issue_is_not_granted():
    """单元语义：task_issue=None 时 grant 必为 False，且不回传客户端声明号。"""
    ctx = git_repo_api._release_guard_cross_repo(
        _user(), owner="o", repo="dst", provider="gitcode",
        source_repo="o/src", source_issue="99999", cross_link=False, task_issue=None)
    assert ctx["state"] == "cross_repo"
    assert ctx["granted"] is False
    assert ctx["reason"] == "source_issue_unknown"
    assert ctx["source_issue"] is None
    # 无声明 + 无任务号：同一 fail-closed 结论（不回显任何来源号）
    ctx = git_repo_api._release_guard_cross_repo(
        _user(), owner="o", repo="dst", provider="gitcode", task_issue=None)
    assert ctx["granted"] is False and ctx["source_issue"] is None


def test_target_missing_in_target_repo_is_fail_closed_409(monkeypatch):
    _wire(monkeypatch)

    def _not_found(*a, **k):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Not Found"})

    monkeypatch.setattr(git_repo_api, "_vcs_req", _not_found)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _not_found)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "cross_link": True})
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert detail["error_code"] == "ISSUE_ASSERT_MISMATCH"
        assert "目标仓不存在" in detail["message"]
    finally:
        app.dependency_overrides.clear()


def test_probe_failure_is_fail_closed(monkeypatch):
    _wire(monkeypatch)

    def _boom(*a, **k):
        raise RuntimeError("upstream 502")

    monkeypatch.setattr(git_repo_api, "_vcs_req", _boom)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _boom)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "cross_link": True})
        assert resp.status_code == 409
        assert "fail-closed" in resp.json()["detail"]["message"]
    finally:
        app.dependency_overrides.clear()


# ---------- 本仓既有语义不变 ----------

def test_same_repo_cross_issue_flag_still_allows_and_does_not_inject(monkeypatch):
    _audit_db(monkeypatch)
    calls = _wire(monkeypatch)
    client = _client(_user(repo_key="gitcode:o/dst"))
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "子单取证", "allow_cross_issue": True})
        assert resp.status_code == 200, resp.text
        sent = _sent_body(calls)
        assert sent == "子单取证", "同仓跨单不应注入跨仓来源块"
    finally:
        app.dependency_overrides.clear()


def test_scope_state_three_way():
    same, key = git_repo_api._release_guard_scope_state(_user(repo_key="gitcode:o/dst"),
                                                        "o", "dst", "gitcode")
    assert (same, key) == ("same_repo", "gitcode:o/dst")
    cross, key = git_repo_api._release_guard_scope_state(_user(), "o", "dst", "gitcode")
    assert (cross, key) == ("cross_repo", SRC_REPO)
    na, _ = git_repo_api._release_guard_scope_state(_user(auth_type="jwt"), "o", "dst", "gitcode")
    assert na == "not_applicable"
    # 兼容布尔入口语义不变
    assert git_repo_api._release_guard_scope_ok(_user(repo_key="gitcode:o/dst"), "o", "dst", "gitcode") is True
    assert git_repo_api._release_guard_scope_ok(_user(), "o", "dst", "gitcode") is False
    assert git_repo_api._release_guard_scope_ok(_user(auth_type="jwt"), "o", "dst", "gitcode") is None


# ---------- authorize_cross_issue 单元语义 ----------

def test_authorize_cross_repo_requires_grant_and_pattern():
    # 未授权跨仓：独立因由
    allow, msg, reason = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=DST_CHILD, scope_ok=False,
        issue_exists=lambda n: True)
    assert not allow and reason == "cross_repo"
    assert "会话作用域" in msg

    # 授权成立：同号不同仓也要探测（不是同单）
    probed = []

    def _probe(n):
        probed.append(n)
        return True

    allow, msg, reason = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=TASK, scope_ok=False, issue_exists=_probe,
        cross_repo={"granted": True, "source_repo_key": SRC_REPO,
                    "target_repo_key": "gitcode:o/dst"},
        source_repo_key=SRC_REPO, target_repo_key="gitcode:o/dst")
    assert allow, msg
    assert probed == [TASK]

    # 授权成立但目标不存在 → fail-closed（一致性冲突语义）
    allow, msg, reason = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=DST_CHILD, scope_ok=False,
        issue_exists=lambda n: False,
        cross_repo={"granted": True, "source_repo_key": SRC_REPO,
                    "target_repo_key": "gitcode:o/dst"},
        source_repo_key=SRC_REPO, target_repo_key="gitcode:o/dst")
    assert not allow and reason == "target"
    assert "目标仓不存在" in msg


def test_authorize_cross_repo_without_source_identity_is_fail_closed():
    allow, msg, reason = release_guard.authorize_cross_issue(
        task_issue=TASK, target_issue=DST_CHILD, scope_ok=False,
        issue_exists=lambda n: True,
        cross_repo={"granted": True, "source_repo_key": "", "target_repo_key": "gitcode:o/dst"})
    assert not allow and reason == "cross_repo"
    assert "来源仓身份" in msg


def test_reason_hint_covers_cross_repo():
    assert release_guard.reason_hint("cross_repo")
    assert release_guard.REASON_CROSS_REPO == "cross_repo"


# ---------- 审计列迁移 ----------

def test_audit_legacy_table_falls_back_to_legacy_columns(monkeypatch):
    """存量库未迁移（缺新列）时放行不被阻断：退回旧列插入并留 WARNING。"""
    legacy_ddl = (
        "CREATE TABLE grape_t_release_guard_cross_issue_audit ("
        "id VARCHAR(64) PRIMARY KEY, session_key VARCHAR(255) DEFAULT '',"
        "task_issue VARCHAR(32) DEFAULT '', target_issue VARCHAR(32) DEFAULT '',"
        "operation VARCHAR(128) DEFAULT '', repo_key VARCHAR(255) DEFAULT '',"
        "created_at VARCHAR(32) DEFAULT '')"
    )
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(legacy_ddl)
    conn.commit()
    monkeypatch.setattr(release_guard, "_audit_db_target",
                        lambda: (conn, threading.RLock(),
                                 "grape_t_release_guard_cross_issue_audit"))
    _wire(monkeypatch)
    client = _client()
    try:
        resp = client.post(f"/api/git-repo/o/dst/issues/{DST_CHILD}/comments",
                           json={"body": "x", "cross_link": True})
        assert resp.status_code == 200, resp.text
        rows = conn.execute(
            "SELECT task_issue, target_issue FROM grape_t_release_guard_cross_issue_audit").fetchall()
        assert len(rows) == 1
    finally:
        app.dependency_overrides.clear()


def test_migration_adds_cross_repo_columns_idempotently(monkeypatch):
    from src.domains.runtime.migrations import release_guard_cross_repo_columns as mig

    conn = sqlite3.connect(":memory:")
    # 先放一张「旧表」（缺新列），迁移需补列
    conn.execute(
        "CREATE TABLE grape_t_release_guard_cross_issue_audit ("
        "id VARCHAR(64) PRIMARY KEY, session_key VARCHAR(255) DEFAULT '',"
        "task_issue VARCHAR(32) DEFAULT '', target_issue VARCHAR(32) DEFAULT '',"
        "operation VARCHAR(128) DEFAULT '', repo_key VARCHAR(255) DEFAULT '',"
        "created_at VARCHAR(32) DEFAULT '')")
    conn.commit()
    mig.add_cross_repo_columns(conn=conn)
    mig.add_cross_repo_columns(conn=conn)  # 幂等
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(grape_t_release_guard_cross_issue_audit)").fetchall()}
    assert {"source_repo_key", "target_repo_key"} <= cols
    mig.verify_cross_repo_columns(conn=conn)
    assert mig.MIGRATION["version"] == "202612070003"
    assert mig.MIGRATION["domains"] == ("runtime",)


def test_migration_creates_table_when_absent():
    from src.domains.runtime.migrations import release_guard_cross_repo_columns as mig

    conn = sqlite3.connect(":memory:")
    mig.add_cross_repo_columns(conn=conn)
    mig.verify_cross_repo_columns(conn=conn)
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(grape_t_release_guard_cross_issue_audit)").fetchall()}
    assert {"repo_key", "source_repo_key", "target_repo_key", "created_at"} <= cols
