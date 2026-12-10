from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ...channel.card import Action, Card, action_payload, numbered_option_label

log = logging.getLogger(__name__)

CARD_ENV = "GRAPE_WECOM_TEMPLATE_CARD"
MAX_BUTTONS = 6
SUB_TITLE_LIMIT = 1000
TASK_TTL = 6 * 3600.0


def template_card_enabled() -> bool:
    env = os.environ.get(CARD_ENV, "on").strip().lower()
    return env not in ("off", "0", "false", "no")


def decode_action_key(key: str) -> dict[str, Any] | None:
    if not key:
        return None
    try:
        value = json.loads(key)
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def encode_action_key(action: Action) -> str:
    return json.dumps(action_payload(action), ensure_ascii=False, sort_keys=True)


def event_key_to_command(key: str) -> str:
    value = decode_action_key(key)
    if isinstance(value, dict):
        cmd = str(value.get("cmd") or "").strip()
        if cmd:
            return cmd
    key = (key or "").strip()
    if not key:
        return ""
    return key if key.startswith("/") else f"/{key}"



def _bytes(s: str) -> int:
    return len(s.encode("utf-8"))


def _truncate_bytes(text: str, limit: int) -> str:
    if _bytes(text) <= limit:
        return text
    encoded = text.encode("utf-8")[:limit]
    return encoded.decode("utf-8", errors="ignore").rstrip() + "…"


def _split_actions(card: Card) -> tuple[list[Action], list[Action]]:
    key_actions: list[Action] = []
    url_actions: list[Action] = []
    for block in card.blocks:
        if block.kind == "select":
            for opt in block.options:
                (url_actions if opt.url else key_actions).append(opt)
        elif block.kind == "actions":
            for act in block.options:
                (url_actions if act.url else key_actions).append(act)
        elif block.kind == "button" and block.action is not None:
            act = block.action
            (url_actions if act.url else key_actions).append(act)
    for act in card.actions:
        (url_actions if act.url else key_actions).append(act)
    return key_actions, url_actions


_CARD_ACTION_URL: str | None = None
_DEFAULT_CARD_URL = "https://www.grapedev.cn"


def _card_action_url() -> str:
    global _CARD_ACTION_URL
    if _CARD_ACTION_URL:
        return _CARD_ACTION_URL
    url = (os.environ.get("GRAPE_PUBLIC_BASE_URL") or "").strip()
    if not url:
        try:
            from src.domains.mgmt.public import get_server_base_url
            url = (get_server_base_url() or "").strip()
        except Exception:
            url = ""
    _CARD_ACTION_URL = (url or _DEFAULT_CARD_URL).rstrip("/")
    return _CARD_ACTION_URL


def build_template_card(card: Card, *, task_id: str = "",
                        chat_id: str = "") -> dict[str, Any]:
    key_actions, url_actions = _split_actions(card)
    buttons = key_actions[:MAX_BUTTONS]
    overflow = key_actions[MAX_BUTTONS:]

    lines: list[str] = []
    contents: list[dict[str, str]] = []
    for block in card.blocks:
        if block.kind == "text":
            if block.text:
                lines.append(block.text)
        elif block.kind == "fields":
            for key, value in block.fields:
                contents.append({"keyname": str(key), "value": str(value)})
        elif block.kind == "divider":
            lines.append("———")
        elif block.kind == "select":
            if block.placeholder:
                lines.append(block.placeholder)
            if len(buttons) + len(overflow) > MAX_BUTTONS:
                # 按钮不够用时把选项编号写进正文（文字兜底路径始终可用）
                for i, opt in enumerate(block.options, 1):
                    lines.append(numbered_option_label(
                        i, opt.label or action_payload(opt).get("cmd", "")))
    if card.page:
        lines.append(f"第 {card.page[0]}/{card.page[1]} 页")
    if card.hint:
        lines.append(card.hint)
    for act in overflow:
        lines.append(f"{act.label or act.id}：回复 `{action_payload(act).get('cmd', '')}`")

    card_type = "button_interaction" if buttons else "text_notice"
    template: dict[str, Any] = {
        "card_type": card_type,
        "main_title": {"title": card.title or "grape"},
    }
    sub_title = "\n".join(lines).strip()
    if sub_title:
        template["main_title"]["desc"] = _truncate_bytes(sub_title, 120)
        template["sub_title_text"] = _truncate_bytes(sub_title, SUB_TITLE_LIMIT)
    if contents:
        template["horizontal_content_list"] = contents
    if url_actions:
        template["jump_list"] = [
            {"type": 1, "title": (a.label or a.id)[:30], "url": a.url}
            for a in url_actions[:MAX_BUTTONS]
        ]
    if buttons:
        template["button_list"] = [
            {"text": (a.label or a.id or action_payload(a).get("cmd", ""))[:30],
             "style": _button_style(a), "key": encode_action_key(a)}
            for a in buttons
        ]
        template["task_id"] = task_id or uuid.uuid4().hex[:32]

    # 企微硬性要求：card_action 必填（否则 42045）。有链接动作就用它，没有用平台主页兜底。
    _action_url = str(url_actions[0].url or "") if url_actions else _card_action_url()
    if not _action_url:
        raise ValueError("wecom template_card requires card_action url")
    template["card_action"] = {"type": 1, "url": _action_url}

    return {"msgtype": "template_card", "template_card": template}


_STYLE_MAP = {"default": 1, "primary": 1, "danger": 2}


def _button_style(action: Action) -> int:
    style = getattr(action.style, "value", "default")
    return _STYLE_MAP.get(str(style), 1)



@dataclass
class CardRecord:
    chat_id: str
    chat_type: int = 1
    at: float = field(default_factory=time.monotonic)


class CardLedger:

    def __init__(self, ttl: float = TASK_TTL, max_entries: int = 4096,
                 clock=time.monotonic) -> None:
        self._ttl = ttl
        self._max = max(1, int(max_entries))
        self._clock = clock
        self._map: dict[str, CardRecord] = {}

    def register(self, card_key: str, chat_id: str, chat_type: int = 1) -> None:
        if not card_key:
            return
        now = self._clock()
        expired = [k for k, v in self._map.items() if now - v.at > self._ttl]
        for k in expired:
            self._map.pop(k, None)
        if card_key not in self._map and len(self._map) >= self._max:
            oldest = min(self._map, key=lambda k: self._map[k].at)
            self._map.pop(oldest, None)
        self._map[card_key] = CardRecord(chat_id=chat_id, chat_type=chat_type, at=now)

    def lookup(self, card_key: str) -> CardRecord | None:
        record = self._map.get(card_key or "")
        if record is None:
            return None
        if self._clock() - record.at > self._ttl:
            self._map.pop(card_key, None)
            return None
        return record

    def __len__(self) -> int:
        return len(self._map)


_default_ledger = CardLedger()


def default_card_ledger() -> CardLedger:
    return _default_ledger


__all__ = [
    "CARD_ENV",
    "MAX_BUTTONS",
    "CardLedger",
    "CardRecord",
    "build_template_card",
    "decode_action_key",
    "default_card_ledger",
    "encode_action_key",
    "event_key_to_command",
    "template_card_enabled",
]