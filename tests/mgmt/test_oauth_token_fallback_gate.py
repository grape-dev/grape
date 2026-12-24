import pytest

from src.api import deps


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("GRAPE_OAUTH_TOKEN_FALLBACK", raising=False)


def _no_pat(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda *a, **k: {}, raising=False)


def _oauth_token(monkeypatch, value="oauth-login-token"):
    monkeypatch.setattr(deps, "_get_oauth_token_from_identity",
                        lambda u, p: value, raising=False)
    monkeypatch.setattr("src.domains.mgmt.auth.grape_account_db._has_refresh_token",
                        lambda uid, p: False, raising=False)


def test_oauth_fallback_is_on_by_default(monkeypatch):
    _no_pat(monkeypatch)
    _oauth_token(monkeypatch)
    assert deps.get_user_token_for("u1", "42", "gitee") == "oauth-login-token"
    assert deps.get_user_token_for("u1", "42", "github") == "oauth-login-token"


def test_relation_config_does_not_gate_token(monkeypatch):
    _no_pat(monkeypatch)
    _oauth_token(monkeypatch)
    import src.domains.platform.hooks as hooks
    assert not hasattr(hooks, "user_oauth_drives"), "关系配置不应参与取 token 判定"
    assert deps.get_user_token_for("u1", "42", "gitee") == "oauth-login-token"


def test_pat_always_wins(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": "pat-token"}, raising=False)
    _oauth_token(monkeypatch)
    monkeypatch.setenv("GRAPE_OAUTH_TOKEN_FALLBACK", "0")
    assert deps.get_user_token_for("u1", "42", "gitee") == "pat-token"


def test_legacy_token_symbol_keeps_baseline_semantics(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": "pat-token"}, raising=False)
    _oauth_token(monkeypatch)
    resolver = deps._legacy_token_resolver("get_user_token_with_refresh", "gitee")
    assert resolver("u1", 42) == "oauth-login-token"
    monkeypatch.setattr(deps, "_get_oauth_token_from_identity", lambda u, p: "", raising=False)
    assert resolver("u1", 42) == "pat-token"


def test_gitee_scope_is_login_only():
    from src.domains.mgmt.auth.providers import builtin_channels
    scopes = set(str(builtin_channels()["gitee"]["scope"]).split())
    assert scopes == {"user_info"}, scopes
