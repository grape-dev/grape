from __future__ import annotations

import re

from src.domains.runtime.engine.payload_guard import (
    _is_placeholder_ref as _pg_placeholder_ref,
)
from src.domains.runtime.engine.payload_guard import (
    _is_placeholder_value as _pg_placeholder_value,
)

_SECRET_HASH_RE = re.compile(r"^\$[A-Za-z0-9]+\$")

_MIXED_REF_RE = re.compile(r"\$[A-Za-z_{(]|`[^`]+`")


def _strip_wrapping_quotes(value: str) -> str:
    raw = (value or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("\"", "'"):
        return raw[1:-1].strip()
    return raw


def _looks_like_secret_hash(value: str) -> bool:
    return bool(_SECRET_HASH_RE.match(value or ""))


def is_reference_or_placeholder(value) -> bool:
    v = _strip_wrapping_quotes(str(value or ""))
    if not v:
        return True
    if _looks_like_secret_hash(v):
        return False
    return _pg_placeholder_value(v) or _pg_placeholder_ref(v)


def is_uncertain_reference(value) -> bool:
    v = _strip_wrapping_quotes(str(value or ""))
    if not v or _looks_like_secret_hash(v) or is_reference_or_placeholder(v):
        return False
    return bool(_MIXED_REF_RE.search(v))
