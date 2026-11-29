"""Issue #3589：仓库 bot 凭据失效可探测/可识别/可区分。

覆盖 Spec 验收：
- 失效记忆命中 → git-credential 4xx + BOT_TOKEN_INVALID（不再 200 + 死 token）
- 未命中 → 低频只读探测 + TTL 缓存 + 非 401 失败退避
- bot_token_status 三态 ok/invalid/unknown（git-credential 与 bot-token 查询端点）
- VCS 客户端写操作 401 → 写入失效记忆
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt import repo_bot_status as rbs
from src.kernel.session_manager import db, db_lock

_ORIG_VERIFY_LIVE = rbs._verify_token_live

UID = 35890
OWNER = "st3589"
REPO = "cred"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
TOKEN = "tok_issue3589"


def _seed(row_status: str = "", token: str = TOKEN):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, bot_token_status) "
            "VALUES (?,?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}", row_status),
        )
        c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type='bot'",
                  (REPO_KEY,))
        if token:
            c.execute(
                "INSERT OR REPLACE INTO grape_t_repo_credentials "
                "(id, repo_key, cred_type, value) VALUES (?,?,?,?)",
                (str(uuid.uuid4()), REPO_KEY, "bot", token),
            )
        db.commit()


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _stored_status() -> str:
    with db_lock:
        row = db.cursor().execute(
            "SELECT bot_token_status FROM managed_repos WHERE repo_key=? LIMIT 1",
            (REPO_KEY,)).fetchone()
    return (row[0] or "") if row else ""


@pytest.fixture(autouse=True)
def _repo_row():
    _cleanup()
    yield
    _cleanup()
    rbs.reset_probe_cache()


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "st3589_user", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s3589",
        "repo_key": REPO_KEY,
    }
    yield TestClient(app)
    app.dependency_overrides.clear()


def _get_cred(client):
    return client.get(f"/api/repos/{OWNER}/{REPO}/git-credential")


# ---------------------------------------------------------------------------
# 失效记忆命中：直接 4xx，不再返回死凭据
# ---------------------------------------------------------------------------

def test_invalid_memory_returns_4xx(client):
    _seed(row_status="invalid")
    r = _get_cred(client)
    assert r.status_code == 401, r.text
    d = r.json()["detail"]
    assert d["error_code"] == "BOT_TOKEN_INVALID"
    assert d["bot_token_status"] == "invalid"
    assert d["action"] == "rebind_required"
    assert "password" not in d
    assert TOKEN not in r.text


def test_legacy_expired_memory_normalized_to_invalid(client):
    _seed(row_status="expired")
    r = _get_cred(client)
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["bot_token_status"] == "invalid"


# ---------------------------------------------------------------------------
# 未命中记忆：主动探测 + 失效写入 + TTL 缓存 / 退避
# ---------------------------------------------------------------------------

def test_probe_401_marks_invalid_memory(client, monkeypatch):
    _seed(row_status="")
    rbs.reset_probe_cache()

    def _raise(provider, token):
        raise RuntimeError("GitCode API GET /user failed (401): unauthorized")

    monkeypatch.setattr(rbs, "_verify_token_live", _raise)
    r = _get_cred(client)
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["error_code"] == "BOT_TOKEN_INVALID"
    assert _stored_status() == "invalid"


def test_probe_ok_returns_200_and_caches(client, monkeypatch):
    _seed(row_status="")
    rbs.reset_probe_cache()
    calls = {"n": 0}

    def _ok(provider, token):
        calls["n"] += 1
        return {"login": "bot"}

    monkeypatch.setattr(rbs, "_verify_token_live", _ok)
    r1 = _get_cred(client)
    assert r1.status_code == 200, r1.text
    assert r1.json()["bot_token_status"] == "ok"
    assert r1.json()["password"] == TOKEN
    r2 = _get_cred(client)
    assert r2.status_code == 200
    assert calls["n"] == 1, "TTL 内应命中探测缓存，不重复探测"


def test_probe_non_401_backs_off_and_returns_unknown(client, monkeypatch):
    _seed(row_status="")
    rbs.reset_probe_cache()
    calls = {"n": 0}

    def _timeout(provider, token):
        calls["n"] += 1
        raise RuntimeError("connection timeout")

    monkeypatch.setattr(rbs, "_verify_token_live", _timeout)
    r1 = _get_cred(client)
    assert r1.status_code == 200, r1.text
    assert r1.json()["bot_token_status"] == "unknown"
    r2 = _get_cred(client)
    assert r2.status_code == 200
    assert calls["n"] == 1, "非 401 失败应短退避，不连续探测"
    assert _stored_status() == "", "网络类失败不得写入失效记忆"


# ---------------------------------------------------------------------------
# bot-token 查询端点三态
# ---------------------------------------------------------------------------

def test_bot_token_endpoint_status_tristate():
    # bot-token 查询端点属账户/平台管理面，仅接受 API Key（不接受 session token）
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "st3589_user", "auth_type": "api_key",
        "agent_type": "vod", "user_id": 0, "repo_key": REPO_KEY,
    }
    cli = TestClient(app)
    try:
        _seed(row_status="", token="")
        d = cli.get(f"/api/repos/bot-token/{OWNER}/{REPO}").json()
        assert d == {"has_bot_token": False, "bot_token_status": "unknown"}

        _seed(row_status="", token=TOKEN)
        d = cli.get(f"/api/repos/bot-token/{OWNER}/{REPO}").json()
        assert d == {"has_bot_token": True, "bot_token_status": "ok"}

        _seed(row_status="invalid", token=TOKEN)
        d = cli.get(f"/api/repos/bot-token/{OWNER}/{REPO}").json()
        assert d == {"has_bot_token": True, "bot_token_status": "invalid"}
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# VCS 客户端 401 统一拦截 → 失效记忆
# ---------------------------------------------------------------------------

def _stub_401(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setattr(
        VcsApiClient, "_do_request",
        staticmethod(lambda *a, **k: {"error": "HTTP 401", "status_code": 401}))


def test_vcs_client_bot_token_write_401_records_invalid(monkeypatch):
    _seed(row_status="")
    from src.domains.runtime.vcs import api_client as _ac
    _stub_401(monkeypatch)
    monkeypatch.setattr(_ac, "_verify_bot_token_401", lambda provider, token: True)
    cli = _ac.VcsApiClient("gitcode", TOKEN, OWNER, REPO)
    resp = cli.create_issue("t", "b")
    assert resp.get("error") == "HTTP 401"
    assert _stored_status() == "invalid"


def test_vcs_client_user_token_401_does_not_mark_bot_invalid(monkeypatch):
    """用户 token 流 401 不得误标有效 bot token（Spec 严重项回归）。"""
    _seed(row_status="")
    from src.domains.runtime.vcs import api_client as _ac
    _stub_401(monkeypatch)
    called = {"n": 0}

    def _verify(provider, token):
        called["n"] += 1
        return True

    monkeypatch.setattr(_ac, "_verify_bot_token_401", _verify)
    cli = _ac.VcsApiClient("gitcode", "user-oauth-token", OWNER, REPO)
    cli.create_issue("t", "b")
    assert _stored_status() == ""
    assert called["n"] == 0, "非仓库 bot token 无需再做在线验证"


def test_vcs_client_readonly_401_does_not_mark_bot_invalid(monkeypatch):
    """只读 GET 401 不写失效记忆（Spec 仅要求写操作拦截）。"""
    _seed(row_status="")
    from src.domains.runtime.vcs import api_client as _ac
    _stub_401(monkeypatch)
    monkeypatch.setattr(_ac, "_verify_bot_token_401", lambda provider, token: True)
    cli = _ac.VcsApiClient("gitcode", TOKEN, OWNER, REPO)
    cli.get_repo_info()
    assert _stored_status() == ""


def test_vcs_client_bot_token_valid_write_401_permission_not_marked(monkeypatch):
    """写操作 401 但 token 在线验证有效 → 权限类 401，不误标失效。"""
    _seed(row_status="")
    from src.domains.runtime.vcs import api_client as _ac
    _stub_401(monkeypatch)
    monkeypatch.setattr(_ac, "_verify_bot_token_401", lambda provider, token: False)
    cli = _ac.VcsApiClient("gitcode", TOKEN, OWNER, REPO)
    cli.create_issue("t", "b")
    assert _stored_status() == ""


def test_vcs_client_non_401_does_not_record(monkeypatch):
    _seed(row_status="")
    from src.domains.runtime.vcs import api_client as _ac
    monkeypatch.setattr(
        _ac.VcsApiClient, "_do_request",
        staticmethod(lambda *a, **k: {"error": "HTTP 429", "status_code": 429}))
    cli = _ac.VcsApiClient("gitcode", TOKEN, OWNER, REPO)
    cli.create_issue("t", "b")
    assert _stored_status() == ""


def test_verify_token_live_delegates_to_provider(monkeypatch):
    """_verify_token_live 真实体：委托 provider.verify_token（不 stub 实现本身）。"""
    import src.domains.mgmt.repo_bot_status as _rbs
    from src.domains.mgmt.vcs import factory as token_resolver
    # conftest 的 autouse stub 会把 seam 换掉；此处恢复真实体再验证委派。
    monkeypatch.setattr(_rbs, "_verify_token_live", _ORIG_VERIFY_LIVE)
    seen = {}

    class _Provider:
        def verify_token(self, token):
            seen["token"] = token
            return {"login": "bot"}

    monkeypatch.setattr(token_resolver, "create_provider", lambda provider: _Provider())
    assert _rbs._verify_token_live("gitcode", TOKEN) == {"login": "bot"}
    assert seen["token"] == TOKEN


def test_verify_bot_token_401_distinguishes_revoked_from_permission(monkeypatch):
    """_verify_bot_token_401 真实体：仅在线验证也 401 才判凭据失效。"""
    import src.domains.mgmt.repo_bot_status as _rbs
    from src.domains.runtime.vcs import api_client as _ac

    monkeypatch.setattr(_rbs, "_verify_token_live",
                        lambda provider, token: (_ for _ in ()).throw(
                            RuntimeError("GitCode API /user failed (401): unauthorized")))
    assert _ac._verify_bot_token_401("gitcode", TOKEN) is True

    monkeypatch.setattr(_rbs, "_verify_token_live", lambda provider, token: {"login": "bot"})
    assert _ac._verify_bot_token_401("gitcode", TOKEN) is False

    monkeypatch.setattr(_rbs, "_verify_token_live",
                        lambda provider, token: (_ for _ in ()).throw(
                            RuntimeError("GitCode API /user failed (403): forbidden")))
    assert _ac._verify_bot_token_401("gitcode", TOKEN) is False


def test_note_auth_failure_dependencies_broken_never_raises(monkeypatch):
    """QA F4：_note_auth_failure 的 except 分支只吞不冒——记录失效凭据失败 ≠ 本次 VCS 请求失败。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    client = VcsApiClient.__new__(VcsApiClient)
    client.provider = "gitcode"
    client.token = "tok_x"
    client.owner = "o"
    client.repo = "r"

    def _boom(*a, **k):
        raise RuntimeError("mgmt db down")

    monkeypatch.setattr("src.kernel.repo_key.to_repo_key", _boom)
    # 直接调（不触发真实请求）：任何依赖异常都不得从 _note_auth_failure 冒出
    client._note_auth_failure({"status_code": 401}, "POST")
