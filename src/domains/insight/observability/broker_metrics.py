from __future__ import annotations

import os

from prometheus_client import Counter, Gauge, Histogram

from src.domains.insight.observability import registry as _EXPORT_REGISTRY

_MS_BUCKETS = (10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000)

REQUESTS = Counter(
    "grape_llm_proxy_requests_total",
    "LLM proxy forwarded requests by upstream domain and status code",
    ("domain", "code"), registry=_EXPORT_REGISTRY)

UPSTREAM_MS = Histogram(
    "grape_llm_proxy_upstream_ms",
    "Upstream response latency (first byte) in milliseconds",
    buckets=_MS_BUCKETS, registry=_EXPORT_REGISTRY)

ACTIVE_STREAMS = Gauge(
    "grape_llm_proxy_active_streams",
    "In-flight proxied streams (semaphore-holding)", registry=_EXPORT_REGISTRY)

METER_DROPPED = Counter(
    "grape_llm_proxy_meter_dropped_total",
    "Meter events dropped at deliver/flush (observability data loss)",
    registry=_EXPORT_REGISTRY)

CTRL_RESOLVE = Counter(
    "grape_llm_broker_ctrl_resolve_total",
    "Control-plane resolve calls by dataplane, result=ok|error",
    ("result",), registry=_EXPORT_REGISTRY)


def metrics_enabled() -> bool:
    return (os.environ.get("GRAPE_LLM_BROKER_METRICS", "1") or "1").strip() != "0"
