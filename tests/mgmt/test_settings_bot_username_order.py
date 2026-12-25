from __future__ import annotations

import pathlib


def test_conflict_check_precedes_both_writes():
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "src/domains/mgmt/routes/settings.py").read_text(encoding="utf-8")
    check = src.index("_assert_bot_username_free((body.bot_username or _verified_login")
    token_write = src.index("update_managed_repo_bot_token(repo_key, token)")
    user_write = src.index("update_managed_repo_bot_username(repo_key, body.bot_username)")
    assert check < token_write < user_write


def test_no_write_before_the_early_check_for_tokenless_updates():
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "src/domains/mgmt/routes/settings.py").read_text(encoding="utf-8")
    tail = src[src.index("if body.bot_username:") :]
    assert "_assert_bot_username_free" in tail
    assert tail.index("_assert_bot_username_free") < tail.index("update_managed_repo_bot_username")
