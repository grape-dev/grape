from __future__ import annotations

import enum


class Type(str, enum.Enum):

    FEISHU = "feishu"
    DINGTALK = "dingtalk"
    SLACK = "slack"
    WECOM = "wecom"
    TELEGRAM = "telegram"
    WECHAT = "wechat"


class ChatType(str, enum.Enum):
    P2P = "p2p"
    GROUP = "group"


class Scope(str, enum.Enum):

    USER = "user"
    REPO = "repo"


class MsgType(str, enum.Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    MEDIA = "media"
    CARD_ACTION = "card_action"
    EVENT = "event"
    UNKNOWN = "unknown"


__all__ = ["Type", "ChatType", "Scope", "MsgType"]
