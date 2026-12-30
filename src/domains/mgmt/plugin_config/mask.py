from __future__ import annotations

from typing import Any

from src.domains.mgmt.auth.vault import is_credential_name, is_handle

MASK = "***"


def mask_config(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            key: (MASK if _is_sensitive(key, value) else mask_config(value))
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [mask_config(item) for item in obj]
    if isinstance(obj, str) and is_handle(obj):
        return MASK
    return obj


def drop_mask_placeholders(config: dict, existing: dict | None) -> dict:
    existing = existing if isinstance(existing, dict) else {}
    result = {}
    for key, value in config.items():
        if value == MASK and _is_sensitive(str(key), existing.get(key)):
            continue
        result[key] = value
    return result


def _is_sensitive(key: Any, value: Any) -> bool:
    if is_credential_name(str(key)):
        return True
    return isinstance(value, str) and is_handle(value)
