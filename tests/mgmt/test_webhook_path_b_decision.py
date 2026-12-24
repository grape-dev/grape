from __future__ import annotations

import pytest

from src.domains.mgmt.user.repo_manager import resolve_use_path_b


@pytest.mark.parametrize(
    "cfg,bot_token,expected",
    [
        ({"webhook_path_b": True}, "bot-token-abc", True),
        ({"webhook_path_b": True}, "", True),
        ({}, "bot-token-abc", False),
        ({"webhook_path_b": False}, "bot-token-abc", False),
        ({}, "", True),
        ({"webhook_path_b": False}, None, True),
        (None, "bot-token-abc", False),
    ],
)
def test_resolve_use_path_b(cfg, bot_token, expected):
    assert resolve_use_path_b(cfg, bot_token) is expected


def test_all_hosting_entries_share_one_decision():
    import inspect

    from src.domains.mgmt.routes import repos as repos_mod

    src = inspect.getsource(repos_mod)
    assert src.count("resolve_use_path_b(") >= 3
    assert "bool(_hcfg.get(\"webhook_path_b\")) or not" not in src
    assert "bool(_cfg.get(\"webhook_path_b\")) or not" not in src


def test_create_entry_uses_user_token_on_path_b():
    import inspect

    from src.domains.mgmt.routes import repos as repos_mod

    src = inspect.getsource(repos_mod.create_new_repo)
    assert "api_token if _use_path_b else (_create_global_bot_token or api_token)" in src
