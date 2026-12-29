from __future__ import annotations

import json
import os

from src.kernel.config import log
from src.kernel.scene_custom_env import (
    CUSTOM_ENV_ALLOW_KEY,
    is_reserved_name,
    is_secret_name,
    is_upper_name,
)

DECLARATION_RELPATH = os.path.join(".grape", "task-env.json")
DECLARED_ENV_FIELD = "env"

MAX_DECLARED_VARS = 64
MAX_DECLARED_VALUE_CHARS = 4096
MAX_DECLARED_SERIALIZE_CHARS = 96 * 1024

HOSTILE_ENV_NAMES = frozenset({
    "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PS4", "IFS",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP",
    "NODE_OPTIONS", "NODE_PATH", "PERL5LIB", "PERL5OPT", "RUBYOPT",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOSTS",
    "NPM_CONFIG_REGISTRY", "NPM_CONFIG_CACHE", "YARN_REGISTRY",
    "YARN_NPM_REGISTRY_SERVER", "YARN_CACHE_FOLDER", "PNPM_CONFIG_REGISTRY",
    "PNPM_CONFIG_STORE_DIR", "NODE_TLS_REJECT_UNAUTHORIZED",
    "UV_INDEX_URL", "CARGO_NET_GIT_FETCH_WITH_CLI",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
})

WEB_SERVER_TIMEOUT_KEY = "PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"
DEFAULT_WEB_SERVER_TIMEOUT_MS = 120_000
MAX_WEB_SERVER_TIMEOUT_MS = 900_000
WEB_SERVER_TIMEOUT_SETTING = "GRAPE_PLAYWRIGHT_WEB_SERVER_TIMEOUT_MS"


def _positive_int(value, default: int) -> int:
    try:
        parsed = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def web_server_timeout_ms() -> int:
    configured = _positive_int(os.environ.get(WEB_SERVER_TIMEOUT_SETTING, ""),
                               DEFAULT_WEB_SERVER_TIMEOUT_MS)
    return min(configured, MAX_WEB_SERVER_TIMEOUT_MS)


def declaration_rejection(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        return "empty_name"
    if not is_upper_name(text):
        return "name_not_upper"
    if is_reserved_name(text):
        return "platform_reserved"
    if text in HOSTILE_ENV_NAMES:
        return "hostile_runtime_control"
    if is_secret_name(text):
        return "credential_shaped"
    return ""


def coerce_declared_value(value) -> str | None:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        return None
    if "\x00" in value or len(value) > MAX_DECLARED_VALUE_CHARS:
        return None
    return value


def parse_declared_env(text: str, *, source: str = "") -> dict:
    if not (text or "").strip():
        return {}
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        log.warning("task env declaration unparsable (%s): %s", source or "-", exc)
        return {}
    if not isinstance(payload, dict):
        log.warning("task env declaration must be a JSON object (%s), ignored",
                    source or "-")
        return {}
    declared = payload.get(DECLARED_ENV_FIELD)
    if declared is None:
        return {}
    if not isinstance(declared, dict):
        log.warning("task env declaration field %r must be an object (%s), ignored",
                    DECLARED_ENV_FIELD, source or "-")
        return {}
    accepted: dict = {}
    rejected: dict = {}
    for name, raw in declared.items():
        if len(accepted) >= MAX_DECLARED_VARS:
            rejected[str(name)] = "too_many_vars"
            continue
        reason = declaration_rejection(name)
        if reason:
            rejected[str(name)] = reason
            continue
        value = coerce_declared_value(raw)
        if value is None:
            rejected[str(name)] = "value_not_scalar"
            continue
        accepted[str(name).strip()] = value
    if rejected:
        log.warning("task env declaration rejected %s (%s)",
                    sorted(rejected.items()), source or "-")
    return accepted


def load_declared_env(workdir: str, *, read_text=None) -> dict:
    if not workdir:
        return {}
    path = os.path.join(workdir, DECLARATION_RELPATH)
    reader = read_text or (lambda p: _read_local_text(p))
    try:
        text = reader(path)
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("task env declaration unreadable (%s): %s", path, exc)
        return {}
    return parse_declared_env(text, source=path)


def _read_local_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def platform_env_defaults() -> dict:
    return {WEB_SERVER_TIMEOUT_KEY: str(web_server_timeout_ms())}


def _custom_allow_map(env: dict) -> dict:
    raw = env.get(CUSTOM_ENV_ALLOW_KEY) or ""
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        parsed = []
    if isinstance(parsed, dict):
        return {str(k): v for k, v in parsed.items() if k}
    if isinstance(parsed, list):
        return {str(k): env.get(str(k), "") for k in parsed if k}
    return {}


def _project_allow_size(env: dict, names, _values: dict | None = None) -> int:
    allow = _custom_allow_map(env)
    _src = _values if _values is not None else env
    allow.update({str(name): _src.get(str(name), env.get(str(name), "")) for name in names if name})
    return len(json.dumps(allow, ensure_ascii=False))


def _register_allow(env: dict, names) -> None:
    allow = _custom_allow_map(env)
    allow.update({str(name): env.get(str(name), "") for name in names if name})
    _serialized = json.dumps(allow, ensure_ascii=False)
    if len(_serialized) > MAX_DECLARED_SERIALIZE_CHARS:
        log.warning("task-env declaration rejected: serialized %d chars exceeds "
                    "single-string budget %d",
                    len(_serialized), MAX_DECLARED_SERIALIZE_CHARS)
        raise ValueError("declared env exceeds single-string budget; "
                         "declaration rejected before any env mutation")
    env[CUSTOM_ENV_ALLOW_KEY] = _serialized


def apply_declared_env(env: dict, workdir: str, *, label: str = "",
                       read_text=None) -> dict:
    summary = {"path": "", "declared": [], "applied": []}
    if not isinstance(env, dict):
        return summary
    if workdir:
        summary["path"] = os.path.join(workdir, DECLARATION_RELPATH)
    declared = load_declared_env(workdir, read_text=read_text)
    summary["declared"] = sorted(declared)

    items = platform_env_defaults()
    items.update(declared)
    if WEB_SERVER_TIMEOUT_KEY in declared:
        configured = _positive_int(declared[WEB_SERVER_TIMEOUT_KEY],
                                   DEFAULT_WEB_SERVER_TIMEOUT_MS)
        items[WEB_SERVER_TIMEOUT_KEY] = str(min(configured, MAX_WEB_SERVER_TIMEOUT_MS))

    applied: list[str] = []
    _would_apply = [name for name, _v in items.items() if name not in env]
    if _would_apply:
        _probe = _project_allow_size(env, _would_apply, _values=items)
        if _probe > MAX_DECLARED_SERIALIZE_CHARS:
            log.warning("task-env declaration rejected as a whole batch: projected "
                        "allow-list %d chars exceeds single-string budget %d; no key "
                        "written into env",
                        _probe, MAX_DECLARED_SERIALIZE_CHARS)
            summary["applied"] = []
            return summary
    for name, value in items.items():
        if name in env:
            continue
        env[name] = value
        applied.append(name)
    if applied:
        _register_allow(env, applied)
        log.info("%stask env declaration applied: %s (source=%s)",
                 label or "", sorted(applied), summary["path"] or "-")
    summary["applied"] = sorted(applied)
    return summary
