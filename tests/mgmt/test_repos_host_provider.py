"""托管仓库平台路由修复回归测试（docs/weekly-08/host-repo-provider-routing-fix-design.md）。

背景：host_repo 的 provider 判定原按「登录平台 login_provider」短路，导致 GitHub 仓库被当 GitCode 托管
（gitcode.com/.../hooks 401 或 404）。本文件覆盖：显式 provider、仓库来源提示(前缀/managed)、
github 无 token 直接 400、404/401 文案区分、login_provider 不再短路。
"""

import os

import sys

from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

sys.path.insert(0, ROOT)

os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")

from fastapi.testclient import TestClient

from src.api.main import app

from src.api.deps import require_no_session_token

from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_HEADERS_GH = {}

_HEADERS_GC = {}

def _cleanup():
    with db_lock:
        c = db.cursor()
        for t in ("managed_repos",):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE '%testhost%' OR full_name LIKE '%testhost%'")
            except Exception:
                pass
        db.commit()

def setup_module():
    global _HEADERS_GH, _HEADERS_GC
    try:
        from src.api import db_setup
        db_setup.init_database()
    except Exception:
        pass
    _cleanup()
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 2, "username": "Jason7602", "login_provider": "gitcode"}
    _HEADERS_GH = {"Authorization": "Bearer fake-jwt"}

def teardown_module():
    app.dependency_overrides.clear()
    _cleanup()

def _records():
    return {"gh": 0, "gc": 0}

def _patch_base(mp, rec):
    mp.setattr("src.domains.mgmt.user.db.get_webhook_url",
               lambda: "https://grape.topxtopx.com/webhook/gitcode")
    mp.setattr("src.api.session_store.ensure_default_agent_sessions", lambda *a, **k: None)
    # D85 迁移注记：host_repo 身份探测（S62/D42 适配器端口后）也走 with_oauth_token
    # ——mock 必须执行 fn(token)（对齐 issue455 写法），返回 None 会让身份探测 502
    mp.setattr("src.domains.mgmt.routes.repos.with_oauth_token",
               lambda user, provider, fn, *a, **k: fn("gh_tok" if provider == "github" else "gc_tok"))
    mp.setattr("src.domains.mgmt.user.db.get_global_github_bot_token", lambda: "")
    mp.setattr("src.domains.mgmt.user.db.get_global_github_bot_username", lambda: "")
    def f_gh(*a, **k):
        rec["gh"] += 1
        return 101
    def f_gc(*a, **k):
        rec["gc"] += 1
        return 202
    mp.setattr("src.domains.mgmt.user.repo_manager.setup_github_webhook", f_gh)
    mp.setattr("src.domains.mgmt.routes.repos.setup_webhook", f_gc)
    mp.setattr("src.domains.mgmt.routes.repos.find_existing_webhook", lambda *a, **k: None)
    # Issue #7632 无主仓认领闸门：本文件测的是 provider 路由与错误码分层，认领资格另有
    # tests/mgmt/test_issue_7632_claim_gate.py 专项。这里给出「上游 maintainer」等价前提，
    # 否则探测会打到真实上游（测试环境无凭据）→ 403 把 HT01/02/03/05/06/07 全部改写成认领失败。
    mp.setattr("src.domains.mgmt.routes.repos._claim_allowed", lambda user, rk: True)
    _mock_user_login(mp)


def test_HT01_explicit_provider_github_only_hits_github(monkeypatch):
    rec = _records()
    _patch_base(monkeypatch, rec)
    _mock_user_tokens(monkeypatch, "gh_tok", "")
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": "Jason7602/testhost"}, headers=_HEADERS_GH)
    assert r.status_code == 200, r.text
    assert rec["gh"] == 1 and rec["gc"] == 0

def test_HT02_full_name_github_prefix_routes_github_not_gitcode(monkeypatch):
    rec = _records()
    _patch_base(monkeypatch, rec)
    _mock_user_tokens(monkeypatch, "gh_tok", "gc_tok")
    r = client.post("/api/repos/host",
                    json={"full_name": "github:Jason7602/testhost"}, headers=_HEADERS_GH)
    assert r.status_code == 200, r.text
    assert rec["gh"] == 1 and rec["gc"] == 0, "github: 前缀必须定向 GitHub，不得打 GitCode"

