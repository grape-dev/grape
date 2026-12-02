"""issue 入口语义补判指标（Issue #5302 子项）。

背景：部分 VCS 方言把「新建 issue」表达成状态迁移（action=status_changed），归一化
只会落到默认的 issue_updated。入口补判会把它提级为 issue_opened，走建卡 + 场景推荐。
这条分支此前没有计数，只能靠日志 grep 判断是否命中；补判的卡片探针失败时更是什么
信号都没有——表现就是「新单场景为空」回到原状。两种结果都进同一个计数器。

    grape_issue_entry_check_total{outcome}   Counter
        outcome = promoted     提级发生
        outcome = probe_failed 卡片存在性探针失败（补判放行、计数可见）

标签基数有界：``outcome`` 取自固定枚举。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import），
口径与 ``src/kernel/claim_metrics.py`` / ``src/kernel/comment_metrics.py`` 一致。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_CHECK: Any = None
_INSTALL_REGISTRY: Any = None

# outcome 枚举（控基数）
OUTCOME_PROMOTED = "promoted"
OUTCOME_PROBE_FAILED = "probe_failed"


def install(registry: Any) -> None:
    """把入口补判指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。"""
    global _CHECK, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _CHECK is not None:
        return
    try:
        _new_check = Counter(
            "grape_issue_entry_check_total",
            "Issue entry semantic check outcomes (Issue #5302).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _CHECK = _new_check
    _INSTALL_REGISTRY = registry


def record(outcome: str = OUTCOME_PROMOTED) -> None:
    """记一次入口补判结果（promoted / probe_failed）。"""
    if _CHECK is None:
        return
    try:
        _CHECK.labels(outcome=str(outcome or "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return
