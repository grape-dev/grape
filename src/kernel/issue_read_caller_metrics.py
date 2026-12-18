"""caller 级 issue 读永久失败指标（Issue #6814）。

背景：个人仓/跨组织仓 issue 详情读恒 403，24h 4,561 条、窗口内 0 成功，但
`issue_poll_breaker.note_caller_error` 只按窗口打日志，`/metrics` 上没有序列，
值班无从聚合「哪个仓、哪个状态码、哪个操作」在持续失败。

    grape_issue_read_caller_fail_total{repo_key,status_code,operation}  Counter

标签基数有界：``repo_key`` 是仓库维度（不是 issue 号），``status_code`` 是
HTTP 状态枚举，``operation`` 经 ``normalize_operation`` 抹掉数字段
（``issues/62`` → ``issues/_``），禁止 issue 号进入标签。

install 前 ``observe`` 全部 no-op（worker 包不带 prometheus_client 也能 import），
口径与 ``src/kernel/issue_create_metrics.py`` 一致。
"""
from __future__ import annotations

import re
import threading
from typing import Any

#: 指标导出名：与仓内 `grape_` 前缀 + `_total` 后缀规范一致。
CALLER_FAIL_TOTAL_METRIC = "grape_issue_read_caller_fail_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []

_DIGITS = re.compile(r"^\d+$")


def normalize_operation(operation: str = "") -> str:
    """把操作串里的数字段替换成 ``_``，避免 issue 号进入标签（控基数）。"""
    text = str(operation or "").strip()
    if not text:
        return "read"
    parts = text.split("/")
    return "/".join("_" if _DIGITS.match(p) else p for p in parts)


def normalize_status(status_code: Any) -> str:
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return "unknown"
    return str(code)


def install(registry: Any) -> bool:
    """把 caller 失败 Counter 注册进 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "failed": Counter(
                    CALLER_FAIL_TOTAL_METRIC,
                    "Caller-scoped permanent issue-read failures "
                    "by repo/status/operation (Issue #6814).",
                    ["repo_key", "status_code", "operation"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def observe(repo_key: str, status_code: Any, operation: str = "") -> None:
    """记录一次 caller 级永久读失败（install 前为 no-op）。"""
    with _LOCK:
        insts = list(_INSTALLS)
    if not insts:
        return
    labels = {
        "repo_key": str(repo_key or ""),
        "status_code": normalize_status(status_code),
        "operation": normalize_operation(operation),
    }
    for inst in insts:
        try:
            inst["failed"].labels(**labels).inc()
        except (ValueError, KeyError, AttributeError):
            continue
