from __future__ import annotations

from ..card import Action, Card, action_payload, numbered_option_label, render_text
from . import CardRenderer, RenderedCard

_DIVIDER = "──────"


def _is_numeric_selection(action: Action) -> bool:
    label = (action.label or "").strip()
    return action.params.get("num") is not None or label.isdigit()


def _action_hint(action: Action) -> str:
    label = (action.label or action.id or "").strip() or "操作"
    if action.url:
        return f"{label}：{action.url}"
    cmd = action_payload(action).get("cmd", "")
    return f"{label}：回复 `{cmd}`"


class WechatCardRenderer(CardRenderer):

    def render(self, card: Card) -> RenderedCard:
        degraded: list[str] = []
        lines: list[str] = []
        pending: list[Action] = []
        has_selection = False

        if card.title:
            lines.append(f"【{card.title}】")

        for block in card.blocks:
            if block.kind == "text":
                if block.text:
                    lines.append(block.text)
            elif block.kind == "fields":
                for key, value in block.fields:
                    lines.append(f"{key}：{value}")
            elif block.kind == "divider":
                lines.append(_DIVIDER)
            elif block.kind == "select":
                if block.placeholder:
                    lines.append(block.placeholder)
                for i, option in enumerate(block.options, 1):
                    lines.append(numbered_option_label(
                        i, option.label or action_payload(option).get("cmd", "")))
                    if _is_numeric_selection(option):
                        has_selection = True
            elif block.kind == "actions":
                pending.extend(block.options)
            elif block.kind == "button" and block.action is not None:
                pending.append(block.action)

        pending.extend(card.actions)

        for action in pending:
            if _is_numeric_selection(action):
                has_selection = True
                continue
            lines.append(_action_hint(action))

        if has_selection:
            lines.append("回复数字选择")
        if card.page:
            lines.append(f"第 {card.page[0]}/{card.page[1]} 页")
        if card.hint:
            lines.append(card.hint)

        text = "\n".join(line for line in lines if line).strip()
        if not text:
            text = render_text(card)
            degraded.append("card_text_fallback")

        return RenderedCard(payload={"text": text}, degraded=degraded)


__all__ = ["WechatCardRenderer"]
