import json
import sqlite3

from tests._account_mirror_support import configure_crypto as _configure_crypto

ACCOUNT_DDL = (
    "CREATE TABLE grape_accounts (id TEXT PRIMARY KEY, username TEXT, email TEXT, "
    "email_source TEXT, password_hash TEXT, nickname TEXT, avatar_url TEXT, "
    "status INTEGER, token_version INTEGER, email_verified INTEGER, "
    "email_is_placeholder INTEGER, created_by_oauth INTEGER, last_active_at TEXT, "
    "last_login_at TEXT, created_at TEXT, updated_at TEXT)"
)


def _source_factory(rows):
    path = ":memory:"
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute(ACCOUNT_DDL)
    conn.executemany(
        "INSERT INTO grape_accounts (id, username, email, password_hash, status, "
        "token_version, nickname) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()

    class _Conn:
        def cursor(self):
            return conn.cursor()

    return lambda: _Conn().cursor()


def test_mgmt_prepare_encrypts_email_and_never_mirrors_password_hash(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.domains.mgmt.auth import account_mirror
    from src.kernel import account_mirror_fields as fields

    plaintext = "enc:mirror:v1:prefix-like-plaintext"
    factory = _source_factory([
        ("overlap", "src_user", plaintext, "hash-plaintext", 1, 0, "src-nick"),
        ("only-src", "bob", "bob@example.com", "hash-bob", 1, 0, "bob-nick"),
    ])
    snapshot = account_mirror.read_source_account_rows(factory)
    assert snapshot["ids"] == ["overlap", "only-src"]
    assert "password_hash" in snapshot["columns"]
    first_source = dict(zip(snapshot["columns"], snapshot["rows"][0]))
    assert first_source["password_hash"] == "hash-plaintext"

    prepared = account_mirror.prepare_account_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="runtime", protect=True
    )
    assert prepared["status"] == "ok"
    assert prepared["read"] == 2 and prepared["skipped"] == 0
    assert prepared["errors"] == []
    rows = {row["id"]: row for row in prepared["rows"]}
    assert set(rows) == {"overlap", "only-src"}
    assert "password_hash" not in rows["overlap"]
    assert rows["overlap"]["email"] != plaintext
    assert rows["overlap"]["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    assert fields.reveal_mirrored_email(
        "runtime", "overlap", rows["overlap"]["email"]
    ) == plaintext
    assert "hash-plaintext" not in json.dumps(prepared, default=str)
    assert "hash-bob" not in json.dumps(prepared, default=str)

    raw = account_mirror.prepare_account_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="runtime", protect=False
    )
    raw_by_id = {row["id"]: row for row in raw["rows"]}
    assert raw_by_id["overlap"]["email"] == plaintext
    assert "password_hash" not in raw_by_id["overlap"]

    unknown = account_mirror.prepare_account_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="unknown", protect=True
    )
    assert unknown["status"] == "error"
    assert unknown["rows"] == []
    assert unknown["errors"] == [{"id": "", "reason": "unknown_target_domain"}]


def test_mgmt_prepare_fails_closed_when_encryption_key_unavailable(
    monkeypatch, tmp_path
):
    _configure_crypto(monkeypatch, key=False, tmp_path=tmp_path)
    from src.domains.mgmt.auth import account_mirror

    factory = _source_factory([
        ("overlap", "src_user", "alice@example.com", "hash-plaintext", 1, 0, "src-nick"),
        ("only-src", "bob", "bob@example.com", "hash-bob", 1, 0, "bob-nick"),
    ])
    snapshot = account_mirror.read_source_account_rows(factory)
    prepared = account_mirror.prepare_account_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="insight", protect=True
    )
    assert prepared["status"] == "degraded"
    assert prepared["rows"] == []
    assert prepared["skipped"] == 2 and prepared["failed"] == 2
    assert all(
        err["reason"] == "encryption_unavailable"
        for err in prepared["errors"]
    )
    assert "alice@example.com" not in json.dumps(prepared, default=str)
    assert "hash-plaintext" not in json.dumps(prepared, default=str)


def test_mgmt_public_source_and_prepare_contract(monkeypatch):
    _configure_crypto(monkeypatch)
    from src.domains.mgmt import public as mgmt_public
    from src.kernel import crypto

    factory = _source_factory([
        ("overlap", "src_user", "alice@example.com", "hash-plaintext", 1, 0, "src-nick"),
    ])
    snapshot = mgmt_public.read_grape_accounts_mirror_source(factory)
    assert snapshot["ids"] == ["overlap"]
    prepared = mgmt_public.prepare_grape_accounts_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="insight", protect=True
    )
    assert prepared["status"] == "ok"
    row = prepared["rows"][0]
    assert row["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    assert "password_hash" not in row
    assert "alice@example.com" not in row["email"]
    assert mgmt_public.prepare_grape_accounts_mirror_rows(
        snapshot["columns"], snapshot["rows"], domain="unknown"
    )["errors"][0]["reason"] == "unknown_target_domain"