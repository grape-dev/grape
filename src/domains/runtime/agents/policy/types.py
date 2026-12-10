from __future__ import annotations
from enum import Enum


class Decision(Enum):
    ALLOW = "allow"
    MODIFY = "modify"
    DENY = "deny"


class InputDecision(Enum):
    ALLOW = "allow"
    DENY = "deny"
