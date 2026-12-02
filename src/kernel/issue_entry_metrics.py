"""issue 入口语义补判指标（Issue #5302 子项）。

背景：部分 VCS 方言把「新建 issue」表达成状态迁移（action=status_changed），归一化
只会落到默认的 issue_updated。入口补判会把它提级为 issue_opened，走建卡 + 场景推荐。
这条分支此前没有任何计数，只能靠日志 grep 判断是否命中，控制台与巡检都看不见。

本模块提供：

    grape_issue_entry_promoted_total{reason}   Counter  入口补判提级次数

标签基数有界：``reason`` 取自固定枚举（当前只有 ``status_changed_new_issue``）。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import），
口径与 ``src/kernel/claim_metrics.py`` / ``src/kernel/comment_metrics.py`` 一致。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_PROMOTED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把入口补判指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。"""
    global _PROMOTED, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _PROMOTED is not None:
        return
    try:
        _new_promoted = Counter(
            "grape_issue_entry_promoted_total",
            "Events promoted to issue_opened by entry-level semantic check (Issue #5302).",
            ["reason"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _PROMOTED = _new_promoted
    _INSTALL_REGISTRY = registry


def record_promoted(reason: str = "status_changed_new_issue") -> None:
    """记一次「状态变更型投递被提级为 issue_opened」。"""
    if _PROMOTED is None:
        return
    try:
        _PROMOTED.labels(reason=str(reason or "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return