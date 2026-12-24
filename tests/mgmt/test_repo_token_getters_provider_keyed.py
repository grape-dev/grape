import pytest

from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.user import repo_manager as rm


def test_getters_are_provider_keyed_not_dialect():
    assert rm.repo_token_getters("gitee") == {}, "gitee 不应登记存量读取器（应走 TokenResolver 端口）"
    assert rm.repo_token_getters("github").get("bot"), "github 应登记 bot 读取器"
    gc = rm.repo_token_getters("gitcode")
    assert gc.get("bot") and gc.get("use_provider_key") is False


def test_unknown_provider_has_no_getters():
    assert rm.repo_token_getters("gitlab") == {}


def _call_token(monkeypatch, provider: str, user: dict, token: str):
    import src.api.deps as deps

    touched = {"gitcode_bot": 0}

    def _gh_bot(**_kw):
        touched["gitcode_bot"] += 1
        return "gitcode-bot-token"

    monkeypatch.setattr(rm, "get_gitcode_token", _gh_bot, raising=False)
    monkeypatch.setattr(deps, "get_user_token_for", lambda *_a, **_k: token)
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *_a, **_k: token, raising=False)
    monkeypatch.setattr(deps, "get_user_github_token_with_refresh", lambda *_a, **_k: token)
    monkeypatch.setattr(deps, "get_user_token_with_refresh", lambda *_a, **_k: token)
    from src.kernel.token_resolver import TokenResolver
    monkeypatch.setattr(TokenResolver, "read_stored_token", lambda self, _rk: "")
    tok = repos_mod._repo_platform_token("yang-aiwu-new" if provider == "gitee" else "yangaiwu",
                                         "repo", user, provider)
    return tok, touched


@pytest.mark.parametrize("provider,username,user_id", [
    ("gitee", "yang-aiwu-new", "24"),
    ("github", "yangaiwu", "24"),
])
def test_git_credential_user_token_with_empty_username(monkeypatch, provider, username, user_id):
    user = {"id": user_id, "username": "", "auth_type": "session_token", "agent_type": "chat"}
    from src.domains.mgmt.auth import grape_account_db
    monkeypatch.setattr(grape_account_db, "get_grape_account_by_id",
                        lambda _uid: {"username": username})
    tok, touched = _call_token(monkeypatch, provider, user, f"{provider}-user-token")
    assert tok == f"{provider}-user-token", f"{provider} 用户 token 解析失败（C2 回归）: {tok!r}"


def test_gitee_never_reads_gitcode_credential(monkeypatch):
    user = {"id": "24", "username": "", "auth_type": "session_token", "agent_type": "devops"}
    tok, touched = _call_token(monkeypatch, "gitee", user, "gitee-user-token")
    assert touched["gitcode_bot"] == 0, "gitee 仓触达了 gitcode 专用读取器（跨平台凭据错发）"
    assert tok == "gitee-user-token", f"gitee 仓未拿到 gitee 凭据: {tok!r}"
