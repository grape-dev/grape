import base64
import importlib
import json
import os

import pytest


@pytest.fixture()
def crypto_mod(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_DB_ENCRYPTION_KEY", raising=False)
    import src.kernel.crypto as crypto
    crypto = importlib.reload(crypto)
    crypto._CONFIG_DIR = str(tmp_path)
    crypto._aesgcm = None
    return crypto


def _write_key(crypto_mod, key_b64, mode=0o600):
    p = os.path.join(crypto_mod._CONFIG_DIR, "crypto.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"encryption_key": key_b64}, f)
    os.chmod(p, mode)
    return p


def test_missing_key_reports_not_configured(crypto_mod):
    st = crypto_mod.key_status()
    assert st["configured"] is False
    assert st["source"] == ""
    assert "not set" in st["error"]


def test_env_key_is_configured(crypto_mod, monkeypatch):
    monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())
    st = crypto_mod.key_status()
    assert st["configured"] is True
    assert st["source"] == "env"
    assert st["error"] == ""


def test_file_key_is_configured(crypto_mod):
    _write_key(crypto_mod, base64.urlsafe_b64encode(os.urandom(32)).decode())
    st = crypto_mod.key_status()
    assert st["configured"] is True
    assert st["source"] == "file"


def test_open_permissions_fail_closed(crypto_mod):
    _write_key(crypto_mod, base64.urlsafe_b64encode(os.urandom(32)).decode(), mode=0o644)
    st = crypto_mod.key_status()
    assert st["configured"] is False
    assert "permissions too open" in st["error"]


def test_wrong_key_length_rejected(crypto_mod):
    _write_key(crypto_mod, base64.urlsafe_b64encode(os.urandom(16)).decode())
    st = crypto_mod.key_status()
    assert st["configured"] is False
    assert "32 bytes" in st["error"]


def test_status_matches_encrypt_roundtrip(crypto_mod):
    _write_key(crypto_mod, base64.urlsafe_b64encode(os.urandom(32)).decode())
    assert crypto_mod.key_status()["configured"] is True
    enc = crypto_mod.encrypt("probe-secret")
    assert crypto_mod.decrypt(enc) == "probe-secret"


def test_corrupt_file_reports_unreadable(crypto_mod):
    p = os.path.join(crypto_mod._CONFIG_DIR, "crypto.json")
    with open(p, "w", encoding="utf-8") as f:
        f.write("{not-json")
    os.chmod(p, 0o600)
    st = crypto_mod.key_status()
    assert st["configured"] is False
    assert "unreadable" in st["error"]


def test_invalid_base64_reports_encoding_error(crypto_mod):
    _write_key(crypto_mod, "not-base64-@@@")
    st = crypto_mod.key_status()
    assert st["configured"] is False
    assert "base64url" in st["error"]
