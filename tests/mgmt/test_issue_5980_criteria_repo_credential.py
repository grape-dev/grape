"""Issue #5980：受控判据仓 git 写通道（用户级 API Key）。

背景：`grape git ls-remote/push` 换券端点只认会话级 tk_/tko_；tk_ 与任务仓绑定，
写不了独立判据仓（技能自进化沉淀通道），用户级 API Key 又被 403 拒。修复方案：

- 能力矩阵新增 `criteria_repo_write`（仅 API Key 登记）+ 动作级 scope；
- 目标仓必须命中 `GRAPE_CRITERIA_REPOS` 白名单（逐仓、无通配符，fail-closed）；
- 下发的是**该用户自己的平台 PAT**，不是仓库 bot token；
- 失败一律稳定 error_code（复用 #3427 credential_errors 分层），不回落无凭据执行。

用例锁五件事：
  A 正向：名单命中 + 用户有 PAT → 200，返回用户 PAT 且 `criteria_repo=true`；
  B 名单未命中 → 403 `CRITERIA_REPO_NOT_ALLOWED`（不是旧的 403 一句文案）；
  C 凭据类型无能力位（JWT）→ 403 `CRITERIA_REPO_WRITE_NOT_GRANTED`；
  D 用户未绑 PAT → 424 `CRITERIA_REPO_USER_PAT_MISSING`（可自助修复）；
  E 名单解析：大小写/provider 归一、无前缀默认 gitcode、通配符不生效、provider 反解。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.routes.repos import _bare_owner_repo_from_path, _repo_platform_token

OWNER = "And-ZJ2"
REPO = "my-grape-skills"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USER_PAT = "user-pat-5980"
API_PATH = f"/api/repos/{OWNER}/{REPO}/git-credential"


def _api_key_user() -> dict:
    return {"id": 42, "username": "alice", "auth_type": "api_key",
            "token": "grape_x", "token_type": "grape_", "api_token_id": 7}


def _jwt_user() -> dict:
    return {"id": 42, "username": "alice", "auth_type": "jwt", "token": "jwt_x"}


@pytest.fixture()
def allow(monkeypatch):
    """默认登记受控判据仓 + 隔离外部依赖（provider 卡 / 用户 PAT / bot 状态）。"""
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", REPO_KEY)
    import src.api.deps as deps
    import src.domains.runtime.public as rt_pub
    from src.domains.mgmt import repo_bot_status as rbs

    state = {"user_pat": USER_PAT, "pat_calls": []}

    def _get_user_token_for(username, user_id="", provider="gitcode"):
        state["pat_calls"].append({"username": username, "user_id": user_id,
                                   "provider": provider})
        return state["user_pat"]

    monkeypatch.setattr(deps, "get_user_token_for", _get_user_token_for)
    monkeypatch.setattr(repos_mod, "repo_has_bot_credential", lambda _rk: False)
    monkeypatch.setattr(rbs, "public_status", lambda *a, **k: "unknown")
    monkeypatch.setattr(rt_pub, "clone_params", lambda _rk, _tok="": {
        "username": "x-access-token",
        "clone_url": f"https://gitcode.com/{OWNER}/{REPO}.git",
    })
    monkeypatch.setattr(rt_pub, "username_for_token",
                        lambda provider, token, repo_key: ("alice", "token_login"))
    yield state
    app.dependency_overrides.clear()


def _client_as(user: dict) -> TestClient:
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    return TestClient(app)


# ── A. 正向：名单命中 → 用户 PAT ─────────────────────────────────────
def test_api_key_criteria_repo_gets_user_pat(allow):
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 200
    body = r.json()
    assert body["password"] == USER_PAT
    assert body["criteria_repo"] is True
    assert body["provider"] == "gitcode"
    assert body["username"] == "alice"
    # 下发的是本人 PAT：解析入参必须带用户身份与 provider
    assert allow["pat_calls"] and allow["pat_calls"][0]["user_id"] == "42"
    assert allow["pat_calls"][0]["provider"] == "gitcode"


def test_api_key_criteria_repo_fail_closed_without_allowlist(monkeypatch):
    """名单为空 → 仍拒绝（fail-closed），错误码可诊断。"""
    monkeypatch.delenv("GRAPE_CRITERIA_REPOS", raising=False)
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error_code"] == "CRITERIA_REPO_NOT_ALLOWED"
    assert "GRAPE_CRITERIA_REPOS" in detail["message"]


def test_api_key_other_repo_rejected(allow, monkeypatch):
    """名单只登记一个仓：同 provider 的其他仓仍 403。"""
    client = _client_as(_api_key_user())
    r = client.get("/api/repos/And-ZJ2/other-repo/git-credential")
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "CRITERIA_REPO_NOT_ALLOWED"


def test_api_key_user_without_pat_is_424(allow):
    """名单命中但用户未绑平台 PAT → 424（可自助修复，不是 502）。"""
    allow["user_pat"] = ""
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 424
    assert r.json()["detail"]["error_code"] == "CRITERIA_REPO_USER_PAT_MISSING"


# ── B/C. 拒绝面：名单 + 能力位两层 ────────────────────────────────────
def test_jwt_denied_with_write_not_granted_code(allow):
    """JWT（无 criteria_repo_write）→ 403 CRITERIA_REPO_WRITE_NOT_GRANTED。"""
    client = _client_as(_jwt_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error_code"] == "CRITERIA_REPO_WRITE_NOT_GRANTED"
    assert detail["capability"] == "criteria_repo_write"


def test_wildcard_allowlist_is_not_honored(monkeypatch):
    """通配符不做支持：`owner/*` 不能放行具体仓（长期凭据须逐仓登记）。"""
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", f"gitcode:{OWNER}/*")
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "CRITERIA_REPO_NOT_ALLOWED"


def test_bare_repo_key_in_allowlist_defaults_to_gitcode(monkeypatch):
    """无前缀名单项按 gitcode 解释（与 to_repo_key 既有约定一致）。"""
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", f"{OWNER}/{REPO}")
    from src.kernel.criteria_repo import is_criteria_repo
    assert is_criteria_repo(REPO_KEY) is True
    assert is_criteria_repo("github:" + f"{OWNER}/{REPO}") is False


# ── E. 名单解析 / provider 反解 ───────────────────────────────────────
def test_criteria_allowlist_normalizes_case_and_provider(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", "GITCODE:and-zj2/MY-GRAPE-SKILLS")
    from src.kernel.criteria_repo import is_criteria_repo
    assert is_criteria_repo(REPO_KEY) is True


def test_provider_for_bare_repo_unique_match(monkeypatch):
    """用户级 API Key 无会话 repo_key：GitHub 判据仓必须能按名单反解平台。"""
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", "github:And-ZJ2/my-grape-skills")
    from src.kernel.criteria_repo import provider_for_bare_repo
    assert provider_for_bare_repo(f"{OWNER}/{REPO}") == "github"
    assert provider_for_bare_repo("someone/else") == ""


def test_provider_for_bare_repo_ambiguous_returns_empty(monkeypatch):
    """同仓登记在两个平台 → 不猜，返回空让调用方走显式前缀。"""
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS",
                       "gitcode:And-ZJ2/my-grape-skills,github:And-ZJ2/my-grape-skills")
    from src.kernel.criteria_repo import provider_for_bare_repo
    assert provider_for_bare_repo(f"{OWNER}/{REPO}") == ""


def test_bare_owner_repo_from_path():
    assert _bare_owner_repo_from_path(f"/api/repos/{OWNER}/{REPO}/git-credential") == f"{OWNER}/{REPO}"
    assert _bare_owner_repo_from_path(
        f"/api/repos/github:{OWNER}/{REPO}/git-credential") == f"{OWNER}/{REPO}"
    assert _bare_owner_repo_from_path("/api/repos/only-one") == ""


def test_repo_platform_token_returns_source_marker(allow):
    """with_source=True 时返回 (token, "criteria_user")：端点据此跳过 bot 失效记忆。"""
    tok, source = _repo_platform_token(OWNER, REPO, _api_key_user(), "gitcode",
                                       with_source=True)
    assert tok == USER_PAT
    assert source == "criteria_user"


# ── F. 重名不猜：歧义必须显式 403（QA Required，PR #2990 复审）──────────
BOTH_PROVIDERS = (f"gitcode:{OWNER}/{REPO},github:{OWNER}/{REPO}")


def test_providers_for_bare_repo_distinguishes_none_from_ambiguous(monkeypatch):
    """`()` = 无登记，长度>1 = 多平台重名：端点必须能区分，不能都当「无覆盖」。"""
    from src.kernel.criteria_repo import providers_for_bare_repo

    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", BOTH_PROVIDERS)
    assert providers_for_bare_repo(f"{OWNER}/{REPO}") == ("gitcode", "github")
    assert providers_for_bare_repo("someone/else") == ()
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", f"github:{OWNER}/{REPO}")
    assert providers_for_bare_repo(f"{OWNER}/{REPO}") == ("github",)


def test_ambiguous_bare_repo_is_403_without_pat_lookup(allow, monkeypatch):
    """同名仓双平台登记 + 无前缀请求 → 403，且不解析/下发任何用户 PAT。

    回归的正是漏点：歧义曾被当作「无覆盖」回落 gitcode，若名单含 gitcode:o/r
    白名单照样命中 → 把 gitcode PAT 下发到 github 远端。
    """
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", BOTH_PROVIDERS)
    allow["pat_calls"].clear()
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error_code"] == "CRITERIA_REPO_PROVIDER_AMBIGUOUS"
    assert detail["providers"] == ["gitcode", "github"]
    assert detail["repo"] == f"{OWNER}/{REPO}"
    assert "github:" in detail["message"]          # 可行动文案给出显式前缀写法
    assert allow["pat_calls"] == []                # 未反解 / 未下发凭据
    assert "password" not in r.json()


def test_ambiguous_repo_with_explicit_prefix_resolves_github(allow, monkeypatch):
    """补上 provider: 前缀即按声明平台换券 → 200，provider=github。"""
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", BOTH_PROVIDERS)
    allow["pat_calls"].clear()
    client = _client_as(_api_key_user())
    r = client.get(f"/api/repos/github:{OWNER}/{REPO}/git-credential")
    assert r.status_code == 200
    body = r.json()
    assert body["provider"] == "github"
    assert body["password"] == USER_PAT
    assert body["criteria_repo"] is True
    assert [c["provider"] for c in allow["pat_calls"]] == ["github"]


def test_criteria_user_pat_not_blocked_by_invalid_bot(allow, monkeypatch):
    """bot 失效记忆闸按能力位豁免（端到端）：用户 PAT 与仓库 bot 健康无关。"""
    import src.domains.mgmt.user.db as user_db
    from src.domains.mgmt import repo_bot_status as rbs

    monkeypatch.setattr(user_db, "repo_has_bot_credential", lambda _rk: True)
    monkeypatch.setattr(rbs, "is_invalid", lambda _rk: True)
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 200
    assert r.json()["password"] == USER_PAT
    assert r.json()["criteria_repo"] is True