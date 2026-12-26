import os

import pytest
from sqlalchemy import text


@pytest.fixture()
def orm_env(tmp_path, monkeypatch):
    from src.kernel.persistence.engine import get_engine
    get_engine.cache_clear()
    import json as _json
    from src.kernel.session_manager import db_lock, db
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (_json.dumps({"gitee": {"name": "Gitee", "dialect": "github", "host": "gitee.com",
                                    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
                                    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
                                    "webhook_verify": "token_compare", "clone_auth": "basic_password"}}),))
        db.commit()
    invalidate_platform_card_cache()
    from src.api.db_setup import _ensure_platform_storage_columns
    _ensure_platform_storage_columns()
    eng = get_engine()
    yield eng
    get_engine.cache_clear()



def test_s78_engine_poc_sqlite(orm_env):
    from src.kernel.persistence.engine import get_engine
    eng = get_engine()
    from sqlalchemy import text as _t
    with eng.connect() as _c:
        assert _c.execute(_t("SELECT 1")).scalar() == 1
    with eng.begin() as c:
        v = c.execute(text("SELECT 1")).scalar()
    assert v == 1
    with eng.connect() as _c:
        assert _c.execute(_t("SELECT 1")).scalar() == 1



def test_s78_schema_drift_zero(orm_env):
    from src.kernel.persistence.reconcile import schema_drift
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms, get_platform_card
    _dynamic = set()
    for _p in (list_vcs_platforms() or []):
        _c = get_platform_card(_p)
        if _c is None:
            continue
        for _col in (_c.token_storage_field, _c.webhook_token_field):
            if _col:
                _dynamic.add(_col)
    drift = schema_drift(orm_env, dynamic_columns=_dynamic)
    assert not drift, f"schema drift: {drift}"



def test_s78_field_value_reconciliation(orm_env):
    from sqlalchemy import text
    from src.kernel.persistence.repositories import (account_repository,
                                              identity_repository,
                                              managed_repo_repository,
                                              user_credential_repository)
    from src.kernel.persistence.uow import uow
    eng = orm_env
    with eng.begin() as c:
        c.execute(text("INSERT INTO grape_accounts (id, username, password_hash) "
                       "VALUES ('s78-acc-1', 's78u', 'ph')"))
        c.execute(text("INSERT INTO external_identities (id, grape_user_id, provider, external_id, external_login, access_token) "
                       "VALUES ('s78-ei-1', '1', 'gitee', 'ext1', 'gl', 'tk')"))
        c.execute(text("INSERT INTO user_credentials (id, user_id, provider, config_json) "
                       "VALUES ('s78-uc-1', '1', 'gitee', '{\"k\":\"v\"}')"))
        c.execute(text("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_secret) VALUES ('gitee:o/r', 'o', 'r', 'o/r', 'sec')"))
    with uow() as s:
        a = account_repository.get_by_username(s, "s78u")
        i = identity_repository.get_by_platform(s, "gitee", "ext1")
        cr = user_credential_repository.get(s, 1, "gitee")
        mr = managed_repo_repository.get(s, "gitee:o/r")
    assert a and a.username == "s78u"
    assert i and i.access_token == "tk" and i.provider == "gitee"
    assert cr and cr.config_json == '{"k":"v"}'
    assert mr and mr.webhook_secret == "sec" and mr.full_name == "o/r"



def test_s78_uow_commit_and_rollback(orm_env):
    from sqlalchemy import text
    from src.kernel.persistence.uow import uow
    eng = orm_env
    with uow() as s:
        s.execute(text("INSERT INTO grape_accounts (username, password_hash) VALUES ('u_ok', 'x')"))
    with pytest.raises(RuntimeError), uow() as s:
        s.execute(text("INSERT INTO grape_accounts (username, password_hash) VALUES ('u_bad', 'x')"))
        raise RuntimeError("boom")
    with eng.begin() as c:
        names = [r[0] for r in c.execute(text("SELECT username FROM grape_accounts"))]
    assert "u_ok" in names and "u_bad" not in names



def test_s78_repo_return_shape_guard():
    from src.kernel.persistence.reconcile import return_shape_guard
    assert not return_shape_guard(), "ORM 实体穿透仓储边界"


def test_s78_sensitive_repr_masked(orm_env):
    from src.kernel.persistence.models import (AccountModel, ExternalIdentityModel,
                                        ManagedRepoModel)
    a = AccountModel(username="u", password_hash="PLAINTEXT_HASH")
    r = repr(a)
    assert "PLAINTEXT_HASH" not in r
    i = ExternalIdentityModel(access_token="SECRET_TOKEN", refresh_token="REFRESH_SECRET")
    assert "SECRET_TOKEN" not in repr(i) and "REFRESH_SECRET" not in repr(i)
    m = ManagedRepoModel(webhook_secret="HOOK_SECRET")
    assert "HOOK_SECRET" not in repr(m)


def test_s78_orm_switch_retired():
    import src.kernel.persistence.repositories as _repos
    assert not hasattr(_repos, "orm_enabled"), "GRAPE_PERSISTENCE_ORM 开关必须已退役"