def test_HT03_managed_github_prefix_routes_github(monkeypatch):
    rec = _records()
    _patch_base(monkeypatch, rec)
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key='github:Jason7602/testhost'")
        db.cursor().execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES ('github:Jason7602/testhost','Jason7602','testhost','Jason7602/testhost')")
        db.commit()
    _mock_user_tokens(monkeypatch, "gh_tok", "gc_tok")
    try:
        r = client.post("/api/repos/host",
                        json={"full_name": "Jason7602/testhost"}, headers=_HEADERS_GH)
        assert r.status_code == 200, r.text
        assert rec["gh"] == 1 and rec["gc"] == 0
    finally:
        _cleanup()

def test_HT04_github_no_token_400_not_gitcode(monkeypatch):
    rec = _records()
    _patch_base(monkeypatch, rec)
    # Issue #7632 CS8-02：认领闸门必须排在凭据诊断之后——这里把闸门换成「记录调用」，
    # 断言它在无凭据的请求里根本没被调用，否则 400 TOKEN_MISSING 会被改写成 403 认领失败。
    claim_calls = []
    monkeypatch.setattr("src.domains.mgmt.routes.repos._claim_allowed",
                        lambda u, rk: claim_calls.append(rk) or True)
    _mock_user_tokens(monkeypatch, "", "")
    # A14：失败默认回旧形 200（兼容既有调用方）；要验状态码分层，显式要 fail-closed
    # ——与 Web 控制台一致（它在 _makeHeaders 统一带 X-Grape-Error-Contract: strict）。
    r = client.post("/api/repos/host?provider=github&strict_error_body=1",
                    json={"full_name": "Jason7602/testhost"}, headers=_HEADERS_GH)
    assert r.status_code == 400
    # Issue #3427：无凭据升级为分层错误码 TOKEN_MISSING（可行动文案指向显式绑定接口）
    assert r.json()["detail"].get("error_code") == "TOKEN_MISSING"
    assert "未检测到任何可用凭据" in r.json()["detail"]["message"]
    assert not claim_calls, "凭据诊断先于认领闸门（否则用户看到的是『没有权限』而不是『去绑凭据』）"
    assert rec["gh"] == 0 and rec["gc"] == 0, "github 无 token 不得回退 gitcode"

def test_HT05_gitcode_404_message(monkeypatch):
    rec = _records()
    _patch_base(monkeypatch, rec)
    monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token", lambda *a, **k: {"login": "Jason7602"})
    def f_gc(*a, **k):
        rec["gc"] += 1
        raise RuntimeError("GitCode API POST .../hooks failed (404): Project not found:Jason7602/testhost")
    # D85 迁移：host 流走 _prov.setup_webhook → repo_manager.setup_webhook（存量委托），
    # mock repos.setup_webhook 不再被调用——目标改网络缝 repo_manager 层
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.setup_webhook", f_gc)
    _mock_user_tokens(monkeypatch, "", "gc_tok")
    r = client.post("/api/repos/host?provider=gitcode&strict_error_body=1",
                    json={"full_name": "Jason7602/testhost"}, headers=_HEADERS_GH)
    assert r.status_code == 502
    assert "不存在于 GitCode" in r.json()["detail"]["message"] or "Project not found" in r.json()["detail"]["message"]

def test_HT06_login_provider_gitcode_but_github_repo_goes_github(monkeypatch):
    """用户 GitCode 登录 + github: 仓库 → 不得再被 login_provider 短路到 gitcode。"""
    rec = _records()
    _patch_base(monkeypatch, rec)
    _mock_user_tokens(monkeypatch, "gh_tok", "gc_tok")
    r = client.post("/api/repos/host",
                    json={"full_name": "github:Jason7602/testhost"}, headers=_HEADERS_GH)
    assert r.status_code == 200, r.text
    assert rec["gh"] == 1 and rec["gc"] == 0

def test_HT07_gitcode_token_401_message(monkeypatch):
    rec = _records()
    _patch_base(monkeypatch, rec)
    monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token", lambda *a, **k: {"login": "Jason7602"})
    def f_gc(*a, **k):
        raise RuntimeError("GitCode API POST .../hooks failed (401): Bad credentials")
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.setup_webhook", f_gc)  # D85: 同 HT05, 委托层网络缝
    _mock_user_tokens(monkeypatch, "", "gc_tok")
    # A14：失败默认回旧形 200；要验 502 分层必须显式 fail-closed（Web 控制台即如此）。
    r = client.post("/api/repos/host?provider=gitcode&strict_error_body=1",
                    json={"full_name": "Jason7602/testhost"}, headers=_HEADERS_GH)
    assert r.status_code == 502
    assert "登录已失效" in r.json()["detail"]["message"] or "GitCode" in r.json()["detail"]["message"]

