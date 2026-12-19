"""PR 读路径资源级失败指标（Issue #7549）。

``grape_pr_read_fail_total{repo_key, pr_number, operation, status_code}`` 按
实际打到上游的 ``/pulls/`` 请求计数（404/410 资源级失败），供 404 速率告警
复算；短路命中不计入，因为那没有产生上游 ``/pulls/`` 请求。

收集器定义在 kernel（不依赖 domains），由 insight 域 observability 的 registry
启动时 ``install(registry)``；未安装时 ``observe_failure`` 为 no-op。
"""
from __future__ import annotations

import threading
from typing import Any

PR_READ_FAIL_TOTAL_METRIC = "grape_pr_read_fail_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def normalize_status(status_code: Any) -> str:
    try:
        return str(int(status_code))
    except (TypeError, ValueError):
        return "unknown"


def install(registry: Any) -> bool:
    """把 PR 读失败 Counter 注册进 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
            _inst = {
                "registry": registry,
                "failed": Counter(
                    PR_READ_FAIL_TOTAL_METRIC,
                    "PR detail/comment read failures by repo/pr/operation/status "
                    "(Issue #7549).",
                    ["repo_key", "pr_number", "operation", "status_code"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def observe_failure(repo_key: str, pr_number: Any, operation: str,
                    status_code: Any) -> None:
    """记录一次实际上游 PR 读 404/410 请求（install 前为 no-op）。"""
    with _LOCK:
        insts = list(_INSTALLS)
    if not insts:
        return
    labels = {
        "repo_key": str(repo_key or ""),
        "pr_number": str(pr_number or "").strip().lstrip("#"),
        "operation": str(operation or ""),
        "status_code": normalize_status(status_code),
    }
    for inst in insts:
        try:
            inst["failed"].labels(**labels).inc()
        except (ValueError, KeyError, AttributeError) as _exc:
            from src.kernel.config import log
            log.debug(f"pr_read_metrics: observe skipped: {_exc}")