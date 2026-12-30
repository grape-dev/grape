import base64
import json
import os

import pytest

from tests._account_mirror_support import configure_crypto as _configure_crypto


def test_encrypt_field_uses_random_nonce_aes_gcm_and_binds_aad(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    aad = crypto.mirror_aad("runtime", "u1", "email", "field")
    assert aad == f"{crypto.MIRROR_AAD_CONTEXT}field:runtime:u1:email"
    assert crypto.mirror_aad("insight", "u2", "email", "pre_image") == (
        f"{crypto.MIRROR_AAD_CONTEXT}pre_image:insight:u2:email"
    )
    ct1 = crypto.encrypt_field("alice@example.com", aad=aad)
    ct2 = crypto.encrypt_field("alice@example.com", aad=aad)
    assert ct1 != ct2
    assert ct1.startswith(crypto.MIRROR_ENC_PREFIX)
    assert "alice@example.com" not in ct1
    raw = base64.urlsafe_b64decode(ct1[len(crypto.MIRROR_ENC_PREFIX):])
    assert len(raw) == crypto.GCM_NONCE_BYTES + len(b"alice@example.com") + 16
    assert crypto.GCM_NONCE_BYTES == 12
    assert crypto.decrypt_field(ct1, aad=aad) == "alice@example.com"
    for other in (
        crypto.mirror_aad("insight", "u1", "email", "field"),
        crypto.mirror_aad("runtime", "u2", "email", "field"),
        crypto.mirror_aad("runtime", "u1", "email", "pre_image"),
        crypto.mirror_aad("runtime", "u1", "username", "field"),
    ):
        with pytest.raises(ValueError):
            crypto.decrypt_field(ct1, aad=other)
    body = ct1[len(crypto.MIRROR_ENC_PREFIX):]
    tampered = ct1[:len(crypto.MIRROR_ENC_PREFIX)] + body[:5] + (
        "A" if body[5] != "A" else "B"
    ) + body[6:]
    with pytest.raises(ValueError):
        crypto.decrypt_field(tampered, aad=aad)
    with pytest.raises(ValueError):
        crypto.decrypt_field("plain@example.com", aad=aad)


def test_protect_mirror_row_encrypts_email_only_and_drops_password_hash(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    values = {
        "id": "u1",
        "username": "alice",
        "email": "enc:mirror:v1:plaintext-that-looks-encrypted",
        "password_hash": "secret-hash",
        "status": 1,
        "unknown": "x",
    }
    out = fields.protect_mirror_row("runtime", "u1", values)
    assert "password_hash" not in out
    assert "unknown" not in out
    assert out["id"] == "u1"
    assert out["username"] == "alice"
    assert out["status"] == 1
    assert out["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    assert out["email"] != values["email"]
    assert "plaintext-that-looks-encrypted" not in out["email"]
    assert fields.reveal_mirrored_email("runtime", "u1", out["email"]) == (
        "enc:mirror:v1:plaintext-that-looks-encrypted"
    )
    with pytest.raises(ValueError):
        fields.reveal_mirrored_email("insight", "u1", out["email"])
    with pytest.raises(ValueError):
        fields.reveal_mirrored_email("runtime", "u2", out["email"])
    empty = fields.protect_mirror_row("runtime", "u1", {"id": "u1", "email": ""})
    assert empty["email"] == ""
    assert fields.reveal_mirrored_email("runtime", "u1", "") == ""
    assert fields.reveal_mirrored_email("runtime", "u1", None) is None
    assert "password_hash" not in fields.ACCOUNT_COLUMNS


def test_pre_image_roundtrip_seals_email_and_rejects_invalid_values(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    original = {
        "username": "local",
        "email": "local@example.com",
        "password_hash": "local-hash",
        "token_version": 7,
    }
    raw = fields.encode_pre_image("runtime", "overlap", original)
    assert "local@example.com" not in raw
    assert "local-hash" not in raw
    sealed = json.loads(raw)
    assert "password_hash" not in sealed
    assert sealed["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    with pytest.raises(ValueError):
        crypto.decrypt_field(
            sealed["email"],
            aad=crypto.mirror_aad("runtime", "overlap", "email", "field"),
        )
    assert fields.decode_pre_image("runtime", "overlap", raw) == {
        "username": "local",
        "email": "local@example.com",
        "token_version": 7,
    }
    assert fields.decode_pre_image("runtime", "other", raw) is None
    assert fields.decode_pre_image("runtime", "overlap", "{broken") is None
    assert fields.decode_pre_image("runtime", "overlap", "") is None
    assert fields.decode_pre_image("runtime", "overlap", json.dumps({"bogus": 1})) is None
    with pytest.raises(ValueError):
        fields.open_pre_image(
            "runtime", "overlap", {"email": "plain@example.com"}
        )
    with pytest.raises(ValueError):
        fields.open_pre_image(
            "runtime", "overlap", {"email": sealed["email"], "bogus": "x"}
        )
    with pytest.raises(ValueError):
        fields.open_pre_image("runtime", "overlap", ["not", "a", "dict"])


def test_prepare_mirror_rows_missing_or_invalid_key_uses_encryption_unavailable(
        monkeypatch, tmp_path):
    from src.kernel import account_mirror_fields as fields
    from src.kernel import crypto

    monkeypatch.delenv("GRAPE_DB_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(crypto, "_CONFIG_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(crypto, "_aesgcm", None)
    monkeypatch.setattr(crypto, "_key", None)
    rows, errors, skipped = fields.prepare_mirror_rows(
        ["id", "email", "username"],
        [("u1", "alice@example.com", "alice"), ("", "", "")],
        domain="runtime",
    )
    assert rows == []
    assert skipped == 2
    assert errors == [
        {"id": "u1", "reason": "encryption_unavailable"},
        {"id": "", "reason": "missing_id"},
    ]
    with pytest.raises(crypto.EncryptionKeyUnavailable):
        fields.protect_mirror_row("runtime", "u1", {"id": "u1", "email": "a@example.com"})
    for bad_key in ("not-valid-base64!!", base64.urlsafe_b64encode(b"short").decode()):
        monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY", bad_key)
        monkeypatch.setattr(crypto, "_aesgcm", None)
        monkeypatch.setattr(crypto, "_key", None)
        with pytest.raises(crypto.EncryptionKeyUnavailable):
            fields.protect_mirror_row(
                "runtime", "u1", {"id": "u1", "email": "a@example.com"}
            )


def test_prepare_mirror_rows_config_error_gets_separate_reason(monkeypatch, tmp_path):
    from src.kernel import account_mirror_fields as fields
    from src.kernel import crypto

    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "crypto.json"
    cfg_file.write_text(
        json.dumps(
            {"encryption_key": base64.urlsafe_b64encode(os.urandom(32)).decode()}
        ),
        encoding="utf-8",
    )
    cfg_file.chmod(0o644)
    monkeypatch.delenv("GRAPE_DB_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(crypto, "_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(crypto, "_aesgcm", None)
    monkeypatch.setattr(crypto, "_key", None)
    rows, errors, skipped = fields.prepare_mirror_rows(
        ["id", "email"], [("u1", "alice@example.com")], domain="runtime"
    )
    assert rows == []
    assert skipped == 1
    assert errors[0]["id"] == "u1"
    assert errors[0]["reason"].startswith("protect_failed:")
    assert errors[0]["reason"].endswith("PermissionError")
    assert errors[0]["reason"] != "encryption_unavailable"


def test_prepare_mirror_rows_isolates_failing_row_and_keeps_valid_rows(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    real_protect = fields.protect_mirror_row

    def flaky(domain, row_id, values):
        if row_id == "bad":
            raise ValueError("encoding failure")
        return real_protect(domain, row_id, values)

    monkeypatch.setattr(fields, "protect_mirror_row", flaky)
    rows, errors, skipped = fields.prepare_mirror_rows(
        ["id", "email"],
        [("good", "g@example.com"), ("bad", "b@example.com"), ("", "")],
        domain="runtime",
    )
    assert [row["id"] for row in rows] == ["good"]
    assert rows[0]["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    assert skipped == 2
    assert errors == [
        {"id": "bad", "reason": "protect_failed:ValueError"},
        {"id": "", "reason": "missing_id"},
    ]


def test_prepare_mirror_rows_protect_false_skips_crypto_and_password_hash(
        monkeypatch, tmp_path):
    from src.kernel import account_mirror_fields as fields
    from src.kernel import crypto

    monkeypatch.delenv("GRAPE_DB_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(crypto, "_CONFIG_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(crypto, "_aesgcm", None)
    monkeypatch.setattr(crypto, "_key", None)
    rows, errors, skipped = fields.prepare_mirror_rows(
        ["id", "username", "email", "password_hash"],
        [("u1", "alice", "alice@example.com", "secret-hash")],
        domain="runtime",
        protect=False,
    )
    assert rows == [
        {"id": "u1", "username": "alice", "email": "alice@example.com"}
    ]
    assert errors == []
    assert skipped == 0