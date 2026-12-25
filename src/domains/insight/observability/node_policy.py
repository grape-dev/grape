from __future__ import annotations

import logging
import threading

try:
    from prometheus_client import Gauge
except Exception:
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
        except Exception as e:
            log.debug(f"node policy series drop skipped host={host} key={key}: {e}")
    for key in ("deny", "error"):
        _remove = getattr(_gauges[key], "remove", None)
        if _remove is None:
            continue
        for check in CHECK_LABELS:
            try:
                _remove(host, check)
            except Exception as e:
                log.debug(f"node policy series drop skipped host={host} key={key} check={check}: {e}")


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def collect_node_policy_metrics() -> None:
    if not _gauges:
        return
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_node_policy_metrics_rows")
    except Exception as e:
        log.debug(f"node policy sample skipped: {e}")
        return
    key_to_idx = {key: i for i, key in enumerate(POLICY_METRIC_KEYS)}
    metric_count = len(POLICY_METRIC_KEYS)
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
        except Exception as e:
            log.debug(f"node policy gauge set skipped host={host}: {e}")
    _exported_hosts = set(per_host)
