from __future__ import annotations

import os


def opt_truncate(text: str, env_name: str) -> str:
    raw = os.environ.get(env_name, "")
    if not raw:
        return text
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        return text
    return text[:limit] if limit > 0 else text
