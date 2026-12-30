from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from ..types import Decision
from .cloud_cli_obfuscation import deny_reason as _cloud_cli_deny_reason
from .command_rules import evaluate_command
from ...command_paths import (
    argv_command_text,
    extract_command_guard_payloads,
    has_interpreter_exec_primitive,
    mask_command_guard_text,
    restore_command_guard_text,
)
from ...common.audit import anonymize_text


@dataclass(frozen=True)
class GuardResult:
    decision: Decision
    cmd: list[str] | None
    reason: str = ""


class CommandGuard(Protocol):

    def check(self, cmd: list[str]) -> GuardResult:
        ...


_DANGEROUS_PATTERNS = [
    (r"rm\s+-rf\s+/(?![A-Za-z0-9_.-])", "rm -rf root"),
    (r"rm\s+-rf\s+~", "rm -rf home"),
    (r"curl\s+.*\|\s*sh", "curl pipe shell"),
    (r"wget\s+.*\|\s*sh", "wget pipe shell"),
    (r"dd\s+if=.*of=/dev/", "dd to device"),
    (r"mkfs\.", "format filesystem"),
    (r":\(\)\{.*\|.*&\};", "fork bomb"),
    (r"chmod\s+-R\s+777\s+/", "chmod root 777"),
]


def _command_summary(candidate: str, match: re.Match, original: str) -> str:
    snippet = candidate[match.start():].strip()
    if not snippet:
        snippet = original
    return anonymize_text(snippet)


def _command_scan_targets(command_text: str) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()
    visited: set[str] = set()

    def _add(text: str) -> None:
        item = str(text or "")
        if item and item not in seen:
            seen.add(item)
            targets.append(item)

    def _walk(text: str) -> None:
        if text in visited:
            return
        visited.add(text)
        _add(mask_command_guard_text(text))
        _add(restore_command_guard_text(text))
        for kind, payload in extract_command_guard_payloads(text):
            if kind == "shell":
                _walk(payload)
                continue
            if has_interpreter_exec_primitive(payload):
                _add(payload)
                _add(restore_command_guard_text(payload))
            else:
                _add(mask_command_guard_text(payload))
                _add(restore_command_guard_text(payload))

    _walk(str(command_text or ""))
    return targets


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

    def _deny_result(self, candidate: str, cmd_str: str, reason: str) -> GuardResult:
        pattern_label = ""
        summary = anonymize_text(candidate)
        for pattern, _pattern_reason in self._patterns:
            match = pattern.search(candidate)
            if match:
                summary = _command_summary(candidate, match, cmd_str)
                pattern_label = pattern.pattern
                break
        if not pattern_label:
            if reason and reason == _cloud_cli_deny_reason(candidate):
                pattern_label = "cloud_cli_obfuscation"
            else:
                pattern_label = "command_rules"
        detail = f"{reason} [pattern={pattern_label}, command={summary}]"
        return GuardResult(decision=Decision.DENY, cmd=None, reason=detail)

    def check(self, cmd: list[str]) -> GuardResult:
        cmd_str = " ".join(cmd)
        scan_text = argv_command_text(cmd)
        targets = _command_scan_targets(scan_text)
        for candidate in targets:
            verdict = evaluate_command(candidate)
            if verdict["decision"] == "deny":
                return self._deny_result(candidate, cmd_str, verdict["reason"])
            for pattern, pattern_reason in self._patterns:
                if pattern.search(candidate):
                    return self._deny_result(candidate, cmd_str, pattern_reason)
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)

    def check_text(self, command_text: str) -> GuardResult:
        return self.check([str(command_text or "")])


class NullCommandGuard:

    def check(self, cmd: list[str]) -> GuardResult:
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)

    def check_text(self, command_text: str) -> GuardResult:
        return GuardResult(decision=Decision.ALLOW, cmd=[str(command_text or "")])