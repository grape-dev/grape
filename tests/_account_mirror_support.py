import base64
import os


def configure_crypto(monkeypatch, *, key=True, tmp_path=None):
    from src.kernel import crypto

    monkeypatch.setattr(crypto, "_aesgcm", None)
    monkeypatch.setattr(crypto, "_key", None)
    if key:
        monkeypatch.setenv(
            "GRAPE_DB_ENCRYPTION_KEY",
            base64.urlsafe_b64encode(os.urandom(32)).decode(),
        )
    else:
        monkeypatch.delenv("GRAPE_DB_ENCRYPTION_KEY", raising=False)
        monkeypatch.setattr(crypto, "_CONFIG_DIR", str(tmp_path / "missing-config"))
    return crypto


def disable_crypto(monkeypatch, tmp_path):
    return configure_crypto(monkeypatch, key=False, tmp_path=tmp_path)
