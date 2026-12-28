"""Issue #4327: stable CA bundle path detection and fallback for upstream HTTPS clients."""
from __future__ import annotations

import os
import ssl

__all__ = [
    "CA_ENV_KEYS",
    "install_env",
    "stable_ca_path",
    "verify_option",
]

CA_ENV_KEYS = ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE")

_SYSTEM_CANDIDATES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/cert.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/pki/tls/cert.pem",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
)


def _existing(path: str | None) -> str:
    value = (path or "").strip()
    return value if value and os.path.isfile(value) else ""


def _certifi_path() -> str:
    try:
        import certifi
        return _existing(certifi.where())
    except Exception:
        return ""


def _ssl_default_path() -> str:
    try:
        paths = ssl.get_default_verify_paths()
    except Exception:
        return ""
    for candidate in (getattr(paths, "cafile", ""), getattr(paths, "openssl_cafile", "")):
        found = _existing(candidate)
        if found:
            return found
    return ""


def stable_ca_path() -> str:
    explicit = _existing(os.environ.get("GRAPE_CA_BUNDLE"))
    if explicit:
        return explicit
    for key in CA_ENV_KEYS:
        found = _existing(os.environ.get(key))
        if found:
            return found
    for candidate in _SYSTEM_CANDIDATES:
        found = _existing(candidate)
        if found:
            return found
    found = _ssl_default_path()
    if found:
        return found
    return _certifi_path()


def install_env() -> list[str]:
    stable = stable_ca_path()
    if not stable:
        return []
    changed: list[str] = []
    for key in CA_ENV_KEYS:
        current = (os.environ.get(key) or "").strip()
        if _existing(current):
            continue
        if current != stable:
            os.environ[key] = stable
            changed.append(key)
    return changed


def verify_option():
    install_env()
    return stable_ca_path() or True