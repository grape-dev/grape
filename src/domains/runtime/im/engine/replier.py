from __future__ import annotations

import os
from typing import Protocol

from ..channel.capability import Capability
from ..channel.message import InboundMessage, OutboundMessage, SendResult


_CHANNEL_LABELS = {
    "feishu": "飞书", "lark": "飞书", "dingtalk": "钉钉", "wecom": "企业微信",
    "wechat": "微信", "slack": "Slack", "telegram": "Telegram",
}
_CARD_CHANNELS = ("feishu",)


def _normalize_channel(channel_type) -> str:
    return str(getattr(channel_type, "value", channel_type) or "").strip().lower()


def channel_label(channel_type="") -> str:
    return _CHANNEL_LABELS.get(_normalize_channel(channel_type), "IM")


def is_card_channel(channel_type="") -> bool:
    return _normalize_channel(channel_type) in _CARD_CHANNELS


def binding_guide_steps(channel_type="", group: bool = False) -> list[str]:
    """绑定引导的组成句（对象/入口/两步/示例/群提示），未绑定引导与 /help 共用同一份。"""
    label = channel_label(channel_type)
    card = is_card_channel(channel_type)
    steps = [
        (f"绑定对象：把你的{label}身份绑定到本机器人所属的 grape 账号，"
         "绑定后你的操作都记在这个 grape 账号下"),
        "绑定入口：点「绑定我」按钮或回复 /绑定。" if card else "绑定入口：回复 /绑定。",
        ("两步确认：先回一张确认卡，点「确认绑定」才真正写入；点「取消」可放弃。"
         if card else
         "两步确认：先回一条确认提示，回复「确认绑定」才真正写入；回复「取消绑定」可放弃。"),
        "示例：回复 /绑定 → 收到确认 → 回复「确认绑定」→ 再发一条消息即可开始使用。",
    ]
    if group:
        steps.append("群里点按钮可直接操作；打字回复要先 @我。"
                     if card else "群里打字回复要先 @我。")
    return steps


def binding_guide_text(channel_type="", group: bool = False) -> str:
    """未绑定用户的完整绑定引导；纯文本渠道按多行渲染，卡片渠道保留按钮入口。"""
    lines = [
        "我还没认出你是谁。绑定后我才能用 grape 账号的身份替你干活。",
        *binding_guide_steps(channel_type, group),
        "遇到问题回复 /help 查看帮助。",
    ]
    return "\n".join(lines)


_BIND_FAILURE_DETAIL = {
    "scope": "这个渠道没有开启个人身份绑定，无法完成绑定。",
    "no_owner": "这个机器人安装没有归属的 grape 账号，无法确定要绑定到谁。",
    "no_platform_user": "没能识别你的发送者身份。",
    "db_error": "写入绑定关系失败（服务暂时不可用）。",
}
_BIND_FAILURE_NEXT = {
    "scope": "请联系管理员开启个人身份绑定，或回复 /help 查看帮助。",
    "no_owner": "请联系管理员为这个机器人配置归属账号，或回复 /help 查看帮助。",
    "no_platform_user": "回复 /绑定 重新发起，或回复 /help 查看帮助。",
    "db_error": "回复 /绑定 重新发起，或回复 /help 查看帮助。",
}
# Issue #6574：连续绑定失败达到阈值时追加 /help 兜底提示。
# <undecided: 需要用户重试行为分析确定「追加兜底提示」的最佳触发次数>
# 暂作临时工作值 2（env GRAPE_BIND_FAIL_HINT_THRESHOLD 可覆盖）；
# 定案所需证据：用户重试行为统计 + 兜底提示有效性测量；
# 定案后本注释移除 <undecided> 占位，见 docs/issue-6574/pending-values.md。
BIND_FAIL_HINT_THRESHOLD = int(os.environ.get("GRAPE_BIND_FAIL_HINT_THRESHOLD", "2") or "2")


def bind_failure_text(channel_type: str, reason: str, fail_count: int = 1) -> str:
    """按失败原因回显绑定失败；连续失败达到阈值时追加 /help 兜底。"""
    label = channel_label(channel_type)
    detail = _BIND_FAILURE_DETAIL.get(reason, _BIND_FAILURE_DETAIL["db_error"])
    next_step = _BIND_FAILURE_NEXT.get(reason, _BIND_FAILURE_NEXT["db_error"])
    text = f"绑定失败：{label}{detail}\n{next_step}"
    if fail_count >= BIND_FAIL_HINT_THRESHOLD:
        text += (f"\n已连续 {fail_count} 次绑定失败，"
                 "回复 /help 查看完整帮助，或联系管理员协助处理。")
    return text


def binding_hint_text(channel_type="") -> str:
    """命令被未绑定用户触发时的一句话绑定提示。"""
    label = channel_label(channel_type)
    entry = "点「绑定我」或回复 /绑定" if is_card_channel(channel_type) else "回复 /绑定"
    return (f"你的{label}账号还没绑定 grape 账号：{entry}，再回复「确认绑定」，"
            "即可绑定到本机器人所属的 grape 账号。"
            "示例：回复 /绑定 → 回复「确认绑定」。遇到问题回复 /help。")


class ChannelSender(Protocol):
    async def send(self, out: OutboundMessage) -> SendResult: ...
    def capabilities(self) -> Capability: ...


class Replier:

    def __init__(self, sender: ChannelSender) -> None:
        self._sender = sender

    def caps(self) -> Capability:
        try:
            return self._sender.capabilities()
        except Exception:
            return Capability.TEXT

    async def reply(self, out: OutboundMessage) -> SendResult:
        caps = self.caps()
        if out.text and not (caps & Capability.RICH_CARD):
            # 渠道无富卡能力 → 降级纯文本（markdown 符号由适配器剥离）
            out = OutboundMessage(
                chat_id=out.chat_id, text=_strip_markdown(out.text),
                message_type=out.message_type, thread_root=out.thread_root,
                reply_to=out.reply_to, ephemeral=out.ephemeral,
                metadata=dict(out.metadata or {}),
            )
            md = dict(out.metadata or {})
            md["degraded"] = "text_fallback"
            out.metadata = md
        return await self._sender.send(out)

    async def edit(self, out: OutboundMessage) -> SendResult:
        caps = self.caps()
        if not (caps & Capability.MESSAGE_EDIT):
            md = dict(out.metadata or {})
            md["degraded"] = "edit_append"
            out = OutboundMessage(
                chat_id=out.chat_id, text=out.text,
                message_type=out.message_type, thread_root=out.thread_root,
                reply_to=out.reply_to, ephemeral=out.ephemeral,
                metadata=md,
            )
            return await self.reply(out)
        return await self._sender.send(out)

    async def send_binding_card(self, msg: InboundMessage) -> None:
        channel_type = getattr(msg.source, "channel_type", "")
        group = _normalize_channel(getattr(msg.source, "chat_type", "")) == "group"
        await self._sender.send(OutboundMessage(
            chat_id=msg.source.chat_id,
            text=binding_guide_text(channel_type, group=group),
            ephemeral=True,
        ))


def _strip_markdown(text: str) -> str:
    import re
    stripped = re.sub(r"[*_`#>~\[\]]", "", text)
    return stripped


__all__ = ["Replier", "channel_label", "is_card_channel",
           "binding_guide_steps", "binding_guide_text", "binding_hint_text",
           "bind_failure_text"]
