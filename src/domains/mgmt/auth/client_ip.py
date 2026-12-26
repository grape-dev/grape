from __future__ import annotations

import hmac
import ipaddress
import logging
import os

TRUSTED_PROXY_ENV = "TRUSTED_PROXY_IPS"
PROXY_MARK_ENV = "TRUSTED_PROXY_MARK"
PROXY_MARK_HEADER = "X-Grape-Proxy-Mark"

log = logging.getLogger(__name__)


def trusted_proxies() -> list[str]:
    raw = (os.environ.get(TRUSTED_PROXY_ENV, "") or "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _trusted_networks() -> list:
    nets = []
    for item in trusted_proxies():
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return nets


def _is_trusted(ip: str, nets: list) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in nets)


def get_client_ip(request) -> str:
    if request is None:
        return ""
    client = getattr(request, "client", None)
    peer = (getattr(client, "host", "") or "").strip()
    nets = _trusted_networks()
    if not peer or not nets or not _is_trusted(peer, nets):
        return peer

    mark = (os.environ.get(PROXY_MARK_ENV, "") or "").strip()
    if not mark:
        return peer
    got = (request.headers.get(PROXY_MARK_HEADER, "") or "").strip()
    if not hmac.compare_digest(got.encode("utf-8", "surrogateescape"),
                               mark.encode("utf-8", "surrogateescape")):
        return peer

    forwarded = (request.headers.get("X-Forwarded-For", "") or "")
    hops = []
    for part in forwarded.split(","):
        try:
            hops.append(str(ipaddress.ip_address(part.strip())))
        except ValueError:
            continue
    for hop in reversed(hops):
        if not _is_trusted(hop, nets):
            return hop
    return peer