from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

LLM_DOMAINS = frozenset({
    "opengw.clouddeveloper.club",
    "api.deepseek.com",
    "api.openai.com",
    "api.anthropic.com",
})


def broker_enabled() -> bool:
    return os.environ.get("GRAPE_LLM_BROKER", "").lower() in ("on", "1", "true")


def broker_mode() -> str:
    mode = (os.environ.get("GRAPE_LLM_BROKER_MODE", "") or "embedded").strip().lower()
    return mode if mode in ("embedded", "external") else "embedded"


def broker_external_url() -> str:
    return (os.environ.get("GRAPE_LLM_BROKER_URL", "") or "").strip()


def broker_target_base(server_url: str) -> str:
    if broker_mode() == "external":
        return broker_external_url()
    return server_url or ""


def broker_base_url(task_id: str, target: str) -> str:
    server = target.rstrip("/")
    return f"{server}/api/llm-proxy/t1/{task_id}"


def rebase_broker_url(url: str, new_base: str) -> str:
    base = (new_base or "").strip().rstrip("/")
    u = (url or "").strip()
    if not base or not u:
        return u
    src = urlparse(u)
    if not src.scheme or not src.netloc:
        return u
    if "/api/llm-proxy/" not in src.path and "/llm-gw/" not in src.path:
        return u
    dst = urlparse(base)
    return urlunparse((dst.scheme, dst.netloc, src.path, src.params, src.query, src.fragment))


def apply_broker_env(env: dict, token: str, server_url: str, task_id: str) -> bool:
    if not broker_enabled() or not token or not server_url:
        return False
    if not env.get("_LLM_API_KEY"):
        return False
    env["_LLM_API_KEY"] = token
    env["_LLM_BASE_URL"] = broker_base_url(task_id, server_url)
    return True
