from __future__ import annotations

import re
from dataclasses import dataclass

CLOUD_CLI_BINARIES = (
    "hcloud",
    "obsutil",
    "koocli",
    "kooli",
    "hwcloud",
)

OBS_SUBCOMMANDS = (
    "cp",
    "ls",
    "rm",
    "mv",
    "sync",
    "mb",
    "rb",
    "cat",
    "put",
    "get",
    "head",
    "append",
    "restore",
    "stat",
    "chmod",
    "chattri",
    "create-bucket",
    "delete-bucket",
)

#: 云 CLI 调用形态**唯一权威**正则片段（非锚定）。
#: 与 ``payload_guard._EGRESS_RE`` 中的云 CLI 片段同源：改动必须同步两处，
#: 一致性由回归用例看护（见模块 docstring）。裸 `obs` 不在其中。
CLOUD_CLI_INVOCATION_PATTERN = (
    r"(?<![\w.-])(?:" + "|".join(CLOUD_CLI_BINARIES) + r")(?![\w.-])"
    r"|(?<![\w.-])obs\s+(?:" + "|".join(OBS_SUBCOMMANDS) + r")(?![\w.-])"
    r"|obs://"
)

_CLOUD_CLI_RE = re.compile(CLOUD_CLI_INVOCATION_PATTERN, re.IGNORECASE)

SHELL_EXPANSION_KINDS = (
    "heredoc",
    "pipe",
    "command substitution",
    "process substitution",
)

_SHELL_EXPANSION_RES = (
    ("heredoc", re.compile(r"<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*['\"]?")),
    ("pipe", re.compile(r"(?<!\|)\|(?!\|)")),
    ("command substitution", re.compile(r"\$\(|`[^`\n]+`")),
    ("process substitution", re.compile(r"[<>]\(")),
)


@dataclass(frozen=True)
class CloudCliObfuscation:

    cloud_token: str
    expansion_kind: str
    trigger: str

    def reason(self) -> str:
        return (
            "obfuscated cloud CLI invocation (shell expansion inside the command): "
            f"cloud CLI token {self.cloud_token!r}; "
            f"{self.expansion_kind} {self.trigger!r}"
        )


def detect(command: str | None) -> CloudCliObfuscation | None:
    text = str(command or "")
    if not text:
        return None

    cloud_match = _CLOUD_CLI_RE.search(text)
    if cloud_match is None:
        return None

    for kind, rx in _SHELL_EXPANSION_RES:
        match = rx.search(text)
        if match:
            return CloudCliObfuscation(
                cloud_token=cloud_match.group(0),
                expansion_kind=kind,
                trigger=match.group(0),
            )
    return None


def deny_reason(command: str | None) -> str | None:
    hit = detect(command)
    return hit.reason() if hit else None