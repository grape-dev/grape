from __future__ import annotations

import hashlib
import json
from typing import Any

DOC_KEY_PREFIX = "_"


def strip_doc_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: strip_doc_keys(v)
            for k, v in value.items()
            if not (isinstance(k, str) and k.startswith(DOC_KEY_PREFIX))
        }
    if isinstance(value, (list, tuple)):
        return [strip_doc_keys(v) for v in value]
    return value


def canonical_json(payload: Any) -> str:
    return json.dumps(
        strip_doc_keys(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def canonical_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
