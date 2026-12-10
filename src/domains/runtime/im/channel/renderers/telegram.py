from __future__ import annotations

from ..card import Action, Card, render_text
from . import CardRenderer, RenderedCard
from ...adapters.telegram.cards import (
    MAX_BUTTONS,
    TelegramCardLedger,
    default_ledger,
    action_hint,
    inline_keyboard,
)
from ...adapters.telegram.markdown import format_html

_DIVIDER = "──────────"


class TelegramCardRenderer(CardRenderer):

    def __init__(self, ledger: TelegramCardLedger | None = None) -> None:
        self._ledger = ledger if ledger is not None else default_ledger()

    @property
    def ledger(self) -> TelegramCardLedger:
        return self._ledger

    def render(self, card: Card) -> RenderedCard:
        degraded: list[str] = []
        lines: list[str] = []
        pending: list[Action] = []
        hints: list[str] = []

        if card.title:
            lines.append("<b>" + format_html(card.title) + "</b>")

        for block in card.blocks:
            if block.kind == "text":
                if block.text:
                    lines.append(format_html(block.text))
            elif block.kind == "fields":
                for key, value in block.fields:
                    lines.append(f"{format_html(str(key))}：{format_html(str(value))}")
            elif block.kind == "divider":
                lines.append(_DIVIDER)
            elif block.kind == "select":
                if block.placeholder:
                    lines.append(format_html(block.placeholder))
                pending.extend(block.options)
            elif block.kind == "actions":
                pending.extend(block.options)
            elif block.kind == "button" and block.action is not None:
                pending.append(block.action)

        pending.extend(card.actions)
        rows, overflow_hints = inline_keyboard(pending, self._ledger)
        if overflow_hints:
            hints.extend(overflow_hints)
            degraded.append("card_action_unsupported")

        if hints:
            lines.append("\n".join(hints))
        if card.page:
            lines.append(f"第 {card.page[0]}/{card.page[1]} 页")
        if card.hint:
            lines.append(format_html(card.hint))

        text = "\n".join(line for line in lines if line).strip()
        if not text:
            # 空卡片：降级为纯文本（egress 会按空载荷护栏计 failed，不静默发空消息）
            fallback = render_text(card)
            if fallback.strip():
                text = format_html(fallback)
            else:
                degraded.append("card_text_fallback")

        payload: dict = {"text": text, "parse_mode": "HTML"}
        if rows:
            payload["reply_markup"] = {"inline_keyboard": rows}

        return RenderedCard(payload=payload, degraded=degraded)


__all__ = ["MAX_BUTTONS", "TelegramCardRenderer"]