"""Install-script download trust gates shared by worker auto-upgrade paths.

Two independent worker faces download an install script from the controller and
execute it as root:

- ``src/domains/runtime/engine/agent.py`` (full worker auto-upgrade);
- ``src/domains/runtime/engine/pull_worker.py`` (machine-pool self-upgrade).

Keeping the gates in one kernel module avoids a second, weaker copy: the same
private-CA resolution and sha256 verification apply to both. Kernel level so
neither runtime module has to import the other (or mgmt).

Gates:
- transport: HTTPS by default; plain HTTP is accepted when the worker's
  configured controller base is already HTTP (backward compatibility) or with
  the single explicit ``GRAPE_ALLOW_INSECURE_HTTP=1`` opt-in shared with
  endpoint policy. HTTPS controllers and scheme mismatches stay denied.
- integrity: caller-supplied sha256 pin (env names differ per face). Callers
  decide whether a missing pin is fatal; both worker faces verify the pin when
  present and refuse on mismatch (pull_worker proceeds without a pin over HTTPS,
  matching the full-worker install-script download).
"""
from __future__ import annotations

import hashlib
import os
import ssl
from urllib.parse import urlsplit

# Same env precedence as RuntimeClient._build_tls_arg: a private CA bundle for
# Worker -> mgmt TLS must be honoured by bootstrap downloads too.
CA_BUNDLE_ENVS = ("RUNTIME_CA_BUNDLE", "CLOUD_WORKER_CA_BUNDLE")
_TRUTHY = ("1", "true", "yes", "on")


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in _TRUTHY


def ca_bundle_path() -> str:
    """Configured private CA bundle (empty string when using system trust)."""
    for name in CA_BUNDLE_ENVS:
        value = str(os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def insecure_tls_allowed() -> bool:
    """``RUNTIME_TLS_INSECURE`` test-only escape hatch (verification off)."""
    return _env_flag("RUNTIME_TLS_INSECURE")


def download_ssl_context() -> "ssl.SSLContext | None":
    """urllib SSL context: private CA if configured, else system default.

    ``None`` means "use Python's default verification". A bad CA bundle raises
    from ``ssl.create_default_context``; the caller must surface that instead of
    falling back to an unverified connection.
    """
    if insecure_tls_allowed():
        return ssl._create_unverified_context()  # noqa: S323 - explicit env opt-in only
    ca = ca_bundle_path()
    if ca:
        return ssl.create_default_context(cafile=ca)
    return None


def curl_tls_args() -> list[str]:
    """curl argv matching :func:`download_ssl_context` (agent.py download)."""
    if insecure_tls_allowed():
        return ["-k"]
    ca = ca_bundle_path()
    return ["--cacert", ca] if ca else []


def allow_insecure_install_url() -> bool:
    """Plain-HTTP download opt-in.

    Reuse the platform's existing explicit HTTP switch
    ``GRAPE_ALLOW_INSECURE_HTTP=1`` so operators have only one flag for
    internal/plain-HTTP deployments. The default remains HTTPS-only.
    """
    return _env_flag("GRAPE_ALLOW_INSECURE_HTTP")


def _http_origin(parts) -> "tuple[str, int]":
    port = parts.port
    if port is None:
        port = 80 if parts.scheme.lower() == "http" else 443
    return (str(parts.hostname or "").lower(), int(port))


def check_install_url(url: str, configured_base: str = "") -> "tuple[bool, str]":
    """(allowed, reason). HTTPS always; HTTP only under explicit opt-in or when
    the URL targets the same origin as an HTTP controller base the worker is
    already configured with (backward compatible with plain-HTTP deployments)."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False, "install script URL is not a valid URL"
    scheme = str(parts.scheme or "").strip().lower()
    if scheme == "https":
        return True, ""
    if scheme == "http":
        if allow_insecure_install_url():
            return True, "insecure_http_allowed"
        # A malformed base or an unparsable port must deny, never raise:
        # urlsplit/`.port` raise ValueError on e.g. "http://ctrl:99999".
        try:
            base = urlsplit(str(configured_base or ""))
            same_origin = (str(base.scheme or "").strip().lower() == "http"
                           and _http_origin(parts) == _http_origin(base))
        except ValueError:
            same_origin = False
        if same_origin:
            return True, "insecure_http_matches_controller"
    return False, ("install script URL must be https (or match an explicitly "
                   "configured http controller; set "
                   "GRAPE_ALLOW_INSECURE_HTTP=1 to opt in); "
                   f"got {scheme or 'missing'} scheme")


def expected_sha256(env_name: str) -> str:
    """Normalise the configured pin (lowercase hex; empty = not provided)."""
    return str(os.environ.get(env_name) or "").strip().lower()


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256_file(path: str, expected: str) -> "tuple[bool, str]":
    """(matches, actual). Caller logs/audits and refuses to run on False."""
    actual = sha256_file(path)
    return actual == str(expected or "").strip().lower(), actual
