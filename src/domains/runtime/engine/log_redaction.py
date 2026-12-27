from __future__ import annotations

import json
import logging
import os
import threading

from src.domains.runtime.agents.sandbox.redact import (
    MIN_SECRET_VALUE_LEN, MIN_VALUE_FOR_MASK,
    RedactEngine, is_credential_key, mask_secret_value,
)

log = logging.getLogger("devops-bot")

_CONFIG_DIR = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
_CONFIG_DIR = os.path.join(_CONFIG_DIR, "configs")

_SECRET_KEY_MARKERS = (
    "secret", "password", "passwd", "passphrase", "pwd", "pass", "pw",
    "apikey", "api_key", "api-key", "token",
    "private_key", "private-key", "access_key", "access-key",
    "client_id", "credential", "repo-cr", "repo_cr",
)
_NON_SECRET_KEY_SUFFIXES = ("url", "uri", "endpoint")
_SCHEMA_KEY_SUFFIXES = frozenset({
    "symbol", "field", "fields", "readme", "note", "notes",
    "description", "doc", "docs",
})


def _is_schema_key(name: str) -> bool:
    if name.startswith("_"):
        return True
    return name.rsplit("_", 1)[-1] in _SCHEMA_KEY_SUFFIXES


def _looks_like_secret(value: str) -> bool:
    return bool(value) and not any(ch.isspace() for ch in value)


_SECRETS_LOCK = threading.Lock()
_SECRETS_CACHE: dict[str, tuple[str, ...]] = {}


def _collect_secret_values(obj, out: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            name = str(key or "").strip().lower()
            if _is_schema_key(name):
                continue
            if isinstance(value, str):
                if (len(value) >= MIN_SECRET_VALUE_LEN
                        and _looks_like_secret(value)
                        and not name.endswith(_NON_SECRET_KEY_SUFFIXES)
                        and any(m in name for m in _SECRET_KEY_MARKERS)):
                    out.append(value)
            else:
                _collect_secret_values(value, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_secret_values(item, out)


def _load_config_secrets(config_dir: str) -> tuple[str, ...]:
    values: list[str] = []
    paths = []
    for name in ("oauth-providers.json", "global-bot-token.json"):
        paths.append(os.path.join(config_dir, name))
    platforms_dir = os.path.join(config_dir, "platforms")
    if os.path.isdir(platforms_dir):
        paths.extend(os.path.join(platforms_dir, n)
                     for n in sorted(os.listdir(platforms_dir)) if n.endswith(".json"))
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                _collect_secret_values(json.load(f) or {}, values)
        except Exception as e:
            log.warning(f"log redaction: skip unreadable config "
                        f"{os.path.basename(path)}: {type(e).__name__}")
            continue
    return tuple(dict.fromkeys(values))


def platform_secret_values(config_dir: str | None = None) -> tuple[str, ...]:
    key = config_dir or _CONFIG_DIR
    with _SECRETS_LOCK:
        cached = _SECRETS_CACHE.get(key)
        if cached is None:
            cached = _load_config_secrets(key)
            _SECRETS_CACHE[key] = cached
        return cached


def log_redact_engine(secret_values=None, *, placeholder: bool = False) -> RedactEngine:
    values = list(secret_values or ())
    values.extend(platform_secret_values())
    return RedactEngine(secret_values=values, mask=not placeholder)


def redact_text(text, engine: RedactEngine) -> str:
    if not isinstance(text, str) or not text:
        return text
    return engine.redact(text).text


def _redact_embedded_json(text: str, engine: RedactEngine):
    stripped = text.strip()
    if engine.masking and stripped[:1] in ("{", "["):
        try:
            parsed = json.loads(stripped)
            masked = redact_structure(parsed, engine)
        except (ValueError, TypeError, RecursionError):
            return redact_text(text, engine)
        if masked == parsed:
            return text
        return json.dumps(masked, ensure_ascii=False)
    return redact_text(text, engine)


def redact_structure(value, engine: RedactEngine):
    if isinstance(value, str):
        return _redact_embedded_json(value, engine)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if (isinstance(v, str) and len(v) >= MIN_VALUE_FOR_MASK
                    and is_credential_key(k) and engine.masking):
                out[k] = mask_secret_value(v)
            else:
                out[k] = redact_structure(v, engine)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_structure(v, engine) for v in value]
    return value


_MESSAGE_TEXT_FIELDS = ("data", "content", "input", "output")


def redact_message(message, engine: RedactEngine) -> dict:
    if not isinstance(message, dict):
        return message
    out = dict(message)
    for key in _MESSAGE_TEXT_FIELDS:
        if key in out:
            out[key] = redact_structure(out[key], engine)
    return out
