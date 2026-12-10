from __future__ import annotations

import enum
import os
import re
from dataclasses import dataclass, field
from typing import Any

CARD_IR_ENV = "GRAPE_IM_CARD_IR"


def card_ir_enabled() -> bool:
    env = os.environ.get(CARD_IR_ENV, "on").strip().lower()
    return env not in ("off", "0", "false", "no")


class Tone(enum.Enum):

    DEFAULT = "default"
    INFO = "info"
    NEUTRAL = "neutral"
    SUCCESS = "success"
    WARNING = "warning"
    DANGER = "danger"


class ButtonStyle(enum.Enum):
    DEFAULT = "default"
    PRIMARY = "primary"
    DANGER = "danger"


@dataclass(frozen=True)
class Action:

    id: str
    label: str = ""
    style: ButtonStyle = ButtonStyle.DEFAULT
    params: dict[str, Any] = field(default_factory=dict)
    url: str = ""


_POSITIONAL_CMD_IDS = frozenset({"bind", "join"})


def action_payload(action: Action) -> dict[str, Any]:
    cmd = "/" + action.id
    params = dict(action.params or {})
    if action.id in _POSITIONAL_CMD_IDS and "num" in params:
        cmd = f"{cmd} {params.pop('num')}"
    payload: dict[str, Any] = {"cmd": cmd}
    payload.update(params)
    return payload


@dataclass(frozen=True)
class Block:

    kind: str
    text: str = ""
    fields: tuple[tuple[str, str], ...] = ()
    options: tuple[Action, ...] = ()
    placeholder: str = ""
    action: Action | None = None


def text_block(text: str) -> Block:
    return Block(kind="text", text=text)


def divider_block() -> Block:
    return Block(kind="divider")


def fields_block(*pairs: tuple[str, str]) -> Block:
    return Block(kind="fields", fields=tuple(pairs))


def select_block(placeholder: str, options: list[Action]) -> Block:
    return Block(kind="select", placeholder=placeholder, options=tuple(options))


def row_block(*actions: Action) -> Block:
    return Block(kind="actions", options=tuple(actions))


def button_block(action: Action) -> Block:
    return Block(kind="button", action=action)


@dataclass(frozen=True)
class Card:

    title: str = ""
    tone: Tone = Tone.DEFAULT
    blocks: tuple[Block, ...] = ()
    actions: tuple[Action, ...] = ()
    page: tuple[int, int] | None = None
    hint: str = ""
    form: str = "v1"
    update_key: str = ""
    opaque: dict = field(default_factory=dict)


def simple_card(title: str, text: str, tone: Tone = Tone.DEFAULT,
                *actions: Action, form: str = "v1") -> Card:
    return Card(title=title, tone=tone, blocks=(text_block(text),),
                actions=tuple(actions), form=form)



_SINGLE_NL = re.compile(r"(?<!  )(?<!\n)\n(?!\n)")


def hard_breaks(text: str) -> str:
    if not text:
        return text
    parts = text.split("```")
    for i in range(0, len(parts), 2):
        parts[i] = _SINGLE_NL.sub("  \n", parts[i])
    return "```".join(parts)


def render_text(card: Card) -> str:
    lines: list[str] = []
    if card.title:
        lines.append(f"**{card.title}**")
    for block in card.blocks:
        if block.kind == "text":
            if block.text:
                lines.append(block.text)
        elif block.kind == "fields":
            for key, value in block.fields:
                lines.append(f"{key}: {value}")
        elif block.kind == "divider":
            lines.append("---")
        elif block.kind == "select":
            if block.placeholder:
                lines.append(f"{block.placeholder}")
            for i, opt in enumerate(block.options, 1):
                lines.append(numbered_option_label(
                    i, opt.label or action_payload(opt).get("cmd", "")))
        elif block.kind == "actions":
            for act in block.options:
                lines.append(_action_hint(act))
        elif block.kind == "button" and block.action is not None:
            lines.append(_action_hint(block.action))
    for act in card.actions:
        lines.append(_action_hint(act))
    if card.page:
        lines.append(f"第 {card.page[0]}/{card.page[1]} 页")
    if card.hint:
        lines.append(card.hint)
    return "\n".join(line for line in lines if line is not None).strip()


_OPTION_NUMBER_RE = re.compile(r"^\s*\d+[.、]\s*")


def numbered_option_label(index: int, label: str) -> str:
    text = (label or "").strip()
    return text if _OPTION_NUMBER_RE.match(text) else f"{index}. {text}"


def _action_hint(action: Action) -> str:
    label = action.label or action.id
    if action.url:
        return f"{label}: {action.url}"
    return f"{label}: 回复 `{action_payload(action).get('cmd', '')}`"


# Issue #1728：wechat 加入（纯文本 + 编号选项，RICH_CARD 降级契约）

BUILTIN_CARD_RENDERERS = ("feishu", "dingtalk", "wecom", "slack", "telegram", "wechat")


def validate_card_capability(caps: Any, has_renderer: bool) -> str:
    from .capability import Capability
    if (caps & Capability.RICH_CARD) and not has_renderer:
        return "channel declares RICH_CARD but has no CardRenderer"
    return ""


def self_check_card_capabilities(channel_caps: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for channel_type, caps in (channel_caps or {}).items():
        problem = validate_card_capability(caps, channel_type in BUILTIN_CARD_RENDERERS)
        if problem:
            problems.append(f"{channel_type}: {problem}")
    return problems


__all__ = [
    "BUILTIN_CARD_RENDERERS",
    "CARD_IR_ENV",
    "Action",
    "Block",
    "ButtonStyle",
    "Card",
    "Tone",
    "action_payload",
    "button_block",
    "card_ir_enabled",
    "divider_block",
    "fields_block",
    "hard_breaks",
    "numbered_option_label",
    "render_text",
    "row_block",
    "select_block",
    "self_check_card_capabilities",
    "simple_card",
    "text_block",
    "validate_card_capability",
]
