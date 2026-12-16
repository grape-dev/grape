"""chat_conversations 防重索引健康 + general 撞键事件的可安装收集器（Issue #6660）。

背景：生产 `chat_conversations` 残留旧的四列全列唯一索引（迁移 010 未执行）时，
同一 `(user_id, repo_key)` 只能有一条 general 会话，第二次「新建对话」撞 1062 →
接口 500。库索引形态与代码预期不一致这件事原本只在业务 500 时暴露，且日志按操作
重复产生、无计数可巡检。

两个口径：
    grape_chat_conv_index_healthy                   Gauge：1 健康 / 0 不健康
    grape_chat_conv_index_unhealthy_total{reason}   Counter：不健康原因（可告警）
    grape_chat_conv_duplicate_total{conv_type,outcome} Counter：撞键后的恢复结局

分层约束（与 `src/kernel/task_conversation_metrics.py` 同口径）：kernel 不 import
domains；`CollectorRegistry` 由 insight 域持有，这里只定义「可安装收集器」，
由 `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`，
未安装时全部 observe 是 no-op。
"""
from __future__ import annotations

import threading
from typing import Any

HEALTHY_GAUGE = "grape_chat_conv_index_healthy"
UNHEALTHY_TOTAL_METRIC = "grape_chat_conv_index_unhealthy_total"
DUPLICATE_TOTAL_METRIC = "grape_chat_conv_duplicate_total"

#: 不健康原因（与 chat_conv_index_health 的状态枚举一一对应）
UNHEALTHY_REASONS = (
    "legacy_full_unique",
    "index_missing",
    "index_shape_mismatch",
    "dedupe_column_missing",
)

#: 撞键后的结局：新 cid 重试成功 / 重试后仍撞键
DUPLICATE_OUTCOMES = ("recovered", "unresolved")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把收集器注册进 prometheus_client CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge
            inst = {
                "registry": registry,
                "healthy": Gauge(
                    HEALTHY_GAUGE,
                    "1 when chat_conversations dedupe index matches the expected "
                    "shape (partial unique via generated column), 0 when it does not.",
                    registry=registry,
                ),
                "unhealthy": Counter(
                    UNHEALTHY_TOTAL_METRIC,
                    "chat_conversations 防重索引被判为不健康的次数，按原因枚举。",
                    ["reason"],
                    registry=registry,
                ),
                "duplicate": Counter(
                    DUPLICATE_TOTAL_METRIC,
                    "新建会话撞唯一键后的结局（recovered=新 cid 重试成功，"
                    "unresolved=重试后仍撞键）。",
                    ["conv_type", "outcome"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(inst)
        return True


def _norm_reason(reason: str) -> str:
    r = (reason or "").strip().lower()
    return r if r in UNHEALTHY_REASONS else "index_shape_mismatch"


def _norm_outcome(outcome: str) -> str:
    o = (outcome or "").strip().lower()
    return o if o in DUPLICATE_OUTCOMES else "unresolved"


def observe_healthy() -> None:
    """索引形态健康：gauge 1。"""
    with _LOCK:
        for inst in _INSTALLS:
            inst["healthy"].set(1)


def observe_unhealthy(reason: str = "index_shape_mismatch") -> str:
    """索引形态不健康：gauge 0 + 按原因计数；返回归一后的 reason。"""
    r = _norm_reason(reason)
    with _LOCK:
        for inst in _INSTALLS:
            inst["healthy"].set(0)
            inst["unhealthy"].labels(reason=r).inc()
    return r


def observe_duplicate(conv_type: str, outcome: str) -> str:
    """记录一次「新建会话撞唯一键」及其实测结局；返回归一后的 outcome。"""
    o = _norm_outcome(outcome)
    ct = (conv_type or "").strip().lower() or "general"
    with _LOCK:
        for inst in _INSTALLS:
            inst["duplicate"].labels(conv_type=ct, outcome=o).inc()
    return o


def reset() -> None:
    """清空已安装收集器（测试隔离用；不影响 registry 本身）。"""
    with _LOCK:
        _INSTALLS.clear()


def installed() -> int:
    """已安装的 registry 数（测试断言用）。"""
    with _LOCK:
        return len(_INSTALLS)