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
    except ValueError:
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
    return {
        "grape_im_dedup_messages_total": _MESSAGES,
        "grape_im_dedup_db_roundtrip_total": _ROUNDTRIPS,
        "grape_im_outbox_poll_total": _POLLS,
    }


__all__ = [
    "install", "message_inc", "roundtrip_inc", "outbox_poll_inc",
    "collect_im_dedup_metrics",
]
