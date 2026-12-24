from __future__ import annotations

import os

TRUSTED_PROXY_ENV = "TRUSTED_PROXY_IPS"


def trusted_proxies() -> list[str]:
    raw = (os.environ.get(TRUSTED_PROXY_ENV, "") or "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def get_client_ip(request) -> str:
    if request is None:
        return ""
    xff = (request.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    proxies = trusted_proxies()
    client = getattr(request, "client", None)
    peer = getattr(client, "host", "") or ""
    if xff and proxies and peer in proxies:
        return xff
    return peer
