from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

__all__ = [
    "row_to_card_raw",
    "SEMANTIC_EMPTY_KEYS",
    "JSON_CARD_KEYS",
    "decode_card_value",
]

JSON_CARD_KEYS = frozenset({
    "webhook_action_map",
    "webhook_body_paths",
    "webhook_content_key_paths",
    "webhook_redact_keys",
    "webhook_object_family_paths",
})


def decode_card_value(key: str, value: Any) -> Any:
    if key not in JSON_CARD_KEYS or not isinstance(value, str) or not value.strip():
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value

_NON_CARD_COLUMNS = frozenset({"id", "provider", "source", "config_hash", "created_at", "updated_at", "enabled"})

SEMANTIC_EMPTY_KEYS = frozenset({"token_storage_field", "webhook_token_field"})


def row_to_card_raw(
    row: Mapping[str, Any],
    columns: Iterable[str],
    skip: Iterable[str] = (),
) -> dict:
    skipped = _NON_CARD_COLUMNS | frozenset(skip)
    out: dict[str, Any] = {}
    for col in columns:
        if col in skipped:
            continue
        value = row.get(col)
        if value is None:
            continue
        if value == "" and col not in SEMANTIC_EMPTY_KEYS:
            continue
        out[col] = decode_card_value(col, value)
    return out
