from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..types import Decision
from .cloud_cli_obfuscation import deny_reason as _cloud_cli_deny_reason
from .command_rules import evaluate_command


@dataclass(frozen=True)
class GuardResult:
    decision: Decision
    cmd: list[str] | None
    reason: str = ""


class CommandGuard(Protocol):

    def check(self, cmd: list[str]) -> GuardResult:
        ...


class CloudCliObfuscationGuard:

    def check(self, cmd: list[str]) -> GuardResult:
        return self.check_text(cmd, " ".join(cmd))

    def check_text(self, cmd: list[str], command_text: str) -> GuardResult:
        reason = _cloud_cli_deny_reason(command_text)
        if reason:
            return GuardResult(decision=Decision.DENY, cmd=None, reason=reason)
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)


class RegexCommandGuard:

    def check(self, cmd: list[str]) -> GuardResult:
        cmd_str = " ".join(cmd)
        verdict = evaluate_command(cmd_str)
        if verdict["decision"] == "deny":
            return GuardResult(decision=Decision.DENY, cmd=None, reason=verdict["reason"])
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)


class NullCommandGuard:

    def check(self, cmd: list[str]) -> GuardResult:
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)
