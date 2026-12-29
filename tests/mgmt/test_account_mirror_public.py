import sqlite3

from tests._account_mirror_support import (
    configure_crypto as _configure_crypto,
    disable_crypto as _disable_crypto,
)


def test_mgmt_public_source_and_prepare_helpers(monkeypatch, tmp_path):
    _configure_crypto(monkeypatch)
    from src.domains.mgmt import public as mgmt_public
    from src.kernel import account_mirror_fields as fields
    from src.kernel import crypto

    src = sqlite3.connect(":memory:")
    src.execute(
        "CREATE TABLE grape_accounts (id TEXT PRIMARY KEY, username TEXT, email TEXT, "
        "email_source TEXT, password_hash TEXT, nickname TEXT, avatar_url TEXT, "
        "status INTEGER, token_version INTEGER, email_verified INTEGER, "
        "email_is_placeholder INTEGER, created_by_oauth INTEGER, last_active_at TEXT, "
        "last_login_at TEXT, created_at TEXT, updated_at TEXT)"
    )
    src.execute(
        "INSERT INTO grape_accounts (id, username, email, password_hash, status, "
        "token_version, nickname) VALUES "
        "('u1','alice','alice@example.com','secret-hash',1,0,'alice-nick')"
    )
    src.execute(
        "INSERT INTO grape_accounts (id, username, email, password_hash, status, "
        "token_version, nickname) VALUES "
        "('u2','bob','bob@example.com','bob-hash',1,0,'bob-nick')"
    )
    snapshot = mgmt_public.read_grape_accounts_mirror_source(src.cursor)
    assert snapshot["ids"] == ["u1", "u2"]
    assert "password_hash" in snapshot["columns"]
    prepared = mgmt_public.prepare_grape_accounts_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="runtime"
    )
    assert prepared["status"] == "ok"
    assert prepared["read"] == 2
    assert prepared["skipped"] == 0 and prepared["failed"] == 0
    assert len(prepared["rows"]) == 2
    for row in prepared["rows"]:
        assert "password_hash" not in row
        assert row["email"].startswith(crypto.MIRROR_ENC_PREFIX)
        assert "example.com" not in row["email"]
    assert fields.reveal_mirrored_email(
        "runtime", "u1", prepared["rows"][0]["email"]
    ) == "alice@example.com"
    plain = mgmt_public.prepare_grape_accounts_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="runtime", protect=False
    )
    assert plain["status"] == "ok"
    assert plain["rows"][0]["email"] == "alice@example.com"
    assert all("password_hash" not in row for row in plain["rows"])
    unknown = mgmt_public.prepare_grape_accounts_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="unknown"
    )
    assert unknown["status"] == "error"
    assert unknown["rows"] == []
    assert unknown["errors"][0]["reason"] == "unknown_target_domain"
    assert "read_grape_accounts_mirror_source" in mgmt_public.__all__
    assert "prepare_grape_accounts_mirror_rows" in mgmt_public.__all__

    _disable_crypto(monkeypatch, tmp_path)
    degraded = mgmt_public.prepare_grape_accounts_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="insight"
    )
    assert degraded["status"] == "degraded"
    assert degraded["rows"] == []
    assert degraded["skipped"] == 2 and degraded["failed"] == 2
    assert all(
        err["reason"] == "encryption_unavailable"
        for err in degraded["errors"]
    )
