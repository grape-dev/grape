from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger("devops-bot")

HITS_METRIC = "grape_ttl_cache_hits_total"
MISSES_METRIC = "grape_ttl_cache_misses_total"
INVALIDATIONS_METRIC = "grape_ttl_cache_invalidations_total"
ENTRIES_METRIC = "grape_ttl_cache_entries"
TTL_SECONDS_METRIC = "grape_ttl_cache_ttl_seconds"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge

            item = {
                "registry": registry,
                "hits": Counter(
                    HITS_METRIC,
                    "TTL cache hits by cache name.",
                    ["cache"], registry=registry),
                "misses": Counter(
                    MISSES_METRIC,
                    "TTL cache misses by cache name.",
                    ["cache"], registry=registry),
                "invalidations": Counter(
                    INVALIDATIONS_METRIC,
                    "TTL cache invalidation calls by cache name.",
                    ["cache"], registry=registry),
                "entries": Gauge(
                    ENTRIES_METRIC,
                    "Current entries held by TTL cache name.",
                    ["cache"], registry=registry),
                "ttl_seconds": Gauge(
                    TTL_SECONDS_METRIC,
                    "Effective TTL seconds configured for TTL cache name.",
                    ["cache"], registry=registry),
            }
        except Exception as exc:
            log.debug("ttl_cache_metrics install skipped: %s", type(exc).__name__)
            return False
        _INSTALLS.append(item)
        return True


def _apply(callback) -> None:
    with _LOCK:
        installs = list(_INSTALLS)
    for item in installs:
        try:
            callback(item)
        except Exception as exc:
            log.debug("ttl_cache_metrics update skipped: %s", type(exc).__name__)


def record_hit(cache: str) -> None:
    _apply(lambda item: item["hits"].labels(cache=cache).inc())


def record_miss(cache: str) -> None:
    _apply(lambda item: item["misses"].labels(cache=cache).inc())


def record_invalidation(cache: str) -> None:
    _apply(lambda item: item["invalidations"].labels(cache=cache).inc())


def record_state(cache: str, entries: int, ttl_seconds: int) -> None:
    def _update(item):
        item["entries"].labels(cache=cache).set(max(0, int(entries)))
        item["ttl_seconds"].labels(cache=cache).set(max(0, int(ttl_seconds)))

    _apply(_update)


def record_invalidate_failure(cache: str, error: Exception) -> None:
    log.warning(
        "ttl_cache_invalidate_failed",
        extra={
            "event": "ttl_cache_invalidate_failed",
            "cache": cache,
            "error_type": type(error).__name__,
            "error": str(error)[:200],
        },
    )