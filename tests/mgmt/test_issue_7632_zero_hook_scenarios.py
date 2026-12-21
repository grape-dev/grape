"""Issue #7632 复审场景：仓库当前没有任何 hook（GET /hooks → []）时，托管必须能建出第一条。

背景（2026-12-21 复审回归）：首版实现把「空 hooks 列表」当成「无法判定」抛
``WebhookLookupUncertain``，而空列表正是新建仓/首次托管/hook 被真删后修复的正常输入，
结果 ``host_repo`` 直接 502（base 基线是 200）。本文件是基线对拍用的场景级用例：
mock 只打在网络缝（``repo_manager._github_req``）上，托管路由与真实 finder 都跑真身。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

from src.api.deps import require_no_session_token  # noqa: E402
from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(app)
_HEADERS = {"Authorization": "Bearer fake-jwt"}
_OWNER = "owner-a"
_NAME = "testhost-zerohook-7632"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE full_name LIKE ?", (f"%{_NAME}%",))
        c.execute("DELETE FROM user_repos WHERE repo_key LIKE ?", (f"%{_NAME}%",))
        db.commit()


def setup_module():
    try:
        from src.api import db_setup
        db_setup.init_database()
    except Exception:
        pass
    _cleanup()
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 2, "username": "owner-a", "login_provider": "gitcode"}


def teardown_module():
    app.dependency_overrides.pop(require_no_session_token, None)
    _cleanup()


def _patch_common(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com/webhook/gitcode")
    # Issue #7632 越权收口：/host 对「无主仓」要求调用者是该仓上游 maintainer 以上，
    # 探测由 _probe_vcs_maintainer 决定。本文件的场景前提就是「调用者能在该仓建 hook」，
    # 即上游 admin/maintainer，故直接给出 pass（探测本身另有专项用例）。
    monkeypatch.setattr("src.domains.mgmt.routes.repos._probe_vcs_maintainer",
                        lambda *a, **k: {"state": "pass", "role": "admin", "reason": "",
                                         "provider_name": "", "exc": None})
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token",
                        lambda user, provider, fn, *a, **k: fn("gh_tok" if provider == "github" else "gc_tok"))
    monkeypatch.setattr("src.domains.mgmt.user.db.get_global_github_bot_token", lambda: "")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_global_github_bot_username", lambda: "")
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_user_github_login",
                        lambda token: _OWNER)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_user_gitcode_login",
                        lambda token: _OWNER)

    def _tok(username, user_id=0, provider="gitcode"):
        return "gh_tok" if provider == "github" else "gc_tok"

    monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for", _tok)
    monkeypatch.setattr("src.api.deps.get_user_token_for", _tok)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.setup_github_webhook",
                        lambda *a, **k: 101)


def _github_req_with_hooks(monkeypatch, hooks_payload, *, hooks_error=None):
    """只替换 GitHub 网络缝：repo/user 元数据正常，hooks 返回指定载荷。"""
    from src.domains.mgmt.user import repo_manager as rm

    def _fake(method, url, token, *a, **kw):
        if method == "POST":
            return {"id": 101}
        if url.endswith("/user"):
            return {"login": _OWNER}
        if url.endswith("/hooks"):
            if hooks_error is not None:
                raise RuntimeError(hooks_error)
            return hooks_payload
        return {"full_name": f"{_OWNER}/{_NAME}",
                "owner": {"login": _OWNER},
                "permissions": {"admin": True}}

    monkeypatch.setattr(rm, "_github_req", _fake)


def test_host_github_repo_with_zero_hooks_succeeds(monkeypatch):
    """仓库没有任何 hook（GitHub GET /hooks → []）：首次托管必须成功建 hook。"""
    _patch_common(monkeypatch)
    _github_req_with_hooks(monkeypatch, [])
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": f"{_OWNER}/{_NAME}"}, headers=_HEADERS)
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.cursor().execute(
            "SELECT webhook_id FROM managed_repos WHERE repo_key=?",
            (f"github:{_OWNER}/{_NAME}",)).fetchone()
    assert row and int(row[0]) == 101


def test_host_github_hooks_query_403_is_actionable_403(monkeypatch):
    """查 hooks 被 403：保留「缺管理员权限」的可操作文案与 403，不退化成 502 稍后重试。"""
    _patch_common(monkeypatch)
    _github_req_with_hooks(monkeypatch, None,
                           hooks_error="GitHub API GET /hooks failed (403): Forbidden")
    # 默认失败语义是兼容旧形 200（A14）；这里要验「可操作的 403」，显式开启 fail-closed。
    r = client.post("/api/repos/host?provider=github&strict_error_body=1",
                    json={"full_name": f"{_OWNER}/{_NAME}"}, headers=_HEADERS)
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert "管理员" in detail["message"] or "权限" in detail["message"]
