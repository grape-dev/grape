"""审计自身健康指标：emitted / skipped / errors / write / duration。

收集器由 insight 可观测模块通过 `install(registry)` 注册（kernel 不 import
domains）；未安装时只保留进程内计数，供测试/诊断读取。
"""
from __future__ import annotations

import threading
from typing import Any

_lock = threading.Lock()
_local: dict[tuple[str, tuple], float] = {}
_collectors: dict[str, Any] = {}
_installed_registries: list[Any] = []

def install(registry: Any) -> bool:
    """把审计指标注册到给定 CollectorRegistry（按 registry 幂等）。"""
    with _lock:
        if any(existing is registry for existing in _installed_registries):
            return False
        try:
            from prometheus_client import Counter, Histogram

            _collectors["emitted"] = Counter(
                "grape_audit_emitted_total",
                "Audit rows emitted by domain and source.",
                ["domain", "source"], registry=registry,
            )
            _collectors["skipped"] = Counter(
                "grape_audit_skipped_total",
                "Write requests skipped by L0 audit middleware.",
                ["domain", "reason"], registry=registry,
            )
            _collectors["errors"] = Counter(
                "grape_audit_errors_total",
                "Audit pipeline failures by phase.",
                ["phase"], registry=registry,
            )
            _collectors["write"] = Counter(
                "grape_audit_write_total",
                "Audit store write outcomes.",
                ["result"], registry=registry,
            )
            _collectors["duration"] = Histogram(
                "grape_audit_duration_seconds",
                "Audit pipeline operation latency by phase.",
                ["phase"], registry=registry,
            )
        except Exception:
            return False
        _installed_registries.append(registry)
        return True


def inc(name: str, labels: dict[str, str] | None = None, amount: float = 1.0) -> None:
    labels = labels or {}
    key = (name, tuple(sorted(labels.items())))
    with _lock:
        _local[key] = _local.get(key, 0.0) + amount
        metric = _collectors.get(name)
    if metric is not None:
        try:
            target = metric.labels(**labels) if labels else metric
            target.inc(amount)
        except Exception:
            pass


def observe(name: str, seconds: float, labels: dict[str, str] | None = None) -> None:
    labels = labels or {}
    value = max(0.0, float(seconds or 0.0))
    with _lock:
        metric = _collectors.get(name)
    if metric is not None:
        try:
            target = metric.labels(**labels) if labels else metric
            target.observe(value)
        except Exception:
            pass


def snapshot() -> dict[tuple[str, tuple], float]:
    with _lock:
        return dict(_local)
