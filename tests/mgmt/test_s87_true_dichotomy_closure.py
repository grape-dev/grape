import json

import pytest

from src.kernel.session_manager import db, db_lock



def test_s87_no_platform_comparison_token_resolver():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent.parent / "src/token_resolver.py").read_text()
    for pat in ('== "github"', '!= "github"', '== "gitcode"', '!= "gitcode"',
                '== "gitee"', '== "gitlab"'):
        assert pat not in src, f"token_resolver 残留平台比较: {pat}"


def test_s87_no_platform_comparison_feedback_converter():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent.parent / "src/api/feedback_issue_converter.py").read_text()
    assert '== "github"' not in src and '== "gitcode"' not in src


def test_s87_no_platform_comparison_grape_auth():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent.parent / "src/domains/mgmt/routes/grape_auth.py").read_text()
    assert '== "github"' not in src, "grape_auth 残留 github 特判（读回校验应全渠道）"



def test_s87_global_bot_usernames_for_provider():
    from src.domains.mgmt.user.db import get_global_bot_usernames_for, _invalidate_global_bot_cache
    with db_lock:
        db.cursor().execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                            "('global_bot_github_username','gh-bot-x')")
        db.cursor().execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                            "('global_bot_usernames','[\"gc-bot-a\",\"gc-bot-b\"]')")
        db.commit()
    _invalidate_global_bot_cache()
    try:
        assert get_global_bot_usernames_for("github") == ["gh-bot-x"]
        assert get_global_bot_usernames_for("gitcode") == ["gc-bot-a", "gc-bot-b"]
        assert get_global_bot_usernames_for("gitee") == ["gc-bot-a", "gc-bot-b"]
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key IN "
                                "('global_bot_github_username','global_bot_usernames')")
            db.commit()
        _invalidate_global_bot_cache()


def test_s87_get_user_platform_token_unified(tmp_path=None):
    from src.domains.mgmt.user import db as udb
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_credentials (user_id, provider, config_json, updated_at) "
            "VALUES (9001, 'gitcode', ?, datetime('now'))",
            (json.dumps({"token": "tok-gc-1"}),))
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_credentials (user_id, provider, config_json, updated_at) "
            "VALUES (9001, 'gitee', ?, datetime('now'))",
            (json.dumps({"token": "tok-gt-1"}),))
        db.commit()
    try:
        assert udb.get_user_platform_token(9001, "gitcode") == "tok-gc-1"
        assert udb.get_user_platform_token(9001, "gitee") == "tok-gt-1"
        assert udb.get_user_gitcode_token(9001) == "tok-gc-1"
        assert udb.get_user_github_token_by_id(9001) == ""
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM user_credentials WHERE user_id=9001")
            db.commit()


def test_s87_oauth_readback_all_providers_shape():
    import pathlib, re
    src = (pathlib.Path(__file__).resolve().parent.parent.parent / "src/domains/mgmt/routes/grape_auth.py").read_text()
    assert "get_grape_account_by_id(account[\"id\"])" in src
    assert 'if provider == "github":' not in src
