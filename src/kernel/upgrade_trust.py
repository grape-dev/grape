from __future__ import annotations

import hashlib
import os
import ssl
from urllib.parse import urlsplit

CA_BUNDLE_ENVS = ("RUNTIME_CA_BUNDLE", "CLOUD_WORKER_CA_BUNDLE")
_TRUTHY = ("1", "true", "yes", "on")


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in _TRUTHY


def ca_bundle_path() -> str:
    for name in CA_BUNDLE_ENVS:
        value = str(os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def insecure_tls_allowed() -> bool:
    return _env_flag("RUNTIME_TLS_INSECURE")


def download_ssl_context() -> "ssl.SSLContext | None":
    if insecure_tls_allowed():
        return ssl._create_unverified_context()
    ca = ca_bundle_path()
    if ca:
        return ssl.create_default_context(cafile=ca)
    return None


def curl_tls_args() -> list[str]:
    if insecure_tls_allowed():
        return ["-k"]
    ca = ca_bundle_path()
    return ["--cacert", ca] if ca else []


def allow_insecure_install_url() -> bool:
    return _env_flag("GRAPE_ALLOW_INSECURE")


def check_install_url(url: str) -> "tuple[bool, str]":
    scheme = str(urlsplit(str(url or "")).scheme or "").strip().lower()
    if scheme == "https":
        return True, ""
    if scheme == "http" and allow_insecure_install_url():
        return True, "insecure_http_allowed"
    return False, ("install script URL must be https (set GRAPE_ALLOW_INSECURE=1 "
                   f"only for local testing); got {scheme or 'missing'} scheme")


def expected_sha256(env_name: str) -> str:
    return str(os.environ.get(env_name) or "").strip().lower()


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256_file(path: str, expected: str) -> "tuple[bool, str]":
    actual = sha256_file(path)
    return actual == str(expected or "").strip().lower(), actual
