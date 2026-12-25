from __future__ import annotations

import json
import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL
from src.domains.runtime.vcs.card_sources import (
    BuiltinCardSource,
    FileDirCardSource,
    MetaOverlaySource,
    OwnerTableCardSource,
    PlatformCardAssembler,
)
from src.domains.runtime.vcs.card_projection import JSON_CARD_KEYS, row_to_card_raw
from src.domains.runtime.vcs.platform_card import (
    _DEFAULT_CARDS_RAW,
    build_platform_card,
)
from src.kernel.persistence.models_platform_object import RepoPlatformModel
from src.kernel.persistence.repositories_platform_object import (
    RepoPlatformRepo,
    _column_names,
)

_WEBHOOK_COLS = (
    "webhook_action_map",
    "webhook_body_paths",
    "webhook_content_key_paths",
    "webhook_redact_keys",
    "webhook_object_family_paths",
)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    raw = engine.raw_connection()
    raw.executescript(PLATFORM_OBJECT_DDL)
    raw.commit()
    s = Session(engine)
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


def test_webhook_declarations_are_platform_columns(session):
    cols = _column_names(RepoPlatformModel)
    assert set(_WEBHOOK_COLS) <= cols
    from src.domains.platform import importer

    report = importer.scan_and_apply(session, apply=False)
    assert report.failed == [], "平台配置被整条拒绝: " + "; ".join(report.failed)


def test_config_import_seeds_webhook_declarations_once(session):
    first = {"name": "Gitee", "webhook_action_map": {"issue": {"edit": "issue_updated"}}}
    assert RepoPlatformRepo.upsert_from_config(session, "gitee", first, "h1") == "inserted"
    session.commit()
    row = RepoPlatformRepo.get(session, "gitee")
    assert json.loads(row.webhook_action_map) == {"issue": {"edit": "issue_updated"}}

    row.webhook_action_map = json.dumps({"issue": {"reopen": "issue_reopened"}})
    session.commit()
    second = {"name": "Gitee v2", "webhook_action_map": {"issue": {"edit": "issue_updated"}}}
    RepoPlatformRepo.upsert_from_config(session, "gitee", second, "h2")
    session.commit()
    row = RepoPlatformRepo.get(session, "gitee")
    assert json.loads(row.webhook_action_map) == {"issue": {"reopen": "issue_reopened"}}
    assert row.name == "Gitee v2"

    RepoPlatformRepo.upsert_admin(session, "gitee",
                                  {"webhook_action_map": {"issue": {"label": "issue_labeled"}}})
    session.commit()
    row = RepoPlatformRepo.get(session, "gitee")
    assert json.loads(row.webhook_action_map) == {"issue": {"label": "issue_labeled"}}


def test_projection_decodes_json_columns():
    row = {"provider": "gitee", "webhook_body_paths": '["issue.body"]'}
    out = row_to_card_raw(row, row.keys())
    assert out["webhook_body_paths"] == ["issue.body"]
    assert JSON_CARD_KEYS


def _table_row_with_webhook_map() -> dict:
    return {
        "provider": "gitee", "name": "Gitee", "dialect": "github", "host": "gitee.com",
        "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
        "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
        "webhook_verify": "token_compare", "webhook_dialect": "gitee_v5",
        "pr_head_filter": "bare_ref", "clone_auth": "basic_password",
        "issue_write_form": "owner_param", "branch_create_form": "form",
        "create_repo_options": 1, "bot_username": "gitee_row_bot",
        "webhook_action_map": json.dumps({"issue": {"label": "issue_labeled"}}),
        "webhook_body_paths": json.dumps(["issue.body"]),
    }


def test_platform_card_survives_missing_config_dir(tmp_path):
    assembler = PlatformCardAssembler(
        meta=MetaOverlaySource(lambda: ""),
        file_source=FileDirCardSource(str(tmp_path / "no-such-dir"),
                                      lambda d: pytest.fail("目录缺失不应读文件")),
        builtin=BuiltinCardSource(_DEFAULT_CARDS_RAW),
        fallback_sources=[OwnerTableCardSource(
            read_rows=lambda enabled_only=True: [_table_row_with_webhook_map()],
            ready=lambda: True,
        )],
    )
    cards = assembler.build(builder=build_platform_card, error_type=ValueError)
    card = cards["gitee"]
    assert card.webhook_action_map == {"issue": {"label": "issue_labeled"}}
    assert card.webhook_body_paths == ("issue.body",)
    assert card.bot_username == "gitee_row_bot"
    assert card.webhook_dialect == "gitee_v5"


