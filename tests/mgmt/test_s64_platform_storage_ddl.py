import json
import uuid

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


def _cols(table="managed_repos"):
    with db_lock:
        cols = [r[1] for r in db.cursor().execute(f"PRAGMA table_info({table})").fetchall()]
        db.commit()
    return set(cols)


def _drop_col(col):
    with db_lock:
        try:
            db.cursor().execute(f"ALTER TABLE managed_repos DROP COLUMN {col}")
        except Exception:
            pass
        db.commit()


def _row(repo_key):
    with db_lock:
        r = db.cursor().execute("SELECT * FROM managed_repos WHERE repo_key=?", (repo_key,)).fetchone()
        cols = [c[1] for c in db.cursor().execute("PRAGMA table_info(managed_repos)").fetchall()]
        db.commit()
        return dict(zip(cols, r)) if r else None



def test_s64_ensure_columns_adds_gitee(gitee_card):
    from src.api.db_setup import _ensure_platform_storage_columns
    _drop_col("bot_gitee_token")
    _drop_col("gitee_webhook_token")
    assert "bot_gitee_token" not in _cols()
    _ensure_platform_storage_columns()
    assert "bot_gitee_token" in _cols()
    assert "gitee_webhook_token" in _cols()
    _ensure_platform_storage_columns()
    cols = _cols()
    assert "bot_gitee_token" in cols and "gitee_webhook_token" in cols


def test_s64_ensure_columns_no_card_noop():
    from src.api.db_setup import _ensure_platform_storage_columns
    before = _cols()
    _ensure_platform_storage_columns()
    assert "bot_foo_token" not in _cols()
    assert before == _cols()



def test_s64_add_managed_repo_extra_columns(gitee_card):
    from src.domains.mgmt.user import db as udb
    from src.domains.mgmt.user.db import get_repo_credential_value
    from src.api.db_setup import _ensure_platform_storage_columns
    _ensure_platform_storage_columns()
    rk = "gitee:acme/s64web%s" % uuid.uuid4().hex[:4]
    try:
        ok = udb.add_managed_repo(rk, "acme", rk.split("/")[-1],
                                  **{"bot_gitee_token": "bt", "gitee_webhook_token": "wt"})
        assert ok is True
        row = _row(rk)
        assert row["bot_gitee_token"] == ""
        assert row["gitee_webhook_token"] == ""
        assert row["bot_gitcode_token"] == ""
        assert get_repo_credential_value(rk, "bot") == "bt"
        assert get_repo_credential_value(rk, "webhook") == "wt"
        ok = udb.add_managed_repo(rk, "acme", rk.split("/")[-1],
                                  **{"bot_gitee_token": "bt2"})
        assert ok is True
        assert get_repo_credential_value(rk, "bot") == "bt2"
        assert get_repo_credential_value(rk, "webhook") == "wt"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.commit()


def test_s64_add_managed_repo_rejects_illegal_column():
    from src.domains.mgmt.user import db as udb
    rk = "gitee:acme/bad%s" % uuid.uuid4().hex[:4]
    try:
        with pytest.raises(ValueError):
            udb.add_managed_repo(rk, "acme", "bad", **{"bot_gitee_token; DROP TABLE x": "v"})
        assert _row(rk) is None
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.commit()


def test_s64_add_managed_repo_no_extras_parity():
    from src.domains.mgmt.user import db as udb
    from src.domains.mgmt.user.db import get_repo_credential_value
    rk = "gitcode:acme/s64p%s" % uuid.uuid4().hex[:4]
    try:
        assert udb.add_managed_repo(rk, "acme", rk.split("/")[-1],
                                    webhook_id=5, bot_gitcode_token="bt",
                                    gitcode_webhook_token="wt") is True
        row = _row(rk)
        assert row["webhook_id"] == 5
        assert row["bot_gitcode_token"] == ""
        assert get_repo_credential_value(rk, "bot") == "bt"
        assert get_repo_credential_value(rk, "webhook") == "wt"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.commit()


def test_s64_columns_created_on_every_boot(gitee_card):
    import sqlite3
    _drop_col("bot_gitee_token")
    _drop_col("gitee_webhook_token")
    assert "bot_gitee_token" not in _cols()
    from src.api.db_setup import init_database
    init_database()
    assert "bot_gitee_token" in _cols(), (
        "gitee 卡注册后 init_database 启动未补派生列（盖章库跳过迁移段）")
    assert "gitee_webhook_token" in _cols()
