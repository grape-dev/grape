"""llm-broker 数据面 Prometheus 指标（架构守护 A13，契约 §8 可观测面）。

注册进 insight observability 的**导出 registry**（`start_metrics_server` 的
METRICS_ADDR 抓取面——任何进程设了 METRICS_ADDR 即导出，含 embedded 所在的
worker 进程与 external 第五进程）。external 的 `/metrics`
（`scripts/grape-broker-run.py`）导出同一 registry。**不得**用 prometheus 默认
REGISTRY：仓内抓取面只 expose 自建 registry，默认注册等于永不被抓取。

指标语义全部对齐契约 §7 的网络事实列（domain/status/upstream_ms/stream_bytes/
client_aborted）——看板读 obs_llm_usage 与 Prometheus 读到同一套口径。
未设置 OTLP 时零依赖零开销：tracing 接线在 `grape-broker-run.py`（调用方）。
"""
from __future__ import annotations

import os

from prometheus_client import Counter, Gauge, Histogram

from src.domains.insight.observability import registry as _EXPORT_REGISTRY

# 分桶边界（B2 来源 <undecided: 需 upstream_ms p95/p99 实测后定桶>——先按
# LLM 转发语义覆盖 10ms..60s 对数尺度，实测后收敛）。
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
    """数据面指标开关（默认开；GRAPE_LLM_BROKER_METRICS=0 关）。"""
    return (os.environ.get("GRAPE_LLM_BROKER_METRICS", "1") or "1").strip() != "0"
