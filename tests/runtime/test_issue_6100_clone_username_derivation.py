"""Issue #6100：Gitee 克隆用户名按令牌派生 + 认证失败归因分层。

覆盖验收 1/2/3/4/5：
- 个人 / 组织 / 他人仓三种归属克隆用户名均来自令牌（token_derived），与 owner 无关；
- 卡 bot_username 改值不影响克隆，也不参与克隆派生；
- 令牌不可解析 → clone_username_unresolved，不回退卡/owner；
- classify_repo_base_error 认证三档 + 超时分层，且不产生 worktree 冲突码；
- 保存期用户名/令牌不一致 → CREDENTIAL_USERNAME_MISMATCH，文案不含令牌。
"""
from __future__ import annotations

import types

import pytest

from src.domains.runtime.vcs import clone_endpoint as ce
from src.domains.runtime.vcs import clone_identity as ci
from src.domains.runtime.engine import repogit


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("GRAPE_CLONE_LOGIN_TTL_S", raising=False)
    ci._cache.clear()
    ci._locks.clear()
    ci._calls = 0
    yield
    ci._cache.clear()
    ci._locks.clear()


def _gitee_card(bot_username: str = "platform-bot"):
    return types.SimpleNamespace(host="gitee.com", clone_auth="basic_password",
                                 bot_username=bot_username, token_env="",
                                 bot_token_status="unknown")


@pytest.fixture()
def gitee_card(monkeypatch):
    card = _gitee_card()
    monkeypatch.setattr(ce, "_card", lambda p: card if p == "gitee" else None)
    return card


# ---------------------------------------------------------------- 验收 1
@pytest.mark.parametrize("repo_key", [
    "gitee:alice/repo",        # 个人仓：owner == 令牌账号
    "gitee:acme-org/repo",     # 组织仓：owner != 令牌账号
    "gitee:someone-else/repo",  # 他人仓：owner != 令牌账号
])
def test_all_ownership_kinds_derive_username_from_token(gitee_card, monkeypatch, repo_key):
    """三种归属都只认令牌 login，不再用 owner / 卡值。"""
    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-owner")
    user, src = ce.clone_username_source("gitee", repo_key, "tok")
    assert user == "token-owner"
    assert src == "token_derived"
    assert ce.clone_username("gitee", repo_key, "tok") == "token-owner"


# ---------------------------------------------------------------- 验收 2
def test_card_bot_username_not_used_by_clone(gitee_card, monkeypatch):
    gitee_card.bot_username = "a-completely-different-account"
    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    user, src = ce.clone_username_source("gitee", "gitee:some-org/repo", "tok")
    assert (user, src) == ("token-login", "token_derived")


# ---------------------------------------------------------------- 验收 4
@pytest.mark.parametrize("token,reason", [("", "empty_token"), ("bad", "token_rejected")])
def test_unresolved_token_raises_explicit_code(gitee_card, monkeypatch, token, reason):
    def _boom(provider, tok):
        if not tok:
            raise ci.CloneIdentityError(provider, "empty_token")
        raise ci.CloneIdentityError(provider, "token_rejected", "401")

    monkeypatch.setattr(ci, "_fetch_login", _boom)
    with pytest.raises(ce.CloneUsernameUnresolved) as ei:
        ce.clone_username_source("gitee", "gitee:acme/repo", token)
    assert ei.value.code == "clone_username_unresolved"
    assert getattr(ei.value, "reason", "") == reason
    # 不回显令牌
    assert token not in str(ei.value) or token == ""


# ---------------------------------------------------------------- 验收 3
def _proc(stderr: str, rc: int = 128):
    return types.SimpleNamespace(returncode=rc, stderr=stderr, stdout="")


def test_classify_username_mismatch():
    r = _proc("remote: [session] The token username invalid\nfatal: Authentication failed")
    assert repogit.classify_repo_base_error(r) == "CREDENTIAL_USERNAME_MISMATCH"


def test_classify_token_rejected_401():
    r = _proc("fatal: unable to access 'https://gitee.com/': "
              "The requested URL returned error: 401")
    assert repogit.classify_repo_base_error(r) == "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"


def test_classify_permission_denied_403():
    r = _proc("fatal: unable to access 'https://gitee.com/x/y.git/': "
              "The requested URL returned error: 403")
    assert repogit.classify_repo_base_error(r) == "CREDENTIAL_PERMISSION_DENIED"


def test_classify_timeout_still_wins():
    r = _proc("git subprocess timed out after 120s", rc=124)
    assert repogit.classify_repo_base_error(r) == "GIT_FETCH_TIMEOUT"


def test_auth_failure_never_reports_worktree_conflict():
    r = _proc("The token username invalid")
    code = repogit.classify_repo_base_error(r)
    assert code != repogit.WORKSPACE_WORKTREE_CONFLICT
    assert code.startswith("CREDENTIAL_")


# ---------------------------------------------------------------- 验收 2（保存期）
def test_credential_username_mismatch_detail_has_repo_key_and_no_token():
    from src.domains.mgmt.user.repo_manager import credential_username_mismatch_detail

    detail = credential_username_mismatch_detail("gitee:acme/repo", "gitee",
                                                 "令牌所属账号=alice")
    assert detail["error_code"] == "CREDENTIAL_USERNAME_MISMATCH"
    assert detail["code"] == 400
    assert detail["repo_key"] == "gitee:acme/repo"
    assert "secret-token" not in detail["message"]


