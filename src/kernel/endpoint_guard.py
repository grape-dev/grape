from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from src.kernel.env_values import env_float

MAX_TIMEOUT_SEC = 10.0
DEFAULT_TIMEOUT_SEC = 8.0


def default_timeout_sec() -> float:
    return env_float("ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC, minimum=1.0)


def max_timeout_sec() -> float:
    return env_float("ENDPOINT_GUARD_MAX_TIMEOUT_SEC", MAX_TIMEOUT_SEC, minimum=1.0)

CODE_REQUIRED = "endpoint_required"
CODE_INVALID = "endpoint_invalid"
CODE_SCHEME = "endpoint_scheme_not_allowed"
CODE_HOST = "endpoint_host_required"
CODE_USERINFO = "endpoint_userinfo_not_allowed"
CODE_PORT = "endpoint_port_invalid"
CODE_PRIVATE = "endpoint_private_network"
CODE_DNS = "endpoint_dns_unresolved"
CODE_REDIRECT = "endpoint_redirect_blocked"

_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)


class EndpointGuardError(ValueError):

    def __init__(self, code: str, message: str):
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"{self.code}: {self.message}")


PRIVATE_PROVIDER_ENDPOINT_ENV = "GRAPE_ALLOW_PRIVATE_PROVIDER_ENDPOINT"


def _ip_is_public(addr) -> bool:
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for net in _BLOCKED_NETWORKS:
        if net.version == addr.version and addr in net:
            return False
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def _parse_ip(host: str):
    try:
        return ipaddress.ip_address(str(host).strip().strip("[]"))
    except ValueError:
        return None


def parse_allowed_hosts(hosts) -> tuple[str, ...]:
    if isinstance(hosts, str):
        hosts = hosts.split(",")
    out: list[str] = []
    for item in hosts or ():
        name = str(item or "").strip().strip("[]").rstrip(".").lower()
        if name and name not in out:
            out.append(name)
    return tuple(out)


def _host_is_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    name = str(host or "").strip().strip("[]").rstrip(".").lower()
    return bool(name) and name in allowed_hosts


def _check_host_static(host: str) -> None:
    name = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not name:
        raise EndpointGuardError(CODE_HOST, "endpoint host is required")
    if (name == "localhost" or name.endswith(".localhost")
            or name.endswith(".local")):
        raise EndpointGuardError(
            CODE_PRIVATE, f"endpoint host {name!r} is loopback/local-only")
    addr = _parse_ip(name)
    if addr is not None and not _ip_is_public(addr):
        raise EndpointGuardError(
            CODE_PRIVATE, f"endpoint host {name!r} is a non-public address")


def validate_endpoint_url(url: str, *, allow_http: bool = True,
                          require_public: bool = False) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise EndpointGuardError(CODE_REQUIRED, "endpoint is required")
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise EndpointGuardError(CODE_INVALID, "endpoint is not a valid URL") from exc
    scheme = str(parts.scheme or "").lower()
    if scheme not in ("https", "http"):
        shown = scheme[:16] or "-"
        raise EndpointGuardError(
            CODE_SCHEME,
            f"endpoint scheme {shown!r} is not allowed; use https")
    if scheme == "http" and not allow_http:
        raise EndpointGuardError(
            CODE_SCHEME,
            "http endpoints are disabled; use https or opt in explicitly")
    host = parts.hostname or ""
    if not host:
        raise EndpointGuardError(CODE_HOST, "endpoint host is required")
    if parts.username is not None or parts.password is not None:
        raise EndpointGuardError(
            CODE_USERINFO, "endpoint must not embed userinfo credentials")
    try:
        port = parts.port
    except ValueError as exc:
        raise EndpointGuardError(CODE_PORT, "endpoint port is invalid") from exc
    if port is not None and not 1 <= int(port) <= 65535:
        raise EndpointGuardError(CODE_PORT, "endpoint port is out of range")
    if require_public:
        _check_host_static(host)
    return raw


def validate_provider_endpoint_url(url: str, *, allow_http: bool = True) -> str:
    return validate_endpoint_url(url, allow_http=allow_http, require_public=False)


