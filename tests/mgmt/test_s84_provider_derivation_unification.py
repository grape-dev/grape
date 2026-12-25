import json

import pytest

from src.kernel.session_manager import db, db_lock

GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture(autouse=True)
def _env():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key LIKE 's84%'")
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 's84%'")
        db.commit()
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
    invalidate_platform_card_cache()
    from src.api.db_setup import _ensure_platform_storage_columns
    _ensure_platform_storage_columns()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key LIKE 's84%'")
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 's84%'")
        db.commit()



_INLINE_DERIVATION = '.split(":", 1)[0] if ":" in'


def _module_source(modname: str) -> str:
    import importlib
    import inspect
    return inspect.getsource(importlib.import_module(modname))


def test_s84_no_inline_provider_derivation_token_resolver():
    src = _module_source("src.kernel.token_resolver")
    assert _INLINE_DERIVATION not in src, (
        "token_resolver 存在内联 provider 派生（split(\":\",1)[0]）——"
        "统一走 src.kernel.repo_key.parse_repo_key（S77 语义锚点，D60③）")


def test_s84_no_inline_provider_derivation_user_db():
    src = _module_source("src.domains.mgmt.user.db")
    assert _INLINE_DERIVATION not in src, (
        "user/db 存在内联 provider 派生——统一走 parse_repo_key（D60③）")



def test_s84_bare_key_gitcode_fallback_semantics():
    from src.kernel.repo_key import parse_repo_key
    assert parse_repo_key("owner/repo")[0] == "gitcode"
    assert parse_repo_key("gitee:owner/repo")[0] == "gitee"
    assert parse_repo_key("")[0] == "gitcode"



def test_s84_rc_empty_means_missing_column_fallback():
    from src.domains.mgmt.user.db import get_repo_credential_value
    assert get_repo_credential_value("s84:ghost/repo", "bot") == ""


def test_s84_rc_value_preferred_over_column():
    from src.domains.mgmt.user.db import get_repo_credential_value
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_t_repo_credentials (id, repo_key, cred_type, value) "
            "VALUES ('%s', 's84:p/a', 'bot', 'rc-wins')" % str(__import__("uuid").uuid4()))
        db.commit()
    try:
        assert get_repo_credential_value("s84:p/a", "bot") == "rc-wins"
    finally:
        with db_lock:
            db.cursor().execute(
                "DELETE FROM grape_t_repo_credentials WHERE repo_key='s84:p/a'")
            db.commit()
