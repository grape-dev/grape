from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Protocol

from ..types import Decision
from .cloud_cli_obfuscation import deny_reason as _cloud_cli_deny_reason


@dataclass(frozen=True)
class GuardResult:
    decision: Decision
    cmd: list[str] | None
    reason: str = ""


class CommandGuard(Protocol):

    def check(self, cmd: list[str]) -> GuardResult:
        ...


# 危险命令规则集（P1 硬编码，P2 从 DB 加载 + 60s 缓存）
_DANGEROUS_PATTERNS = [
    (r"rm\s+-rf\s+/", "rm -rf root"),
    (r"rm\s+-rf\s+~", "rm -rf home"),
    (r"curl\s+.*\|\s*sh", "curl pipe shell"),
    (r"wget\s+.*\|\s*sh", "wget pipe shell"),
    (r"dd\s+if=.*of=/dev/", "dd to device"),
    (r"mkfs\.", "format filesystem"),
    (r":\(\)\{.*\|.*&\};", "fork bomb"),
    (r"chmod\s+-R\s+777\s+/", "chmod root 777"),
]


class CloudCliObfuscationGuard:

    def check(self, cmd: list[str]) -> GuardResult:
        return self.check_text(cmd, " ".join(cmd))

    def check_text(self, cmd: list[str], command_text: str) -> GuardResult:
        reason = _cloud_cli_deny_reason(command_text)
        if reason:
            return GuardResult(decision=Decision.DENY, cmd=None, reason=reason)
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)


class RegexCommandGuard:

    def __init__(self, patterns: list[tuple[str, str]] | None = None):
        self._patterns = [(re.compile(p, re.IGNORECASE), reason)
                          for p, reason in (patterns or _DANGEROUS_PATTERNS)]
        self._obfuscation_guard = CloudCliObfuscationGuard()

    def check(self, cmd: list[str]) -> GuardResult:
        cmd_str = " ".join(cmd)
        for pattern, reason in self._patterns:
            if pattern.search(cmd_str):
                return GuardResult(decision=Decision.DENY, cmd=None, reason=reason)
        return self._obfuscation_guard.check_text(cmd, cmd_str)


class NullCommandGuard:

    def check(self, cmd: list[str]) -> GuardResult:
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)