def test_bot_token_platform_row_is_single_source(monkeypatch):
    from src.domains.mgmt.auth.credential_crypto import encrypt
    from src.domains.mgmt.user import db as udb

    monkeypatch.setattr(udb, "_platform_bot_row",
                        lambda p: {"username": "gitee_bot",
                                   "token_enc": encrypt("plain-token")})
    assert udb.get_global_bot_token_for("gitee") == "plain-token"
    assert udb.get_global_github_bot_token() == "plain-token"


def test_legacy_value_is_seeded_once_into_platform_row(monkeypatch):
    from src.domains.mgmt.user import db as udb

    calls = {}
    monkeypatch.setattr(udb, "_platform_bot_token", lambda p: "")
    monkeypatch.setattr(udb, "_legacy_platform_bot_seed", lambda p, k: "legacy-token")
    monkeypatch.setattr(udb, "_backfill_platform_bot",
                        lambda p, token="", username="": calls.update(
                            {"provider": p, "token": token, "username": username}))
    assert udb.get_global_bot_token_for("gitee") == "legacy-token"
    assert calls == {"provider": "gitee", "token": "legacy-token", "username": ""}


def test_usernames_for_never_falls_back_to_cross_platform_pool(monkeypatch):
    from src.domains.mgmt.user import db as udb

    monkeypatch.setattr(udb, "_platform_bot_row", lambda p: {})
    monkeypatch.setattr(udb, "_legacy_platform_bot_seed", lambda p, k: "")
    monkeypatch.setattr(udb, "_card_bot_username", lambda p: "")
    assert udb.get_global_bot_usernames_for("gitee") == []


def test_get_global_bot_token_for_has_single_legacy_reader(monkeypatch):
    from src.domains.mgmt.user import db as udb

    calls: list = []

    def _spy_cached_get_meta(key, file_fallback_fn=None):
        calls.append(key)
        return "legacy-token"

    monkeypatch.setattr(udb, "_cached_get_meta", _spy_cached_get_meta)
    monkeypatch.setattr(udb, "_backfill_platform_bot", lambda *a, **k: None)

    monkeypatch.setattr(udb, "_platform_bot_row", lambda p: {})
    assert udb.get_global_bot_token_for("gitee") == "legacy-token"
    assert calls == ["global_bot_gitee_token"], (
        f"平台行为空时应且仅应经首次种子读一次 legacy，实际 {calls}")

    calls.clear()
    monkeypatch.setattr(udb, "_platform_bot_row", lambda p: {"token_enc": "enc"})
    monkeypatch.setattr(udb, "_decrypt_repo_secret", lambda v: "row-token")
    assert udb.get_global_bot_token_for("gitee") == "row-token"
    assert calls == [], f"平台行有值时不得回读 legacy，实际 {calls}"

    calls.clear()
    monkeypatch.setattr(udb, "_platform_bot_row", lambda p: {})
    monkeypatch.setattr(
        udb, "get_meta_value",
        lambda k: "meta-token" if str(k).endswith("_token") else "")
    assert udb.global_bot_token_source("gitee") == "meta"
    assert calls == [], f"来源归因不得经 legacy 缓存读口，实际 {calls}"


