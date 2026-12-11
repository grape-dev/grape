"""Issue #6331（reland #3504）：git-credential 端点会话级凭据缓存。

seam = HTTP 端点（GET /api/repos/{owner}/{repo}/git-credential）：
- 同会话同身份重复请求命中缓存，远端解析（token 解析 + 在线探活）只发生一次；
- TTL 过期重解析；TTL=0 关闭缓存逐请求解析；
- 同键并发 single-flight：只解析一次；等待有界（超时 502 快速回退，后台不取消、
  完成后回填缓存）；
- 失败短缓存窗口内快速失败且不重复解析，失败结果不写入正常缓存；
- refresh=true 强制失效重取；
- 身份/仓库隔离（不跨用户、不跨仓复用）；
- 响应字段结构与缓存前一致。
"""
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt import repo_bot_status as rbs
from src.kernel.session_manager import db, db_lock

UID = 35040
OWNER = "st3504"
REPO = "cache"
REPO_B = "cacheb"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
REPO_KEY_B = f"gitcode:{OWNER}/{REPO_B}"
TOKEN = "tok_issue3504"
TOKEN_B = "tok_issue3504_b"

# 响应字段集（缓存前后一致；字段增减都算破坏调用方兼容）
RESPONSE_FIELDS = {
    "provider", "username", "username_source", "password", "clone_url",
    "expires_in", "has_bot_token", "bot_token_status", "criteria_repo",
    # Issue #4430：默认直取模式如实标注代理券/TTL 语义字段
    "auth_mode", "one_shot", "ttl_enforced",
}


def _seed(repo_key: str = REPO_KEY, owner: str = OWNER, repo: str = REPO,
          row_status: str = "", token: str = TOKEN):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, bot_token_status) "
            "VALUES (?,?,?,?,?)",
            (repo_key, owner, repo, f"{owner}/{repo}", row_status),
        )
        c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type='bot'",
                  (repo_key,))
        if token:
            c.execute(
                "INSERT OR REPLACE INTO grape_t_repo_credentials "
                "(id, repo_key, cred_type, value) VALUES (?,?,?,?)",
                (str(uuid.uuid4()), repo_key, "bot", token),
            )
        db.commit()


def _cleanup():
    with db_lock:
        c = db.cursor()
        for rk in (REPO_KEY, REPO_KEY_B):
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
        db.commit()


@pytest.fixture(autouse=True)
def _repo_rows():
    _cleanup()
    yield
    _cleanup()
    rbs.reset_probe_cache()


def _override_user(**extra):
    base = {
        "id": UID, "username": "st3504_user", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s3504",
        "repo_key": REPO_KEY,
    }
    base.update(extra)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: base


@pytest.fixture
def client():
    _override_user()
    yield TestClient(app)
    app.dependency_overrides.clear()


def _get(cli, owner=OWNER, repo=REPO, refresh=False):
    path = f"/api/repos/{owner}/{repo}/git-credential"
    if refresh:
        return cli.get(f"{path}?refresh=true")
    return cli.get(path)


def _patch_resolution(monkeypatch, calls, delay=0.0, token=TOKEN, exc=None):
    """把远端解析 seam 换成计数桩：bot token 解析 + 在线探活各计数。"""
    def _resolve_bot(repo_key=""):
        calls["resolve"] = calls.get("resolve", 0) + 1
        if delay:
            time.sleep(delay)
        if exc is not None:
            raise exc
        return token

    def _probe(provider, tk):
        calls["probe"] = calls.get("probe", 0) + 1
        return {"login": "bot"}

    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", _resolve_bot)
    monkeypatch.setattr(rbs, "_verify_token_live", _probe)


# ---------------------------------------------------------------------------
# 同会话同身份：重复请求只解析一次
# ---------------------------------------------------------------------------

