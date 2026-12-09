"""命令预检——命令级，输入是 argv。

诚实定位：Bash 怪异特性（$IFS、${var}、进程替换、heredoc、base64 | sh）
意味着字符串匹配不可靠。它是纵深防御的一层，不是安全边界。
真正的安全边界是 bwrap + seccomp（内核态）。
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Protocol

from ..types import Decision
from .cloud_cli_obfuscation import deny_reason as _cloud_cli_deny_reason


@dataclass(frozen=True)
class GuardResult:
    decision: Decision
    cmd: list[str] | None    # DENY 时为 None——忘检查会 TypeError
    reason: str = ""


class CommandGuard(Protocol):
    """命令预检——命令级。"""

    def check(self, cmd: list[str]) -> GuardResult:
        """ALLOW → cmd 原样。MODIFY → cmd 修改后。DENY → cmd=None。"""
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
    """云 CLI 混淆联合判据（Issue #6205）。

    只认云 CLI **调用形态**（``hcloud`` / ``obsutil`` / ``obs cp`` / ``obs://``
    等）**且**存在可疑 shell 展开才 DENY；裸词 ``obs``（如 ``grep obs``）与
    非云命令放行。拦截文案包含命中的云 CLI 调用形态与展开子串，便于定位误报。

    ``check`` 负责拼接 argv；已拿到拼接串的调用方用 ``check_text`` 直接传入，
    避免重复 ``" ".join(cmd)``（QA 复审 Standards）。
    """

    def check(self, cmd: list[str]) -> GuardResult:
        return self.check_text(cmd, " ".join(cmd))

    def check_text(self, cmd: list[str], command_text: str) -> GuardResult:
        reason = _cloud_cli_deny_reason(command_text)
        if reason:
            return GuardResult(decision=Decision.DENY, cmd=None, reason=reason)
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)


class RegexCommandGuard:
    """基于正则的危险命令检测器。

    诚实定位：字符串匹配不可靠，是纵深防御的一层。危险模式未命中后，再做一次
    「云 CLI 混淆」联合判定（见 ``CloudCliObfuscationGuard``）。argv 只拼接一次，
    拼接串同时供危险模式与联合判据使用。
    """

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
    """空命令守卫——不检测，总是 ALLOW。"""

    def check(self, cmd: list[str]) -> GuardResult:
        return GuardResult(decision=Decision.ALLOW, cmd=cmd)
