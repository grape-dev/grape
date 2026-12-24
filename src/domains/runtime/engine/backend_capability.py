from __future__ import annotations

import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone

STATUS_AVAILABLE = "available"
STATUS_DEGRADED = "degraded"
STATUS_UNAVAILABLE = "unavailable"
STATUS_UNKNOWN = "unknown"

BLOCKING_STATUSES = (STATUS_DEGRADED, STATUS_UNAVAILABLE)

ENGINE_BACKEND_COMMANDS = {
    "opencode": "opencode",
    "codearts": "codearts",
    "hermes": "hermes",
    "codex": "codex",
    "dsh": "dsh",
    "atomcode": "atomcode",
    "hwcloud": "hwcloud",
    "aishell-dsh": "aishell",
    "cursor": "cursor",
}

DEFAULT_PROBE_TTL = float(os.environ.get("RUNTIME_BACKEND_PROBE_TTL", "300"))

_CACHE: dict[tuple[str, str], dict] = {}
_CACHE_LOCK = threading.Lock()

_MISSING_CLI_RE = re.compile(
    r"(cli\s+not\s+found|not\s+found\s+in\s+path)", re.I)
_COMMAND_NOT_FOUND_RE = re.compile(
    r"\b(?:codearts|opencode|hermes|hwcloud|aishell|codex|dsh|atomcode|cursor)"
    r"(?:\s+cli)?\s*(?::\s*|\s+)(?:command\s+)?not\s+found\b", re.I)
_PROBE_NOT_INSTALLED_RE = re.compile(r"^\s*not\s+installed\s*$", re.I)


def canonical_engine_type(engine_name: str) -> str:
    raw = (engine_name or "").strip().lower()
    if not raw:
        return ""
    head = raw.split(":", 1)[0]
    for key in sorted(ENGINE_BACKEND_COMMANDS, key=len, reverse=True):
        if head == key or head.startswith(key + "-") or head.startswith(key + "_"):
            return key
    return head


def backend_command(engine_name: str) -> str:
    return ENGINE_BACKEND_COMMANDS.get(canonical_engine_type(engine_name), "")


def is_missing_cli_error(text: str) -> bool:
    s = str(text or "")
    return bool(_MISSING_CLI_RE.search(s) or _COMMAND_NOT_FOUND_RE.search(s))


def is_cli_missing_reason(text: str) -> bool:
    s = str(text or "").strip()
    return bool(is_missing_cli_error(s) or _PROBE_NOT_INSTALLED_RE.match(s))


def _path_usable(path: str) -> str:
    if not path:
        return ""
    try:
        if not os.path.isfile(path):
            return ""
        if os.name != "nt" and not os.access(path, os.X_OK):
            return ""
    except OSError:
        return ""
    return path


def probe_engine_capability(engine_name: str, cli_path: str = "",
                            *, which=None, now: float | None = None,
                            ttl: float | None = None,
                            force: bool = False) -> dict:
    engine = canonical_engine_type(engine_name)
    command = ENGINE_BACKEND_COMMANDS.get(engine, "")
    if not command:
        return {"status": STATUS_UNKNOWN, "engine": engine, "command": "",
                "executable": "",
                "reason": f"engine '{engine_name}' is not registered in backend capability map",
                "checked_at": datetime.now(timezone.utc).isoformat()}

    key = (engine, cli_path or "")
    _ttl = DEFAULT_PROBE_TTL if ttl is None else ttl
    _now = time.time() if now is None else now
    if not force:
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
            if cached and _now - float(cached.get("_cached_at") or 0) < _ttl:
                return {k: v for k, v in cached.items() if k != "_cached_at"}

    if which is not None:
        resolver = which
    else:
        from src.domains.runtime.engine import os_adapter as _os_adapter
        resolver = _os_adapter.find_cli
    executable = ""
    reason = ""
    try:
        executable = str(resolver(command) or "")
    except Exception as exc:
        return {"status": STATUS_UNKNOWN, "engine": engine, "command": command,
                "executable": "",
                "reason": f"probe error: {type(exc).__name__}: {exc}"[:240],
                "checked_at": datetime.now(timezone.utc).isoformat()}
    if not executable and cli_path:
        executable = _path_usable(cli_path)
    if executable:
        status = STATUS_AVAILABLE
    else:
        status = STATUS_UNAVAILABLE
        reason = f"{command} CLI not found in PATH"

    result = {"status": status, "engine": engine, "command": command,
              "executable": executable, "reason": reason,
              "checked_at": datetime.now(timezone.utc).isoformat()}
    with _CACHE_LOCK:
        _CACHE[key] = {**result, "_cached_at": _now}
    return result


def status_from_probe(engine_name: str, probe_status: str, error: str = "") -> str:
    engine = canonical_engine_type(engine_name)
    if engine not in ENGINE_BACKEND_COMMANDS:
        return STATUS_UNKNOWN
    ps = (probe_status or "").strip().lower()
    err = str(error or "")
    from src.domains.runtime.engine.health import is_concurrent_occupied
    if is_concurrent_occupied(ps, "", err):
        return STATUS_UNKNOWN
    if ps == "ok":
        return STATUS_AVAILABLE
    if ps in ("spawn_failed", "model_unreachable"):
        return STATUS_DEGRADED
    if ps == "degraded":
        return STATUS_DEGRADED
    if ps in ("fail", "failed"):
        return STATUS_UNAVAILABLE if is_missing_cli_error(err) else STATUS_DEGRADED
    if ps == "skip":
        if is_missing_cli_error(err) or _PROBE_NOT_INSTALLED_RE.match(err):
            return STATUS_UNAVAILABLE
        return STATUS_UNKNOWN
    return STATUS_UNKNOWN


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
