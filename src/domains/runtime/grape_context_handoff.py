from __future__ import annotations

import hashlib
import json
import os
import threading
import time

from src.kernel.config import log

# The platform webhook inbox stores event_header as VARCHAR(128); keep the
# management ingress copy and its log field within the same width.
_EVENT_HEADER_MAX_CHARS = 128
# Read-once cache for configured target bindings; target changes propagate within
# this window while webhook bursts collapse to one management query per window.
# <undecided: acceptable target-config propagation delay versus webhook query load>
def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


_RELEVANCE_CACHE_TTL_SECONDS = _env_float(
    "GRAPE_CONTEXT_RELEVANCE_CACHE_SECONDS", 5.0)
_RELEVANCE_CACHE_LOCK = threading.Lock()
_RELEVANCE_REFRESH_LOCK = threading.Lock()
_RELEVANCE_CACHE: tuple[float, frozenset[str]] | None = None


def _configured_repos() -> frozenset[str] | None:
    global _RELEVANCE_CACHE
    now = time.monotonic()
    with _RELEVANCE_CACHE_LOCK:
        cached = _RELEVANCE_CACHE
        if cached is not None and now < cached[0]:
            return cached[1]
    with _RELEVANCE_REFRESH_LOCK:
        with _RELEVANCE_CACHE_LOCK:
            cached = _RELEVANCE_CACHE
            if cached is not None and time.monotonic() < cached[0]:
                return cached[1]
        try:
            from src.kernel import db_registry
            if db_registry.domain_route("mgmt") == "unavailable":
                return None
            from src.domains.mgmt import public as mgmt_public
            keys = frozenset(
                str(key).lower()
                for key in (mgmt_public.grape_context_configured_repo_keys() or [])
                if str(key))
        except Exception as exc:
            log.warning(f"grape-context relevance check failed: {type(exc).__name__}")
            return None
        with _RELEVANCE_CACHE_LOCK:
            _RELEVANCE_CACHE = (
                time.monotonic() + max(0.0, _RELEVANCE_CACHE_TTL_SECONDS), keys)
        return keys


def _repo_configured(repo_key: str) -> bool:
    keys = _configured_repos()
    if keys is None:
        return True
    return str(repo_key or "").lower() in keys


def deliver_webhook(repo_key: str, provider: str, event_header: str,
                    body: bytes, headers) -> None:
    """Deliver a verified platform webhook to the management domain inbox.

    The event process writes only this immutable raw delivery record through the
    standard cross-domain write path; grape-context normalization and scheduling
    state changes execute in the management process.
    """
    if not _repo_configured(repo_key):
        return
    safe_event = str(event_header or "").replace("\r", " ").replace("\n", " ")
    safe_event = safe_event[:_EVENT_HEADER_MAX_CHARS]
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except Exception as exc:
        log.warning(f"grape-context webhook delivery skipped repo={repo_key}: "
                    f"invalid JSON ({type(exc).__name__})")
        return
    if not isinstance(payload, dict):
        return
    from src.domains.runtime.webhook_inbox import delivery_id_from
    from src.kernel import cross_write

    delivery_id = delivery_id_from(headers, body)
    item = {
        "repo_key": repo_key,
        "provider": provider,
        "event_header": safe_event,
        "delivery_id": delivery_id,
        "payload_json": body.decode("utf-8", errors="replace"),
    }

    def _apply() -> None:
        from src.domains.mgmt import public as mgmt_public
        from src.kernel import db_registry

        if db_registry.domain_route("mgmt") == "unavailable":
            raise RuntimeError("mgmt domain unavailable for grape-context webhook delivery")
        mgmt_public.grape_context_webhook_enqueue(
            repo_key, provider, safe_event, delivery_id,
            item["payload_json"])

    key_digest = hashlib.sha256(f"{repo_key}:{delivery_id}".encode("utf-8")).hexdigest()
    key = f"grape-context-webhook:{key_digest}"
    result = cross_write.submit("mgmt", "grape_context_webhook_enqueue", key, item, _apply)
    status = str(result.get("status") or "")
    if status not in ("applied", "duplicate"):
        log.warning(
            f"grape-context webhook delivery queued for retry repo={repo_key} "
            f"event={safe_event} delivery={delivery_id} status={status} "
            f"error={result.get('error') or ''}")
