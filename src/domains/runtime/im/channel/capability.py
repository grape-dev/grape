from __future__ import annotations

import enum


class Capability(enum.IntFlag):
    TEXT = 1 << 0
    RICH_CARD = 1 << 1
    THREAD_REPLY = 1 << 2
    QUOTE_REPLY = 1 << 3
    ATTACHMENT = 1 << 4
    TYPING_INDICATOR = 1 << 5
    MESSAGE_EDIT = 1 << 6
    REACTION = 1 << 7
    CARD_ACTION = 1 << 8


ALL_CAPABILITIES = tuple(Capability)


def describe(caps: Capability) -> list[str]:
    return [m.name for m in ALL_CAPABILITIES if caps & m]


__all__ = ["Capability", "ALL_CAPABILITIES", "describe"]