def test_repo_bot_clone_username_required_only_for_basic_password(gitee_card):
    from src.domains.mgmt.user.repo_manager import repo_bot_clone_username_required

    assert repo_bot_clone_username_required("gitee:acme/repo", "gitee", "") is True
    assert repo_bot_clone_username_required("gitee:acme/repo", "gitee", "resolved") is False


def test_platform_bot_mismatch_returns_400(monkeypatch):
    """平台卡：人工 username 与令牌 login 不一致 → 400 CREDENTIAL_USERNAME_MISMATCH。"""
    from fastapi import HTTPException

    from src.domains.mgmt.admin import config_store as cs
    from src.domains.mgmt.admin import repo_platform_routes as R
    from src.domains.mgmt.auth import credential_crypto as crypto

    monkeypatch.setattr(cs, "verify_token_with_scopes",
                        lambda p, t: ({"login": "token-login"}, None))
    monkeypatch.setattr(cs, "platform_bot_old_token", lambda p: "")
    monkeypatch.setattr(crypto, "encrypt", lambda t: "CIPHER")

    with pytest.raises(HTTPException) as ei:
        R.set_platform_bot("gitee", R.BotBody(username="wrong-name", token="secret-token"),
                           admin={"id": 1})
    assert ei.value.status_code == 400
    detail = ei.value.detail
    assert detail["error_code"] == "CREDENTIAL_USERNAME_MISMATCH"
    assert "secret-token" not in str(detail)

# ------------------------------------- 裁定 1：一致性拦截只对 basic_password 生效
def test_username_mismatch_blocks_save_only_for_basic_password():
    """gitee（basic_password）必须拦截；gitcode/github 的别名是合法配置。"""
    from src.domains.mgmt.admin import repo_platform_routes as R

    assert R.username_mismatch_blocks_save("gitee") is True
    assert R.username_mismatch_blocks_save("gitcode") is False
    assert R.username_mismatch_blocks_save("github") is False


# ------------------------- 裁定 2/3：失败文案可执行 + 沙箱侧带凭据稳定码
def test_unresolved_error_message_is_actionable(gitee_card):
    inner = ci.CloneIdentityError("gitee", "empty_token", "")
    err = ce.CloneUsernameUnresolved("gitee", repo_key="gitee:acme/repo",
                                     reason="empty_token", detail=str(inner))
    text = str(err)
    assert "/user" in text, "文案必须告诉用户换有权调用 /user 的令牌"
    assert "current-token" not in text


def test_cloud_worker_fails_closed_before_sandbox_with_credential_code():
    """派生失败必须在建箱前失败并带稳定码，而不是 prepare 线程里抛裸 RuntimeError。

    源码级守卫（CS8-03 已接受为 Suggestion）：这里守的是「顺序 + 稳定码」这条**契约**，
    行为级要覆盖需整套 sandbox 后端替身，成本高于收益。维护约定：改 `_cloud_execute_task`
    的建箱前置流程时同步本用例的锚点字符串，勿用行号定位。
    """
    import inspect

    from src.domains.runtime.engine import cloud_worker as cw

    assert cw._normalize_error_code("credential_username_mismatch") == "credential_username_mismatch"
    src = inspect.getsource(cw._cloud_execute_task)
    guard_at = src.index("clone_identity_error")
    prepare_at = src.index("# 5. 走 prepare()")
    assert guard_at < prepare_at, "判定必须在建箱之前"
    assert '"_error_code": "credential_username_mismatch"' in src
    assert "refusing to create sandbox" in src
    # 旧的 prepare 线程内裸抛已移除（不回退成通用 runtime 文本）
    assert 'raise RuntimeError(\n                    f"clone username unresolved' not in src


# ---------------- 复审：派生异常不得从内部 git 调用点逃逸（架构守护 Critical）
def _raise_unresolved(*a, **k):
    raise ce.CloneUsernameUnresolved("gitee", repo_key="gitee:acme/app",
                                     reason="token_rejected")


def test_run_git_degrades_to_none_when_username_derivation_fails(monkeypatch):
    """_run_git 契约是「CompletedProcess 或 None」：派生失败 → None（不抛）。

    126 个调用点里 84 个不在 try 内（AST 实测），异常逃逸会打断工作区探测/分支守卫的
    既有降级路径（probed=False → 回退本地 ref 链）。
    """
    monkeypatch.setattr(ce, "clone_username", _raise_unresolved)
    assert repogit._run_git(["version"], token="tk_dummy",
                            repo_key="gitee:acme/app") is None


def test_run_git_still_runs_when_username_derivation_succeeds(monkeypatch):
    monkeypatch.setattr(ce, "clone_username", lambda p, rk="", t="": "token-owner")
    r = repogit._run_git(["version"], token="tk_dummy", repo_key="gitee:acme/app")
    assert r is not None and r.returncode == 0


def test_basic_credentials_failure_classification():
    """CS2-04 复审：只有「用户名」文案算 mismatch；令牌失效文案归 401 档。"""

    class _R:
        returncode = 128
        stderr = ""
        stdout = ""

    def _code(text):
        r = _R()
        r.stderr = text
        return repogit.classify_repo_base_error(r)

    assert _code("remote: [session-1] The token username invalid") == repogit.CREDENTIAL_USERNAME_MISMATCH
    assert _code("fatal: Authentication failed for 'https://gitee.com/x/y.git/'") == \
        repogit.CREDENTIAL_TOKEN_REJECTED_UPSTREAM
    assert _code("remote: Invalid credentials") == repogit.CREDENTIAL_TOKEN_REJECTED_UPSTREAM
    assert _code("The requested URL returned error: 403") == repogit.CREDENTIAL_PERMISSION_DENIED
