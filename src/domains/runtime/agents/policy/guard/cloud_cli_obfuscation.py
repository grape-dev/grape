"""云 CLI 混淆联合判据（Issue #6205）。

定位（诚实说明）：这是一个**可复用的命令文本谓词**，不是 agent 终端 hook 本身。
生产侧 ``PolicyManager.check_command`` 目前只在 ACP 启动 argv
（``[backend.binary, "acp"]``）上调用，因此本判据不会看到 agent 内部终端的真实
命令；它只在未来把判据接到真实命令预检处（或复用本模块）时生效。

判据语义（联合判定）：只有「命中云 CLI **调用形态**」且「存在可疑 shell 展开」
才认定为混淆云 CLI 调用。纯本地命令中的一般 shell 展开（``python3`` heredoc、
``jq`` 管道、``$(...)`` 命令替换）一律放行。

云 CLI 只认调用形态，不认裸词（QA 复审 Required A）：
- 命令名：``hcloud`` / ``obsutil`` / ``koocli`` / ``kooli`` / ``hwcloud``；
- OBS 子命令调用：``obs cp`` / ``obs ls`` / ``obs rm`` 等；
- ``obs://`` URL scheme。
裸词 ``obs``（如 ``grep -R obs docs/``）不算云 CLI 调用，避免把检索词误判为云命令。

设计约束：
- 判据只在命令文本上做静态匹配，不执行命令、不读取凭据；
- 误报文案必须包含命中的云 CLI 调用形态与 shell 展开子串，便于定位；
- 云 CLI 调用形态与 ``src/domains/runtime/engine/payload_guard.py`` 的
  ``_EGRESS_RE`` 同源对齐（见 ``CLOUD_CLI_INVOCATION_PATTERN`` 注释），
  一致性由 ``tests/runtime/test_issue_6205_cloud_cli_shell_expansion.py`` 看护。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

#: 云 CLI 命令名（按词边界匹配，避免 ``jobs`` / ``observation`` 误命中）。
CLOUD_CLI_BINARIES = (
    "hcloud",
    "obsutil",
    "koocli",
    "kooli",
    "hwcloud",
)

#: OBS CLI 子命令（`obs <subcommand>` 才算命令调用；裸 `obs` 不算）。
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

#: 可疑 shell 展开形态：heredoc、管道、命令替换、进程替换。
SHELL_EXPANSION_KINDS = (
    "heredoc",
    "pipe",
    "command substitution",
    "process substitution",
)

_SHELL_EXPANSION_RES = (
    # heredoc：<<DELIM / <<'DELIM' / <<-"DELIM" / <<-DELIM
    ("heredoc", re.compile(r"<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*['\"]?")),
    # 单管道（``||`` 是逻辑或，不算管道）
    ("pipe", re.compile(r"(?<!\|)\|(?!\|)")),
    # 命令替换：$(...) 或 `...`
    ("command substitution", re.compile(r"\$\(|`[^`\n]+`")),
    # 进程替换：<(...) / >(...)
    ("process substitution", re.compile(r"[<>]\(")),
)


@dataclass(frozen=True)
class CloudCliObfuscation:
    """一次云 CLI 混淆命中的可审计描述（不含完整命令原文）。"""

    cloud_token: str
    expansion_kind: str
    trigger: str

    def reason(self) -> str:
        """返回拦截文案：包含云 CLI 调用形态与 shell 展开触发子串。"""
        return (
            "obfuscated cloud CLI invocation (shell expansion inside the command): "
            f"cloud CLI token {self.cloud_token!r}; "
            f"{self.expansion_kind} {self.trigger!r}"
        )


def detect(command: str | None) -> CloudCliObfuscation | None:
    """联合判定：云 CLI 调用形态 **且** 可疑 shell 展开同时命中才返回命中项。

    任一条件缺失返回 ``None``（放行），因此非云命令里的 heredoc / 管道 /
    命令替换不会再被误拦。
    """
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
    """拦截文案；未同时命中两项判据时返回 ``None``。"""
    hit = detect(command)
    return hit.reason() if hit else None