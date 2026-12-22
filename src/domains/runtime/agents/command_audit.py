from __future__ import annotations

import os
import re

from src.domains.runtime.agents.command_paths import extract_write_targets
from src.kernel.config import log

_MAX_AUDIT_CHARS = 256 * 1024

# 受保护写入目标：命中即告警（不阻断）。按“路径形态”判定，不做工作区相对化换算，
# 因此对相对/绝对路径都生效。
_PROTECTED_PATTERNS = (
    (re.compile(r"(^|/)\.git/"), "vcs-internal"),
    (re.compile(r"(^|/)\.env(\.|$)"), "env-secret"),
    (re.compile(r"(^|/)\.ssh/"), "credential"),
    (re.compile(r"(^|/)(id_rsa|id_ed25519|\.npmrc|\.pypirc|credentials\.json)$"), "credential"),
    (re.compile(r"^/etc/"), "system"),
    (re.compile(r"^/root/"), "system"),
)


def audit_enabled() -> bool:
    return os.environ.get("GRAPE_COMMAND_PATH_AUDIT", "0").strip().lower() in ("1", "true", "yes", "on")


def audit_command(command: str) -> dict:
    info = {"targets": [], "protected": [], "skipped": False, "enabled": audit_enabled()}
    if not info["enabled"] or not command or not isinstance(command, str):
        return info
    if len(command) > _MAX_AUDIT_CHARS:
        info["skipped"] = True
        return info
    try:
        targets = extract_write_targets(command)
    except Exception as e:
        log.warning(f"command path audit: extract failed: {e}")
        return info
    info["targets"] = targets
    for path in targets:
        for rx, kind in _PROTECTED_PATTERNS:
            if rx.search(path):
                info["protected"].append((path, kind))
                break
    return info


def audit_tool_use(tool_use: dict, repo_key: str = "", agent_type: str = "") -> dict:
    if not audit_enabled():
        return {"targets": [], "protected": [], "skipped": False, "enabled": False}
    try:
        from src.domains.runtime.event_store import _extract_tool_command
        cmd = _extract_tool_command(tool_use) or ""
    except Exception:
        cmd = ""
    info = audit_command(cmd)
    if info.get("protected"):
        log.warning(
            "command path audit: protected write target "
            f"{info['protected']} repo={repo_key or '-'} agent={agent_type or '-'} "
            f"targets={info['targets']} cmd={cmd[:200]!r}"
        )
    elif info.get("targets"):
        log.info(
            f"command path audit: write targets {info['targets']} "
            f"repo={repo_key or '-'} agent={agent_type or '-'}"
        )
    return info