def _mock_user_login(mp, login="Jason7602"):
    """D85 迁移：身份探测已迁适配器端口（S62/D42）——
    GitCodeProvider/GitHubProvider.get_user_login 分别委托
    repo_manager.get_user_gitcode_login / get_user_github_login（真实网络）。
    mock 网络缝（对齐"mock 底层网络函数、端口与子类分派保持真实"口径）。"""
    mp.setattr("src.domains.mgmt.user.repo_manager.get_user_gitcode_login", lambda token: login)
    mp.setattr("src.domains.mgmt.user.repo_manager.get_user_github_login", lambda token: login)

def _mock_user_tokens(mp, gh_tok, gc_tok):
    """D85 迁移：旧双符号 get_user_github_token_with_refresh/get_user_token_with_refresh
    已统一为 deps.get_user_token_for（provider 无关，S57/D30）。按 provider 分发，
    双点位（repos 模块级绑定 + deps 源）同时 patch。"""
    def _f(username, user_id=0, provider="gitcode"):
        return gh_tok if provider == "github" else gc_tok
    mp.setattr("src.domains.mgmt.routes.repos.get_user_token_for", _f)
    mp.setattr("src.api.deps.get_user_token_for", _f)


def test_add_managed_repo_preserves_existing_org_on_empty_update():
    """仓库大厅重新托管不能清掉已有组织归属。"""
    from src.domains.mgmt.user.db import add_managed_repo

    key = "github:Jason7602/testhost-preserve"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (key,))
        db.commit()
    try:
        add_managed_repo(key, "Jason7602", "testhost-preserve", org_id="org-preserve")
        add_managed_repo(key, "Jason7602", "testhost-preserve", org_id="")
        with db_lock:
            row = db.cursor().execute(
                "SELECT COALESCE(org_id,'') FROM managed_repos WHERE repo_key=?",
                (key,),
            ).fetchone()
        assert row[0] == "org-preserve"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (key,))
            db.commit()


def test_host_repo_does_not_inherit_current_org_header(monkeypatch):
    """仓库大厅托管只写未归属；请求头的当前组织不能自动变成仓库归属。"""
    from src.domains.mgmt.user.org_db import add_org_member, create_org

    rec = _records()
    _patch_base(monkeypatch, rec)
    _mock_user_tokens(monkeypatch, "gh_tok", "gc_tok")
    from src.domains.mgmt.user import repo_manager as _rm

    def _fake_gh_req(method, url, token, *a, **kw):
        if method == "POST":
            return {"id": 101}
        if url.endswith("/user"):
            return {"login": "Jason7602"}
        if url.endswith("/hooks"):
            # Issue #7632：真实的 GET /hooks 在没有 hook 时返回 []；旧 fake 返回 dict
            # 属于非法响应，会把「空列表＝没有 hook」的正常场景测成查询失败。
            return []
        return {
            "full_name": "Jason7602/testhost",
            "owner": {"login": "Jason7602"},
            "permissions": {"admin": True},
        }

    monkeypatch.setattr(_rm, "_github_req", _fake_gh_req)
    org = create_org(name="host-scope-org", slug="host-scope-org", owner_id=2)
    assert org
    try:
        add_org_member(org["id"], 2, "owner")
    except Exception:
        pass
    try:
        r = client.post(
            "/api/repos/host?provider=github",
            json={"full_name": "Jason7602/testhost"},
            headers={**_HEADERS_GH, "X-Org-ID": org["id"]},
        )
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT COALESCE(org_id,'') FROM managed_repos "
                "WHERE repo_key='github:Jason7602/testhost'",
            ).fetchone()
        assert row and row[0] == "", "仓库大厅托管不得继承 X-Org-ID 组织上下文"
        body = r.json()
        assert body.get("org_id") == "" and body.get("org_attached") is False, \
            "托管响应必须显式暴露未归属语义"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM org_member WHERE org_id=?", (org["id"],))
            c.execute("DELETE FROM organization WHERE id=?", (org["id"],))
            c.execute(
                "DELETE FROM managed_repos WHERE repo_key='github:Jason7602/testhost'")
            db.commit()
