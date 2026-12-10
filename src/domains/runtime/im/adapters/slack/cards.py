from __future__ import annotations

import json
from typing import Any, Iterable

from ...channel.card import Action, ButtonStyle, action_payload

MAX_BLOCKS = 50
MAX_SECTION_CHARS = 3000
MAX_FIELD_CHARS = 2000
MAX_ACTION_ELEMENTS = 25
MAX_FIELDS_PER_SECTION = 10
MAX_BUTTON_TEXT = 75


def header_block(title: str) -> dict:
    return {
        "type": "header",
        "text": {"type": "plain_text", "text": (title or "").strip()[:150] or "grape"},
    }


def section_block(text: str) -> dict:
    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": (text or "")[:MAX_SECTION_CHARS]},
    }


def section_blocks(text: str) -> list[dict]:
    from .markdown import split_text

    if not (text or "").strip():
        return []
    return [section_block(piece) for piece in split_text(text, MAX_SECTION_CHARS)]


def fields_section(pairs: Iterable[tuple[str, str]]) -> list[dict]:
    items: list[str] = []
    for key, value in (pairs or []):
        if not (key or value):
            continue
        item = f"*{key}*: {value}"
        for start in range(0, len(item), MAX_FIELD_CHARS):
            items.append(item[start:start + MAX_FIELD_CHARS])
    if not items:
        return []
    blocks: list[dict] = []
    for start in range(0, len(items), MAX_FIELDS_PER_SECTION):
        chunk = items[start:start + MAX_FIELDS_PER_SECTION]
        blocks.append({
            "type": "section",
            "fields": [{"type": "mrkdwn", "text": item} for item in chunk],
        })
    return blocks


def divider_block() -> dict:
    return {"type": "divider"}


def context_block(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": (text or "")[:3000]}]}


def button_element(action: Action) -> dict:
    label = (action.label or action.id or "").strip() or "操作"
    text = {"type": "plain_text", "text": label[:MAX_BUTTON_TEXT]}
    if action.url:
        return {"type": "button", "text": text, "url": action.url}
    element: dict[str, Any] = {
        "type": "button",
        "text": text,
        "action_id": (action.id or "action")[:255],
        "value": json.dumps(action_payload(action), ensure_ascii=False)[:2000],
    }
    style = {ButtonStyle.PRIMARY: "primary", ButtonStyle.DANGER: "danger"}.get(action.style)
    if style:
        element["style"] = style
    return element


def actions_block(elements: list[dict]) -> dict:
    return {"type": "actions", "elements": elements[:MAX_ACTION_ELEMENTS]}


def action_command(action: Action) -> str:
    return str(action_payload(action).get("cmd", "") or "")


def action_hint(action: Action) -> str:
    label = (action.label or action.id or "").strip() or "操作"
    if action.url:
        return f"• {label}: {action.url}"
    return f"• {label}: 回复 `{action_command(action)}`"


def parse_action_value(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except Exception:
            return {"cmd": raw}
        if isinstance(parsed, dict):
            return parsed
        return {"cmd": raw}
    return {}


def command_from_value(value: Any, action_id: str = "") -> str:
    payload = parse_action_value(value)
    cmd = str(payload.get("cmd") or "").strip()
    if cmd:
        return cmd
    if action_id:
        return "/" + action_id.lstrip("/")
    return ""


def card_token(channel: str, ts: str) -> str:
    return f"{channel or ''}|{ts or ''}"


def parse_card_token(token: str) -> tuple[str, str]:
    channel, _, ts = (token or "").partition("|")
    return channel, ts


__all__ = [
    "MAX_ACTION_ELEMENTS",
    "MAX_BLOCKS",
    "MAX_FIELD_CHARS",
    "MAX_SECTION_CHARS",
    "action_command",
    "action_hint",
    "actions_block",
    "button_element",
    "card_token",
    "command_from_value",
    "context_block",
    "divider_block",
    "fields_section",
    "header_block",
    "parse_action_value",
    "parse_card_token",
    "section_block",
    "section_blocks",
]
