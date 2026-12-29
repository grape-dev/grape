import json

import pytest

from tests._account_mirror_support import configure_crypto as _configure_crypto


def test_email_encryption_roundtrip_random_nonce_and_aad_separation(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    aad = crypto.mirror_aad("runtime", "acc-1", "email", "field")
    first = crypto.encrypt_field("alice@example.com", aad=aad)
    second = crypto.encrypt_field("alice@example.com", aad=aad)
    assert first != second
    assert first.startswith(crypto.MIRROR_ENC_PREFIX)
    assert crypto.decrypt_field(first, aad=aad) == "alice@example.com"
    assert crypto.decrypt_field(second, aad=aad) == "alice@example.com"

    wrong_aads = [
        crypto.mirror_aad("insight", "acc-1", "email", "field"),
        crypto.mirror_aad("runtime", "acc-2", "email", "field"),
        crypto.mirror_aad("runtime", "acc-1", "email", "pre_image"),
        crypto.mirror_aad("runtime", "acc-1", "username", "field"),
    ]
    for wrong in wrong_aads:
        assert wrong != aad
        with pytest.raises(ValueError):
            crypto.decrypt_field(first, aad=wrong)


def test_protect_mirror_row_encrypts_prefix_like_email_and_drops_password_hash(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    assert "password_hash" not in fields.ACCOUNT_COLUMNS
    plaintext = "enc:mirror:v1:looks-like-ciphertext"
    protected = fields.protect_mirror_row(
        "runtime",
        "u1",
        {
            "id": "u1",
            "username": "alice",
            "email": plaintext,
            "password_hash": "hash-plaintext",
            "status": 1,
            "unknown_column": "drop",
        },
    )
    assert "password_hash" not in protected
    assert "unknown_column" not in protected
    assert protected["email"] != plaintext
    assert protected["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    assert fields.reveal_mirrored_email(
        "runtime", "u1", protected["email"]
    ) == plaintext
    with pytest.raises(ValueError):
        fields.reveal_mirrored_email("insight", "u1", protected["email"])
    with pytest.raises(ValueError):
        fields.reveal_mirrored_email("runtime", "u2", protected["email"])


def test_pre_image_seals_email_and_is_bound_to_domain_and_row(monkeypatch):
    _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    plaintext = "enc:mirror:v1:local-prefix-like"
    original = {
        "id": "overlap",
        "username": "local_user",
        "email": plaintext,
        "password_hash": "local-hash",
        "token_version": 7,
        "status": 1,
    }
    raw = fields.encode_pre_image("runtime", "overlap", original)
    sealed = json.loads(raw)
    assert sealed["email"] != plaintext
    assert sealed["email"].startswith("enc:mirror:v1:")
    assert "local-hash" not in raw
    decoded = fields.decode_pre_image("runtime", "overlap", raw)
    assert decoded["email"] == plaintext
    assert decoded["username"] == "local_user"
    assert decoded["token_version"] == 7
    assert "password_hash" not in decoded
    assert fields.decode_pre_image("insight", "overlap", raw) is None
    assert fields.decode_pre_image("runtime", "other-row", raw) is None
    assert fields.decode_pre_image("runtime", "overlap", "{broken") is None
    assert fields.decode_pre_image(
        "runtime", "overlap", json.dumps({"email": "plain@example.com"})
    ) is None


def test_prepare_mirror_rows_missing_key_fail_closed(monkeypatch, tmp_path):
    _configure_crypto(monkeypatch, key=False, tmp_path=tmp_path)
    from src.kernel import account_mirror_fields as fields

    columns = ["id", "username", "email", "password_hash"]
    rows = [("u1", "alice", "alice@example.com", "hash-secret")]
    prepared, errors, skipped = fields.prepare_mirror_rows(
        columns, rows, domain="runtime"
    )
    assert prepared == []
    assert skipped == 1
    assert errors == [{"id": "u1", "reason": "encryption_unavailable"}]

    dry_rows, dry_errors, dry_skipped = fields.prepare_mirror_rows(
        columns, rows, domain="runtime", protect=False
    )
    assert dry_skipped == 0 and dry_errors == []
    assert dry_rows == [
        {
            "id": "u1",
            "username": "alice",
            "email": "alice@example.com",
        }
    ]
    assert "password_hash" not in dry_rows[0]


def test_prepare_mirror_rows_classifies_other_protect_errors_separately(monkeypatch):
    _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    original_protect = fields.protect_mirror_row

    def flaky_protect(domain, row_id, values):
        if row_id == "bad":
            raise RuntimeError("unexpected protect failure")
        return original_protect(domain, row_id, values)

    monkeypatch.setattr(fields, "protect_mirror_row", flaky_protect)
    prepared, errors, skipped = fields.prepare_mirror_rows(
        ["id", "email", "password_hash"],
        [
            ("good", "good@example.com", "hash-good"),
            ("bad", "bad@example.com", "hash-bad"),
        ],
        domain="runtime",
    )
    assert [row["id"] for row in prepared] == ["good"]
    assert skipped == 1
    assert errors == [{"id": "bad", "reason": "protect_failed:RuntimeError"}]
    assert "password_hash" not in prepared[0]
    assert "bad@example.com" not in json.dumps(prepared)