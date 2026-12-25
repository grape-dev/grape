from __future__ import annotations

from src.domains.mgmt import public as mgmt_public
from src.domains.mgmt.user import db as user_db


def _wire(monkeypatch, *, platform="", meta="", seed="", migrated="1",
          undecryptable=False):
    monkeypatch.setattr(user_db, "_platform_bot_token", lambda provider: platform)

    def _meta(key):
        if key == "global_bot_token_migrated":
            return migrated
        if key.startswith("global_bot_") and key.endswith("_token"):
            return meta
        return ""

    monkeypatch.setattr(user_db, "get_meta_value", _meta)
    monkeypatch.setattr(user_db, "_bot_seed_value",
                        lambda provider, kind: seed if kind == "token" else "")
    if undecryptable is not None:
        monkeypatch.setattr(user_db, "global_bot_token_decrypt_failed",
                            lambda provider: undecryptable)


def test_source_platform_row_wins_for_new_providers(monkeypatch):
    _wire(monkeypatch, platform="enc-token", meta="meta-token", seed="seed-token")
    assert user_db.global_bot_token_source("gitee") == "platform_row"
    assert user_db.global_bot_token_source("gitlab") == "platform_row"


def test_source_meta_is_provider_derived(monkeypatch):
    _wire(monkeypatch, meta="meta-token")
    assert user_db.global_bot_token_source("gitlab") == "meta"
    assert user_db.global_bot_token_source("gitee") == "meta"
    assert user_db.global_bot_token_source("gitcode") == "meta"


def test_source_file_only_before_migration(monkeypatch):
    _wire(monkeypatch, seed="seed-token", migrated="0")
    assert user_db.global_bot_token_source("gitee") == "file"
    _wire(monkeypatch, seed="seed-token", migrated="1")
    assert user_db.global_bot_token_source("gitee") == "none"


def test_source_none_when_every_chain_empty(monkeypatch):
    _wire(monkeypatch)
    assert user_db.global_bot_token_source("gitlab") == "none"


def test_source_platform_row_undecryptable_is_not_none(monkeypatch):
    _wire(monkeypatch, platform="", undecryptable=True)
    assert user_db.global_bot_token_source("gitlab") == "platform_row_undecryptable"
    assert user_db.global_bot_token_source("gitee") == "platform_row_undecryptable"
    assert "platform_row_undecryptable" in user_db.GLOBAL_BOT_TOKEN_SOURCES


def test_source_undecryptable_row_still_yields_to_meta(monkeypatch):
    _wire(monkeypatch, platform="", meta="meta-token", undecryptable=True)
    assert user_db.global_bot_token_source("gitee") == "meta"


def test_source_matches_token_resolution(monkeypatch):
    _wire(monkeypatch, meta="meta-token")
    monkeypatch.setattr(user_db, "_cached_get_meta", lambda key, file_fallback_fn=None: "meta-token")
    assert user_db.global_bot_token_source("gitee") == "meta"
    assert user_db.get_global_bot_token_for("gitee") == "meta-token"

    _wire(monkeypatch)
    monkeypatch.setattr(user_db, "_cached_get_meta", lambda key, file_fallback_fn=None: "")
    assert user_db.global_bot_token_source("gitee") == "none"
    assert user_db.get_global_bot_token_for("gitee") == ""


def test_public_entry_delegates(monkeypatch):
    _wire(monkeypatch, platform="enc-token")
    assert mgmt_public.global_bot_token_source("gitlab") == "platform_row"
    _wire(monkeypatch)
    assert mgmt_public.global_bot_token_source("gitlab") == "none"

def test_source_uses_the_real_decrypt_failure_predicate(monkeypatch):
    _wire(monkeypatch, platform="", undecryptable=None)
    monkeypatch.setattr(user_db, "_platform_bot_row",
                        lambda provider: {"token_enc": "rotated-out:AAAA:BBBB",
                                          "username": "bot"})

    assert user_db.global_bot_token_source("gitee") == "platform_row_undecryptable"


def test_source_plaintext_platform_row_is_not_reported_as_undecryptable(monkeypatch):
    _wire(monkeypatch, platform="legacy-plaintext-token", undecryptable=None)
    monkeypatch.setattr(user_db, "_platform_bot_row",
                        lambda provider: {"token_enc": "legacy-plaintext-token",
                                          "username": "bot"})

    assert user_db.global_bot_token_source("gitee") == "platform_row"