def assert_public_host(host: str, port: int | None = None) -> list[str]:
    name = str(host or "").strip().strip("[]")
    if not name:
        raise EndpointGuardError(CODE_HOST, "endpoint host is required")
    _check_host_static(name)
    if _parse_ip(name) is not None:
        return [name]
    try:
        infos = socket.getaddrinfo(name, int(port or 443),
                                   proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise EndpointGuardError(
            CODE_DNS, f"endpoint host {name!r} did not resolve") from exc
    answers: list[str] = []
    for info in infos or []:
        raw_ip = str((info[4] or ("",))[0] or "").split("%", 1)[0]
        if not raw_ip:
            continue
        addr = _parse_ip(raw_ip)
        if addr is None:
            raise EndpointGuardError(
                CODE_DNS, f"endpoint host {name!r} resolved to an invalid address")
        if not _ip_is_public(addr):
            raise EndpointGuardError(
                CODE_PRIVATE,
                f"endpoint host {name!r} resolves to a non-public address")
        answers.append(str(addr))
    if not answers:
        raise EndpointGuardError(
            CODE_DNS, f"endpoint host {name!r} did not resolve")
    return answers


@dataclass(frozen=True)
class PinnedTarget:
    """Validated outbound target whose connection is pinned to a resolved IP."""

    url: str
    scheme: str
    host: str
    port: int
    netloc: str
    pinned_ip: str
    request_path: str
    pinned_ips: tuple[str, ...] = ()


_SSL_CONTEXT_CACHE: dict[str, ssl.SSLContext] = {}
_SSL_CONTEXT_LOCK = threading.Lock()


def default_ssl_context() -> ssl.SSLContext:
    ca = (os.environ.get("REQUESTS_CA_BUNDLE")
          or os.environ.get("CURL_CA_BUNDLE") or "")
    key = ca if ca and os.path.isfile(ca) else ""
    with _SSL_CONTEXT_LOCK:
        ctx = _SSL_CONTEXT_CACHE.get(key)
        if ctx is None:
            ctx = ssl.create_default_context(cafile=key) if key else ssl.create_default_context()
            _SSL_CONTEXT_CACHE[key] = ctx
        return ctx


def _resolve_host_answers(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise EndpointGuardError(
            CODE_DNS, f"endpoint host {host!r} did not resolve") from exc
    answers: list[str] = []
    for info in infos or []:
        sockaddr = info[4] if len(info) > 4 else ()
        raw_ip = str((sockaddr or ("",))[0] or "").split("%", 1)[0]
        if raw_ip:
            answers.append(raw_ip)
    if not answers:
        raise EndpointGuardError(CODE_DNS, f"endpoint host {host!r} did not resolve")
    return answers


def resolve_pinned_target(url: str, *, allow_http: bool = True,
                          allow_private: bool = False,
                          allowed_hosts=()) -> PinnedTarget:
    allowed = parse_allowed_hosts(allowed_hosts)
    host_hint = ""
    try:
        host_hint = urlsplit(str(url or "").strip()).hostname or ""
    except ValueError:
        host_hint = ""
    allow_private_answers = allow_private or _host_is_allowed(host_hint, allowed)
    raw = validate_endpoint_url(
        url, allow_http=allow_http, require_public=not allow_private_answers)
    parts = urlsplit(raw)
    scheme = str(parts.scheme or "").lower()
    host = parts.hostname or ""
    port = parts.port or (443 if scheme == "https" else 80)
    if allow_private_answers:
        answers = _resolve_host_answers(host, port)
    else:
        answers = assert_public_host(host, port)
    unique: list[str] = []
    for addr in answers:
        if addr not in unique:
            unique.append(addr)
    pinned_ip = unique[0]
    request_path = parts.path or "/"
    if parts.query:
        request_path += "?" + parts.query
    return PinnedTarget(
        url=raw, scheme=scheme, host=host, port=int(port),
        netloc=parts.netloc, pinned_ip=pinned_ip, request_path=request_path,
        pinned_ips=tuple(unique))


def _pinned_addresses(pinned_ip) -> tuple[str, ...]:
    if isinstance(pinned_ip, str):
        return (pinned_ip,)
    return tuple(pinned_ip)


def _connect_pinned(addresses: tuple[str, ...], port: int, timeout):
    deadline = None
    if (timeout is not None
            and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT
            and timeout > 0):
        deadline = time.monotonic() + float(timeout)
    last_error = None
    for addr in addresses:
        attempt_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = socket.timeout("endpoint connect timed out")
                break
            attempt_timeout = remaining
        try:
            return socket.create_connection((addr, port), timeout=attempt_timeout)
        except OSError as exc:
            last_error = exc
    if last_error is None:
        last_error = EndpointGuardError(
            CODE_DNS, "endpoint host has no resolvable address")
    raise last_error


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TCP connect to the pinned IP; TLS SNI and cert checks keep the hostname."""

    def __init__(self, pinned_ip, hostname: str, **kwargs):
        super().__init__(pinned_ip if isinstance(pinned_ip, str) else _pinned_addresses(pinned_ip)[0], **kwargs)
        self._pinned_ips = _pinned_addresses(pinned_ip)
        self._pinned_hostname = hostname

    def connect(self):
        sock = _connect_pinned(self._pinned_ips, self.port, self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._pinned_hostname)
        except Exception:
            sock.close()
            raise


class PinnedHTTPConnection(http.client.HTTPConnection):
    """TCP connect to the pinned IP without following redirects."""

    def __init__(self, pinned_ip, **kwargs):
        super().__init__(pinned_ip if isinstance(pinned_ip, str) else _pinned_addresses(pinned_ip)[0], **kwargs)
        self._pinned_ips = _pinned_addresses(pinned_ip)

    def connect(self):
        self.sock = _connect_pinned(self._pinned_ips, self.port, self.timeout)


def open_pinned_connection(target: PinnedTarget, timeout: float | None = None):
    addresses = getattr(target, "pinned_ips", ()) or (target.pinned_ip,)
    if target.scheme == "https":
        return PinnedHTTPSConnection(
            addresses, target.host, port=target.port, timeout=timeout,
            context=default_ssl_context())
    return PinnedHTTPConnection(addresses, port=target.port, timeout=timeout)


def clamp_timeout(timeout: float | None) -> float:
    default = default_timeout_sec()
    cap = max_timeout_sec()
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        value = default
    if value <= 0:
        value = default
    return min(value, cap)


class _NoRedirect(urllib.request.HTTPRedirectHandler):

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise EndpointGuardError(
            CODE_REDIRECT, f"endpoint redirect rejected (status {int(code)})")


def open_no_redirect(request: urllib.request.Request,
                     timeout: float | None = None):
    opener = urllib.request.build_opener(_NoRedirect())
    return opener.open(request, timeout=clamp_timeout(timeout))