def test_migration_moves_meta_plaintext_into_platform_row(monkeypatch):
    import src.api.db_setup as db_setup
    from src.domains.mgmt.auth.credential_crypto import decrypt

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_repo_platforms "
                 "(provider TEXT, bot_username TEXT, bot_token_enc TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO grape_t_repo_platforms VALUES ('gitee','','','')")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta (key, value) VALUES ('global_bot_gitee_token', 'GPLAIN')")
    conn.execute("INSERT INTO meta (key, value) VALUES ('global_bot_gitee_username', 'gitee_bot')")
    conn.commit()
    monkeypatch.setattr(db_setup, "_migration_conn", lambda domain, default=None: conn)

    db_setup._fn_seed_platform_bot_from_meta()
    row = conn.execute("SELECT bot_username, bot_token_enc FROM grape_t_repo_platforms "
                       "WHERE provider='gitee'").fetchone()
    assert row[0] == "gitee_bot"
    assert decrypt(row[1]) == "GPLAIN"
    snap_row = conn.execute("SELECT value FROM meta WHERE key='platform_bot_seed_rollback_v1'").fetchone()
    snapshot = json.loads(snap_row[0])
    assert snapshot["gitee"]["bot_token_enc"] == ""
    assert "global_bot_gitee_token" in snapshot["gitee"]["meta_keys"]

    db_setup._fn_seed_platform_bot_from_meta()
    row2 = conn.execute("SELECT bot_username, bot_token_enc FROM grape_t_repo_platforms "
                        "WHERE provider='gitee'").fetchone()
    assert row2 == row


def test_migration_post_check_requires_seed_and_snapshot(monkeypatch):
    import src.api.db_setup as db_setup

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_repo_platforms "
                 "(provider TEXT, bot_username TEXT, bot_token_enc TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO grape_t_repo_platforms VALUES ('gitee','','','')")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta (key, value) VALUES ('global_bot_gitee_token', 'GPLAIN')")
    conn.execute("INSERT INTO meta (key, value) VALUES ('global_bot_gitee_username', 'gitee_bot')")
    conn.commit()
    monkeypatch.setattr(db_setup, "_migration_conn", lambda domain, default=None: conn)

    db_setup._fn_seed_platform_bot_from_meta()
    db_setup._postcheck_seed_platform_bot_from_meta()

    conn.execute("UPDATE grape_t_repo_platforms SET bot_token_enc='' WHERE provider='gitee'")
    conn.commit()
    with pytest.raises(RuntimeError, match="未按 meta 播种"):
        db_setup._postcheck_seed_platform_bot_from_meta()

    conn.execute("UPDATE grape_t_repo_platforms SET bot_token_enc='enc' WHERE provider='gitee'")
    conn.execute("DELETE FROM meta WHERE key='platform_bot_seed_rollback_v1'")
    conn.commit()
    with pytest.raises(RuntimeError, match="回滚快照"):
        db_setup._postcheck_seed_platform_bot_from_meta()


def test_global_bot_token_source_routes_through_legacy_seed(monkeypatch):
    from src.domains.mgmt.user import db as udb

    calls = []

    def _seed(provider, kind, *, use_cache=True, with_source=False):
        calls.append((provider, kind, use_cache, with_source))
        return ("legacy-token", "meta") if with_source else "legacy-token"

    def _no_direct_legacy(*a, **k):
        raise AssertionError("global_bot_token_source 不得自行直读 legacy")

    monkeypatch.setattr(udb, "_platform_bot_token", lambda p: "")
    monkeypatch.setattr(udb, "_legacy_platform_bot_seed", _seed)
    monkeypatch.setattr(udb, "get_meta_value", _no_direct_legacy)
    monkeypatch.setattr(udb, "_bot_seed_value", _no_direct_legacy)

    assert udb.global_bot_token_source("gitee") == "meta"
    assert calls == [("gitee", "token", False, True)]

def test_empty_container_declarations_fall_back_to_file_card():
    from src.domains.runtime.vcs.card_sources import PlatformCardAssembler

    file_card = {
        "webhook_action_map": {"opened": "issue_opened"},
        "webhook_body_paths": ["issue.body"],
        "webhook_content_key_paths": ["comment.id"],
        "token_storage_field": "bot_gitee_token",
    }
    table_row = {
        "webhook_action_map": {},
        "webhook_body_paths": [],
        "webhook_content_key_paths": {},
        "token_storage_field": "",
    }
    merged = PlatformCardAssembler._credential_fields_from_base(table_row, file_card)
    assert merged["webhook_action_map"] == {"opened": "issue_opened"}
    assert merged["webhook_body_paths"] == ["issue.body"]
    assert merged["webhook_content_key_paths"] == ["comment.id"]
    assert merged["token_storage_field"] == "bot_gitee_token"

    table_wins = PlatformCardAssembler._credential_fields_from_base(
        {"webhook_action_map": {"labeled": "issue_labeled"}}, file_card)
    assert table_wins["webhook_action_map"] == {"labeled": "issue_labeled"}
