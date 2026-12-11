from __future__ import annotations

import logging

from ..card import Card, render_text
from . import CardRenderer, RenderedCard
from ...adapters.wecom.cards import build_template_card, template_card_enabled

log = logging.getLogger(__name__)


class WecomCardRenderer(CardRenderer):

    def __init__(self, template_enabled: bool | None = None) -> None:
        self._template_enabled = (template_card_enabled()
                                  if template_enabled is None else bool(template_enabled))

    def render(self, card: Card) -> RenderedCard:
        degraded: list[str] = []
        text = render_text(card)
        payload: dict = {"msgtype": "markdown", "markdown": {"text": text}}

        if not self._template_enabled:
            payload["degraded"] = ["card_action_unsupported"]
            return RenderedCard(payload=payload, degraded=["card_action_unsupported"])

        try:
            rendered = build_template_card(card)
        except Exception as e:
            log.warning("[wecom] template card build failed: %r", e)
            payload["degraded"] = ["card_action_unsupported"]
            return RenderedCard(payload=payload,
                                degraded=["card_action_unsupported"])

        template = rendered.get("template_card") or {}
        if not template.get("main_title") and not template.get("sub_title_text"):
            payload["degraded"] = ["card_action_unsupported"]
            return RenderedCard(payload=payload,
                                degraded=["card_action_unsupported"])

        payload["template_card"] = template
        if card.actions and not template.get("button_list"):
            # 有卡片级动作但渲染不出按钮（如只有 url 动作走 jump_list）：交互降级为回复命令
            degraded.append("card_action_unsupported")
        return RenderedCard(payload=payload, degraded=degraded)


__all__ = ["WecomCardRenderer"]