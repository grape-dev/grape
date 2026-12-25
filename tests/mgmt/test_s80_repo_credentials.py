import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture(autouse=True)
def _gitee_card_and_clean():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key LIKE 's80%'")
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 's80%'")
        db.commit()
    invalidate_platform_card_cache()
    from src.api.db_setup import _ensure_platform_storage_columns
    _ensure_platform_storage_columns()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key LIKE 's80%'")
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 's80%'")
        db.commit()
    invalidate_platform_card_cache()


def _rc_rows(repo_key):
    with db_lock:
        return db.cursor().execute(
            "SELECT cred_type, value FROM grape_t_repo_credentials WHERE repo_key=? ORDER BY cred_type",
            (repo_key,)).fetchall()


def test_s80_repo_credentials_table_exists():
    with db_lock:
        cols = [r[1] for r in db.cursor().execute("PRAGMA table_info(grape_t_repo_credentials)")]
    assert {"repo_key", "cred_type", "value", "updated_at"} <= set(cols), cols


def test_s80_add_managed_repo_dual_write():
    from src.domains.mgmt.user.db import add_managed_repo
    assert add_managed_repo("s80:o/r", "o", "r", webhook_id=1,
                            **{"bot_gitee_token": "bt-1", "gitee_webhook_token": "wt-1"})
    rows = dict(_rc_rows("s80:o/r"))
    from src.domains.mgmt.auth.credential_crypto import decrypt
    assert decrypt(rows.get("bot") or "") == "bt-1"
    assert decrypt(rows.get("webhook") or "") == "wt-1"


def test_s80_dual_write_non_platform_columns_no_rows():
    from src.domains.mgmt.user.db import add_managed_repo
    add_managed_repo("s80:o2/r", "o", "r", webhook_id=1, webhook_secret="ws",
                     dev_scene="scene-a")
    rows = dict(_rc_rows("s80:o2/r"))
    assert rows == {}, f"非凭据列不应双写: {rows}"


def test_s80_repo_credential_repository_crud():
    from src.kernel.persistence.uow import uow
    from src.kernel.persistence.repositories import repo_credential_repository as repo
    with uow() as s:
        repo.set(s, "s80:o3/r", "bot", "v1")
        repo.set(s, "s80:o3/r", "webhook", "v2")
    with uow() as s:
        assert repo.get(s, "s80:o3/r", "bot") == "v1"
        pairs = {r.cred_type: r.value for r in repo.list_by_repo(s, "s80:o3/r")}
    assert pairs == {"bot": "v1", "webhook": "v2"}
    with uow() as s:
        repo.delete(s, "s80:o3/r", "bot")
    with uow() as s:
        assert repo.get(s, "s80:o3/r", "bot") is None


def test_s80_backfill_from_columns_idempotent():
    from src.api.db_setup import backfill_repo_credentials_from_columns
    with db_lock:
        _have = {r[1] for r in db.cursor().execute(
            "PRAGMA table_info(managed_repos)").fetchall()}
        for _c in ("bot_gitee_token", "gitee_webhook_token",
                   "bot_gitlab_token", "gitlab_webhook_token"):
            if _c not in _have:
                db.cursor().execute(
                    f"ALTER TABLE managed_repos ADD COLUMN {_c} TEXT DEFAULT ''")
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "bot_gitee_token, gitee_webhook_token) VALUES "
            "('s80:o4/r', 'o', 'r', 'o/r', 'bt-old', 'wt-old')")
        import uuid as _uuid
        db.cursor().execute(
            "INSERT INTO grape_t_repo_credentials (id, repo_key, cred_type, value) "
            "VALUES (?, 's80:o4/r', 'webhook', 'preset')", (str(_uuid.uuid4()),))
        db.commit()
    backfill_repo_credentials_from_columns()
    rows = dict(_rc_rows("s80:o4/r"))
    assert rows.get("bot") == "bt-old"
    assert rows.get("webhook") == "preset"
    backfill_repo_credentials_from_columns()
    assert dict(_rc_rows("s80:o4/r")) == rows