def test_repeated_request_resolves_once(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    calls: dict = {}
    _patch_resolution(monkeypatch, calls)

    r1 = _get(client)
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert set(body1) == RESPONSE_FIELDS
    assert body1["password"] == TOKEN

    r2 = _get(client)
    r3 = _get(client)
    assert r2.status_code == 200 and r3.status_code == 200
    assert r2.json() == body1
    assert r3.json() == body1
    # 远端解析与在线探活各一次；后续请求全部命中缓存
    assert calls["resolve"] == 1
    assert calls["probe"] == 1


def test_response_fields_unchanged_on_cache_hit(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    calls: dict = {}
    _patch_resolution(monkeypatch, calls)

    fresh = _get(client).json()
    cached = _get(client).json()
    assert set(cached) == RESPONSE_FIELDS
    assert set(fresh) == set(cached)
    assert cached["password"] == fresh["password"]
    assert cached["clone_url"] == fresh["clone_url"]


# ---------------------------------------------------------------------------
# TTL 语义
# ---------------------------------------------------------------------------

def test_ttl_expiry_re_resolves(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    monkeypatch.setenv("GIT_CREDENTIAL_CACHE_TTL_S", "0.5")
    calls: dict = {}
    _patch_resolution(monkeypatch, calls)

    r1 = _get(client)
    assert r1.status_code == 200
    assert calls["resolve"] == 1
    # sleep 保证实际等待 ≥ TTL（monotonic 过期判定确定，不依赖时序巧合）
    time.sleep(0.55)
    r2 = _get(client)
    assert r2.status_code == 200
    assert r2.json()["password"] == TOKEN
    assert calls["resolve"] == 2, "TTL 过期后必须重新解析"


def test_ttl_zero_disables_cache(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    monkeypatch.setenv("GIT_CREDENTIAL_CACHE_TTL_S", "0")
    calls: dict = {}
    _patch_resolution(monkeypatch, calls)

    r1 = _get(client)
    r2 = _get(client)
    assert r1.status_code == 200 and r2.status_code == 200
    assert calls["resolve"] == 2, "TTL=0 关闭缓存：每次请求都解析"


# ---------------------------------------------------------------------------
# single-flight：同键并发只解析一次 + 有界等待 + 后台回填
# ---------------------------------------------------------------------------

def test_singleflight_bounded_wait_and_background_fill(monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    _override_user()
    monkeypatch.setenv("GIT_CREDENTIAL_RESOLVE_TIMEOUT_S", "0.3")
    calls: dict = {}
    _patch_resolution(monkeypatch, calls, delay=1.0)

    results: dict = {}

    def _hit(tag):
        results[tag] = TestClient(app).get(f"/api/repos/{OWNER}/{REPO}/git-credential")

    t1 = threading.Thread(target=_hit, args=("r1",))
    t2 = threading.Thread(target=_hit, args=("r2",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    for tag in ("r1", "r2"):
        r = results[tag]
        assert r.status_code == 502, r.text
        d = r.json()["detail"]
        assert d["code"] == 502
        assert d["error_code"] == "CREDENTIAL_RESOLVE_TIMEOUT"
        assert d["retryable"] is True
    # 有界等待：两条请求都提前回退时，后台解析仍未完成
    # （若等待无界，响应只会等解析完成后以 200/解析失败形态返回）
    assert calls["resolve"] == 1, "同键并发必须合并为一次解析"
    assert calls.get("probe", 0) == 0, "解析未完成前探活不应已执行"

    # 后台解析不取消：等其完成后回填缓存，第三次请求直接命中
    time.sleep(1.2)
    assert calls.get("probe", 0) == 1, "后台解析按计划完成并探活"
    r3 = TestClient(app).get(f"/api/repos/{OWNER}/{REPO}/git-credential")
    assert r3.status_code == 200, r3.text
    assert r3.json()["password"] == TOKEN
    assert calls["resolve"] == 1, "回填后命中缓存，不再重复解析"


# ---------------------------------------------------------------------------
# 失败短缓存：快速失败、不进正常缓存
# ---------------------------------------------------------------------------

def test_failure_short_cache_fast_fail_no_pollution(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    monkeypatch.setenv("GIT_CREDENTIAL_FAILURE_TTL_S", "0.4")
    calls: dict = {}
    _patch_resolution(monkeypatch, calls, exc=RuntimeError("upstream 502"))

    r1 = _get(client)
    assert r1.status_code == 502, r1.text
    assert r1.json()["detail"]["error_code"] == "CREDENTIAL_RESOLVE_FAILED"
    assert calls["resolve"] == 1

    r2 = _get(client)
    assert r2.status_code == 502
    assert r2.json()["detail"]["error_code"] == "CREDENTIAL_RESOLVE_FAILED"
    assert calls["resolve"] == 1, "失败短缓存窗口内不重复解析"

    time.sleep(0.45)  # 失败短缓存过期（sleep 保证 ≥ FAILURE_TTL）
    # 失败结果未写入正常缓存：换成功桩后重新解析即得新凭据
    _patch_resolution(monkeypatch, calls, token=TOKEN)
    r3 = _get(client)
    assert r3.status_code == 200, r3.text
    assert r3.json()["password"] == TOKEN
    assert calls["resolve"] == 2


# ---------------------------------------------------------------------------
# refresh=true 强制重取
# ---------------------------------------------------------------------------

def test_refresh_forces_re_resolve(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    calls: dict = {}
    _patch_resolution(monkeypatch, calls)

    assert _get(client).status_code == 200
    assert _get(client).status_code == 200
    assert calls["resolve"] == 1, "预热后重复请求命中缓存"

    r3 = _get(client, refresh=True)
    assert r3.status_code == 200, r3.text
    assert set(r3.json()) == RESPONSE_FIELDS
    assert r3.json()["password"] == TOKEN
    assert calls["resolve"] == 2, "refresh=true 必须失效缓存并重取一次"

    r4 = _get(client)
    assert r4.status_code == 200
    assert calls["resolve"] == 2, "refresh 后新结果已回填缓存"


# ---------------------------------------------------------------------------
# 身份/仓库隔离：不跨用户、不跨仓复用
# ---------------------------------------------------------------------------

def test_identity_and_repo_isolation(client, monkeypatch):
    _seed()
    _seed(repo_key=REPO_KEY_B, repo=REPO_B, token=TOKEN_B)
    rbs.reset_probe_cache()
    calls: dict = {}

    def _resolve_bot(repo_key=""):
        calls["resolve"] = calls.get("resolve", 0) + 1
        return TOKEN_B if repo_key == REPO_KEY_B else TOKEN

    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", _resolve_bot)
    monkeypatch.setattr(rbs, "_verify_token_live", lambda p, t: {"login": "bot"})

    # 身份 1（会话仓 = repo A）：解析一次后重复请求命中自己的缓存
    _override_user()
    r_a1 = _get(client)
    assert r_a1.status_code == 200, r_a1.text
    assert r_a1.json()["password"] == TOKEN
    assert _get(client).json()["password"] == TOKEN
    assert calls["resolve"] == 1

    # 身份 2（同仓、不同用户/会话）：独立缓存条目，独立解析
    _override_user(id=UID + 1, username="st3504_other", session_key="s3504b")
    cli2 = TestClient(app)
    r_a2 = _get(cli2)
    assert r_a2.status_code == 200, r_a2.text
    assert r_a2.json()["password"] == TOKEN
    assert calls["resolve"] == 2, "不同身份不得复用他人缓存"

    # 身份 3（会话仓 = repo B）：不同仓库各自解析
    _override_user(id=UID + 2, username="st3504_buser", session_key="s3504c",
                   repo_key=REPO_KEY_B)
    cli3 = TestClient(app)
    r_b = _get(cli3, repo=REPO_B)
    assert r_b.status_code == 200, r_b.text
    assert r_b.json()["password"] == TOKEN_B
    assert calls["resolve"] == 3, "不同仓库必须各自解析"

    # 身份 1 再次请求仍命中自己的缓存（未被他人解析打扰）
    _override_user()
    r_a3 = _get(client)
    assert r_a3.status_code == 200
    assert r_a3.json()["password"] == TOKEN
    assert calls["resolve"] == 3


# ---------------------------------------------------------------------------
# 失效记忆活闸（#3589）不被缓存稀释：缓存里的好凭据在失效记忆存续期内不得外发
# ---------------------------------------------------------------------------

def test_invalid_memory_invalidates_cached_entry(client, monkeypatch):
    _seed()
    rbs.reset_probe_cache()
    calls: dict = {}
    _patch_resolution(monkeypatch, calls)

    r1 = _get(client)
    assert r1.status_code == 200
    assert calls["resolve"] == 1

    _seed(row_status="invalid")  # bot 失效记忆写入（401 语义：不再下发死凭据）
    r2 = _get(client)
    assert r2.status_code == 401, r2.text
    assert r2.json()["detail"]["error_code"] == "BOT_TOKEN_INVALID"
    assert calls["resolve"] == 1, "失效闸在缓存路径之前：不触发新解析"
