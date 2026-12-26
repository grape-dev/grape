from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

FLAP_CAUSES = (
    "lease", "ws_transport", "shutdown", "ilink_longpoll", "takeover",
    "ws_register_conflict",
)

DEGRADED_REASONS = (
    "card_text_fallback", "card_action_unsupported", "card_empty_guard",
    "media_download_failed", "media_upload_failed", "inbound_empty",
    "session_paused_risk",
)

WS_CLOSE_APP_CODE_FLOOR = 4000


def ws_close_cause(code: Any) -> str:
    if isinstance(code, bool) or not isinstance(code, int):
        return "ws_close_unknown"
    if code >= WS_CLOSE_APP_CODE_FLOOR:
        return "ws_close_4xxx"
    return f"ws_close_{code}"


@dataclass
class EngineMetrics:

    messages_received: int = 0
    messages_sent: int = 0
    messages_failed: int = 0
    messages_unreachable: int = 0
    messages_degraded: int = 0
    reconnects: int = 0
    flap_by_cause: dict = field(
        default_factory=lambda: {cause: 0 for cause in FLAP_CAUSES})
    degraded_by_reason: dict = field(
        default_factory=lambda: {reason: 0 for reason in DEGRADED_REASONS})
    channel_paused_by_instance: dict = field(default_factory=dict)
    channel_paused_alerts: int = 0

    def record_received(self) -> None:
        self.messages_received += 1

    def record_sent(self) -> None:
        self.messages_sent += 1

    def record_failed(self) -> None:
        self.messages_failed += 1

    def record_unreachable(self) -> None:
        self.messages_unreachable += 1

    def record_degraded(self, reason: str = "") -> None:
        self.messages_degraded += 1
        if reason:
            self.degraded_by_reason[reason] = self.degraded_by_reason.get(reason, 0) + 1

    def record_reconnect(self, cause: str) -> None:
        self.reconnects += 1
        self._bump(cause)

    def record_disconnect(self, cause: str) -> None:
        self._bump(cause)

    def record_ws_close(self, close_code: Any) -> str:
        cause = ws_close_cause(close_code)
        self._bump(cause)
        return cause

    def _bump(self, cause: str) -> None:
        self.flap_by_cause[cause] = self.flap_by_cause.get(cause, 0) + 1

    def record_channel_paused(self, installation_id: str = "") -> None:
        key = str(installation_id or "unknown")
        self.channel_paused_by_instance[key] = \
            self.channel_paused_by_instance.get(key, 0) + 1

    def record_channel_alert(self, rule: str = "") -> None:
        self.channel_paused_alerts += 1

    def snapshot(self) -> dict:
        return {
            "total_messages_received": self.messages_received,
            "total_messages_sent": self.messages_sent,
            "total_messages_failed": self.messages_failed,
            "total_messages_unreachable": self.messages_unreachable,
            "total_messages_degraded": self.messages_degraded,
            "reconnects": self.reconnects,
            "total_reconnects": self.reconnects,
            "flap_by_cause": dict(self.flap_by_cause),
            "degraded_by_reason": dict(self.degraded_by_reason),
            "channel_paused_by_instance": dict(self.channel_paused_by_instance),
            "channel_paused_alerts": self.channel_paused_alerts,
        }


class CountingSender:

    def __init__(self, inner: Any, metrics: EngineMetrics) -> None:
        self._inner = inner
        self._metrics = metrics

    def capabilities(self):
        return self._inner.capabilities()

    async def send(self, out):
        try:
            result = await self._inner.send(out)
        except Exception:
            self._metrics.record_failed()
            raise
        if result is not None and result.ok:
            self._metrics.record_sent()
        else:
            self._metrics.record_failed()
        return result


__all__ = ["EngineMetrics", "CountingSender", "FLAP_CAUSES", "DEGRADED_REASONS",
           "ws_close_cause"]
