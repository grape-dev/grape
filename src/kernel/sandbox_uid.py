from __future__ import annotations

import uuid

_UID_RE_HEX = "0-9a-f"


def new_provider_uid() -> str:
    return str(uuid.uuid4())


def is_uid_str(value) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip().lower()
    if len(v) != 36:
        return False
    try:
        return str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False
def new_row_uid() -> str:
    return str(uuid.uuid4())
