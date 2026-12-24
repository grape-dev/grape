"""worker 节点 prompt policy 门禁指标（心跳落库通路）。

策略门禁在 worker 进程内执行，worker 包不含 prometheus_client、也没有 /metrics；
kernel.policy_metrics 把累计量随心跳上报，落独立指标表 grape_t_node_metrics（迁移 202612210001），
insight 在 on_metrics_scrape 拉取时按 host 转成节点序列：

    grape_node_policy_untrusted_blocked{host}
    grape_node_policy_deny{host,check}
    grape_node_policy_shadow_match{host}
    grape_node_policy_tool_denied{host}
    grape_node_policy_error{host,check}

这些值是 worker 自上次进程启动以来的累计快照（worker 重启归零），因此以
Gauge 暴露且不使用 counter 的 ``_total`` 后缀；同一 host 上多个凭据（例如
hermes + opencode 共用机器）按 host 求和，不丢弃任一凭据的计数。采样异常吞掉，
埋点绝不拖垮 /metrics。
"""
from __future__ import annotations

import logging
import threading

try:
    from prometheus_client import Gauge
except Exception:  # noqa: BLE001 - pragma: no cover - worker 包路径
    from src.domains.insight.observability import Gauge

from src.domains.insight.observability.node_series import (
    last_seen_stale as _last_seen_stale,
)
from src.kernel.policy_metrics import (
    METRIC_DENY_PROMPT_INJECTION,
    METRIC_ERROR_COMMAND_GUARD,
    METRIC_ERROR_PROMPT_INJECTION,
    METRIC_SHADOW_MATCH,
    METRIC_TOOL_DENIED,
    METRIC_UNTRUSTED_BLOCKED,
    POLICY_METRIC_KEYS,
)

log = logging.getLogger("devops-bot")

CHECK_LABELS = ("prompt_injection", "command_guard")

_gauges = None
_exported_hosts: set[str] = set()
_STATE_LOCK = threading.Lock()
_ROW_FIELDS = (
    "credential_id", "device_name", "name", "metric_key", "metric_value", "last_seen",
)


def install(registry) -> None:
    """把节点 gauge 注册进指定 registry（observability.__init__ 调用，幂等）。"""
    global _gauges
    with _STATE_LOCK:
        if _gauges is not None:
            return
        _gauges = {
            "untrusted": Gauge(
                "grape_node_policy_untrusted_blocked",
                "Untrusted prompt blocks reported by a worker node (cumulative since worker restart).",
                ["host"], registry=registry),
            "deny": Gauge(
                "grape_node_policy_deny",
                "Prompt policy denials by check reported by a worker node (cumulative since worker restart).",
                ["host", "check"], registry=registry),
            "shadow": Gauge(
                "grape_node_policy_shadow_match",
                "Prompt-injection shadow matches reported by a worker node (cumulative since worker restart).",
                ["host"], registry=registry),
            "tool_denied": Gauge(
                "grape_node_policy_tool_denied",
                "Command/tool denials reported by a worker node (cumulative since worker restart).",
                ["host"], registry=registry),
            "error": Gauge(
                "grape_node_policy_error",
                "Policy detector/guard errors reported by a worker node (cumulative since worker restart).",
                ["host", "check"], registry=registry),
        }


def _drop_host(host: str) -> None:
    if not _gauges:
        return
    for key in ("untrusted", "shadow", "tool_denied"):
        _remove = getattr(_gauges[key], "remove", None)
        if _remove is None:
            continue
        try:
            _remove(host)
        except Exception as e:  # noqa: BLE001 - series may already be gone
            log.debug(f"node policy series drop skipped host={host} key={key}: {e}")
    for key in ("deny", "error"):
        _remove = getattr(_gauges[key], "remove", None)
        if _remove is None:
            continue
        for check in CHECK_LABELS:
            try:
                _remove(host, check)
            except Exception as e:  # noqa: BLE001
                log.debug(f"node policy series drop skipped host={host} key={key} check={check}: {e}")


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def collect_node_policy_metrics() -> None:
    """拉取时采样入口：按 host 刷新 prompt policy 累计量。异常一律吞掉。

    DB read + aggregation happen outside ``_STATE_LOCK`` so slow queries never
    block ``install`` or other scrape cleanup; only gauge/exported-host state
    update is serialized.
    """
    if not _gauges:
        return
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_node_policy_metrics_rows")
    except Exception as e:  # noqa: BLE001 - sampling must never fail the scrape
        log.debug(f"node policy sample skipped: {e}")
        return
    key_to_idx = {key: i for i, key in enumerate(POLICY_METRIC_KEYS)}
    metric_count = len(POLICY_METRIC_KEYS)
    # One row per (credential_id, metric_key) in grape_t_node_metrics. Sum all
    # active credentials sharing a host (e.g. hermes + opencode on one machine)
    # so no credential's counts are silently dropped.
    per_host: dict[str, list[int]] = {}
    for row in rows or []:
        values = list(row) + [None] * len(_ROW_FIELDS)
        row_map = dict(zip(_ROW_FIELDS, values[:len(_ROW_FIELDS)]))
        idx = key_to_idx.get(str(row_map["metric_key"] or ""))
        if idx is None:
            continue
        host = str(row_map["device_name"] or row_map["name"] or "unknown")
        if _last_seen_stale(row_map["last_seen"]):
            continue
        counts = per_host.setdefault(host, [0] * metric_count)
        counts[idx] += _to_int(row_map["metric_value"])
    with _STATE_LOCK:
        _apply_node_policy_metrics(per_host)


def _apply_node_policy_metrics(per_host: dict[str, list[int]]) -> None:
    global _exported_hosts
    if not _gauges:
        return
    for host in _exported_hosts - set(per_host):
        _drop_host(host)
    for host, counts in per_host.items():
        by_key = {key: counts[i] for i, key in enumerate(POLICY_METRIC_KEYS)}
        try:
            _gauges["untrusted"].labels(host=host).set(
                by_key.get(METRIC_UNTRUSTED_BLOCKED, 0))
            _gauges["deny"].labels(host=host, check="prompt_injection").set(
                by_key.get(METRIC_DENY_PROMPT_INJECTION, 0))
            _gauges["shadow"].labels(host=host).set(
                by_key.get(METRIC_SHADOW_MATCH, 0))
            _gauges["tool_denied"].labels(host=host).set(
                by_key.get(METRIC_TOOL_DENIED, 0))
            _gauges["error"].labels(host=host, check="prompt_injection").set(
                by_key.get(METRIC_ERROR_PROMPT_INJECTION, 0))
            _gauges["error"].labels(host=host, check="command_guard").set(
                by_key.get(METRIC_ERROR_COMMAND_GUARD, 0))
        except Exception as e:  # noqa: BLE001 - sample must never fail the scrape
            log.debug(f"node policy gauge set skipped host={host}: {e}")
    _exported_hosts = set(per_host)
