from __future__ import annotations

import enum
from dataclasses import dataclass


_ON_WORDS = ("on", "1", "true", "yes", "enable", "enabled")
_OFF_WORDS = ("off", "0", "false", "no", "disable", "disabled")


class DispatchMode(str, enum.Enum):

    OFF = "off"
    SHADOW = "shadow"
    ON = "on"

    @classmethod
    def parse(cls, raw) -> "DispatchMode":
        value = str(raw or "").strip().lower()
        if not value:
            return cls.ON
        if value in _ON_WORDS:
            return cls.ON
        if value in _OFF_WORDS:
            return cls.OFF
        return cls.SHADOW


class IdentitySource(str, enum.Enum):

    TASK = "task"
    ACCOUNT = "account"
    ACTOR = "actor"
    NONE = ""


@dataclass(frozen=True)
class DispatchIdentity:

    user_id: str = ""
    source: IdentitySource = IdentitySource.NONE
    account_name: str = ""
    mode: DispatchMode = DispatchMode.SHADOW

    @property
    def applies(self) -> bool:
        return self.mode is DispatchMode.ON and bool(self.user_id)

    @property
    def has_candidate(self) -> bool:
        return bool(self.user_id)
