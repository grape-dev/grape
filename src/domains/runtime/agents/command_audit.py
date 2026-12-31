from __future__ import annotations

import os

from src.domains.runtime.agents.policy.guard.command_rules import (
    evaluate_write_paths,
    path_enforcement_enabled,
)
from src.kernel.config import log


def enforce_enabled() -> bool:
    return path_enforcement_enabled()


def audit_enabled() -> bool:
    return os.environ.get("GRAPE_COMMAND_PATH_AUDIT", "0").strip().lower() in ("1", "true", "yes", "on")


def _evaluate_paths(command: str, explicit_paths=()) -> dict:
    try:
        evaluated = evaluate_write_paths(command, explicit_paths)
    except Exception as e:
        log.warning(f"command path audit: extract failed: {e}")
        return {"targets": [], "protected": [], "skipped": False}
    return {
        "targets": evaluated["targets"],
        "protected": evaluated["protected"],
        "skipped": bool(evaluated.get("skipped")),
    }


def check_write_paths(command: str, explicit_paths=()) -> dict:
    evaluated = _evaluate_paths(command, explicit_paths)
    evaluated["enforced"] = enforce_enabled()
    return evaluated


def audit_command(command: str) -> dict:
    info = {"targets": [], "protected": [], "skipped": False, "enabled": audit_enabled()}
    if not info["enabled"] or not command or not isinstance(command, str):
        return info
    evaluated = _evaluate_paths(command)
    info["targets"] = evaluated["targets"]
    info["protected"] = evaluated["protected"]
    info["skipped"] = evaluated["skipped"]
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
