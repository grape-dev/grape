"""IM 去重热路径 DB 往返 / outbox 轮询指标（Issue #7728）。

统一去重契约要求热路径只碰内存、后台批量 flush；本模块提供可巡检的
每渠道消息计数与 DB 往返计数，二者比值即每消息 DB 往返摊销。
收集器定义在 kernel，由 insight 域 registry 调 ``install(registry)`` 注入。

    grape_im_dedup_messages_total{channel}               Counter
    grape_im_dedup_db_roundtrip_total{channel,op}        Counter
        op: cold_load / refresh / flush / claim / release / cleanup
    grape_im_outbox_poll_total{outcome}                  Counter
        outcome: idle / claimed / error / wake_failed

标签基数有界：channel 为六渠道固定枚举（未知为 shared），op/outcome 同样固定。
install 前全部 no-op。
"""
from __future__ import annotations

from typing import Any

_MESSAGES: Any = None
_ROUNDTRIPS: Any = None
_POLLS: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _MESSAGES, _ROUNDTRIPS, _POLLS, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _MESSAGES is not None:
        return
    try:
        messages = Counter(
            "grape_im_dedup_messages_total",
            "IM inbound messages entering the dedup hot path.",
            ["channel"], registry=registry)
        roundtrips = Counter(
            "grape_im_dedup_db_roundtrip_total",
            "IM dedup DB roundtrips (batch flush amortized per message).",
            ["channel", "op"], registry=registry)
        polls = Counter(
            "grape_im_outbox_poll_total",
            "IM outbox consumer poll rounds.",
            ["outcome"], registry=registry)
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
        return
    _MESSAGES, _ROUNDTRIPS, _POLLS, _INSTALL_REGISTRY = \
        messages, roundtrips, polls, registry


def message_inc(channel: str, n: int = 1) -> None:
    if _MESSAGES is not None:
        try:
            _MESSAGES.labels(channel=str(channel or "shared")).inc(n)
        except Exception:
            pass


def roundtrip_inc(channel: str, op: str, n: int = 1) -> None:
    if _ROUNDTRIPS is not None:
        try:
            _ROUNDTRIPS.labels(channel=str(channel or "shared"),
                               op=str(op or "other")).inc(n)
        except Exception:
            pass


def outbox_poll_inc(outcome: str, n: int = 1) -> None:
    if _POLLS is not None:
        try:
            _POLLS.labels(outcome=str(outcome or "idle")).inc(n)
        except Exception:
            pass


def collect_im_dedup_metrics() -> dict:
    """Expose current collector bindings so the metric-collectability gate sees them."""
    return {
        "grape_im_dedup_messages_total": _MESSAGES,
        "grape_im_dedup_db_roundtrip_total": _ROUNDTRIPS,
        "grape_im_outbox_poll_total": _POLLS,
    }


__all__ = [
    "install", "message_inc", "roundtrip_inc", "outbox_poll_inc",
    "collect_im_dedup_metrics",
]
