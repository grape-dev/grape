from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 与 legacy 断开归因三分类一致（cluster-im-lease-stability-design.md §2.5）
# 2026-11-18 架构审查 A13：企微 disconnected_event（同一 bot 被新会话顶掉的会话接管事件）
# 被软处理后不再走 ChannelError 路径，必须在这里留一个归因桶，否则"被抢连接"从看板上
# 彻底消失（修复前正是靠这一项 13 次/10 分钟才发现问题）。
# Issue #3698：飞书 3001（同 app 并发注册上限）单独归因——与普通链路抖动分开，
# 便于看板/告警区分"网络断了"与"连接数超限被拒登"。
FLAP_CAUSES = (
    "lease", "ws_transport", "shutdown", "ilink_longpoll", "takeover",
    "ws_register_conflict",
)

# Issue #1095：卡片降级归因（/health/realtime im 段 degraded_by_reason）
# Issue #1728：微信渠道媒体/入站/风控降级归因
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
    # Issue #6710：收件人永久不可达（飞书 230013/230002/230001）按投递尝试计数，
    # 与 messages_failed 同口径，区分「发不出去」与「这个地址已经死」
    messages_unreachable: int = 0
    messages_degraded: int = 0
    reconnects: int = 0
    flap_by_cause: dict = field(
        default_factory=lambda: {cause: 0 for cause in FLAP_CAUSES})
    degraded_by_reason: dict = field(
        default_factory=lambda: {reason: 0 for reason in DEGRADED_REASONS})
    # Issue #3799：渠道风控暂停（ret=-14）按安装维度的暂停次数与告警次数。
    # `session_paused_risk` 的实例维度展开——看板/告警按 instance 分桶，避免
    # 「同一时刻只有总数、看不出是哪台/哪个渠道被风控」。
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
            # Issue #3799：渠道风控暂停（ret=-14）实例维度 + 告警计数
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
