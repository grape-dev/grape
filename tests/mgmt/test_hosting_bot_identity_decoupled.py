import pytest

from src.domains.mgmt.user import repo_manager as rm


@pytest.fixture()
def stub_cards(monkeypatch):
    class _Card:
        def __init__(self, provider, dialect):
            self.provider = provider
            self.dialect = dialect
            self.api_base = f"https://{provider}.example.com/api"
            self.webhook_dialect = dialect
            self.webhook_token_field = "webhook"
            self.token_storage_field = "bot"
            self.webhook_path_b = (dialect == "gitlab_v4") or (provider == "gitcode")

    cards = {"gitlab": _Card("gitlab", "gitlab_v4"),
             "gitcode": _Card("gitcode", "gitee_v5"),
             "gitee": _Card("gitee", "gitee_v5")}

    import src.domains.runtime.public as rt_public
    import src.domains.mgmt.user.db as user_db

    monkeypatch.setattr(rt_public, "get_platform_card", lambda p: cards[p], raising=False)
    monkeypatch.setattr(user_db, "get_global_bot_token_for", lambda p: f"bot-token-{p}",
                        raising=False)
    monkeypatch.setattr(rm, "resolve_bot_username", lambda p: f"{p}-bot", raising=False)
    monkeypatch.setattr(rm, "_webhook_path_from_card",
                        lambda p, d: f"/webhook/{p}", raising=False)
    return cards


def test_gitlab_keeps_webhook_path_b_but_keeps_bot_identity(stub_cards):
    cfg = rm.get_hosting_provider_config("gitlab")
    assert cfg["webhook_path_b"] is True, "gitlab_v4 的 webhook 必须走路径 B（随机密钥）"
    assert cfg["bot_token"] == "bot-token-gitlab", \
        "bot_token 仍是全局 bot token：协作者邀请 + 回帖凭据（本次修复点）"
    assert cfg["bot_username"] == "gitlab-bot"


def test_gitcode_switches_to_webhook_path_b(stub_cards):
    cfg = rm.get_hosting_provider_config("gitcode")
    assert cfg["webhook_path_b"] is True
    assert cfg["bot_token"] == "bot-token-gitcode"


def test_gitee_keeps_webhook_path_a(stub_cards):
    cfg = rm.get_hosting_provider_config("gitee")
    assert cfg["webhook_path_b"] is False
    assert cfg["bot_token"] == "bot-token-gitee"

def test_db_fields_with_global_bot(monkeypatch):
    import src.domains.mgmt.user.db as _udb
    from src.domains.mgmt.routes.repos import _bot_db_fields

    monkeypatch.setattr(_udb, "get_global_bot_token_for", lambda p: "bot-token")
    monkeypatch.setattr(rm, "resolve_bot_username", lambda p: "grape-bot")
    cfg = rm.get_hosting_provider_config("gitlab")
    tok, name = _bot_db_fields(cfg)
    assert (tok, name) == ("bot-token", "grape-bot")


def test_db_fields_with_user_pat_only(monkeypatch):
    import src.domains.mgmt.user.db as _udb
    from src.domains.mgmt.routes.repos import _bot_db_fields

    monkeypatch.setattr(_udb, "get_global_bot_token_for", lambda p: "")
    monkeypatch.setattr(rm, "resolve_bot_username", lambda p: "grape-bot")
    cfg = rm.get_hosting_provider_config("gitlab")
    assert cfg["webhook_path_b"] is True
    tok, name = _bot_db_fields(cfg)
    assert (tok, name) == ("", ""), "无 bot token 时不得只写 username（会堵死用户身份回帖）"


def test_bot_token_not_stored_when_invite_fell_back(monkeypatch):
    import src.domains.mgmt.user.db as _udb
    from src.domains.mgmt.routes.repos import _bot_db_fields

    monkeypatch.setattr(_udb, "get_global_bot_token_for", lambda p: "project-bot-token")
    monkeypatch.setattr(rm, "resolve_bot_username", lambda p: "project_bot")
    cfg = rm.get_hosting_provider_config("gitlab")
    assert _bot_db_fields(cfg, usable=False) == ("", "")
