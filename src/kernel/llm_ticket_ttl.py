from __future__ import annotations

import math
import os

DEFAULT_TASK_TIMEOUT_SECONDS = 3600
TICKET_TTL_BUFFER_SECONDS = 300
GRACE_EXTRA_MARGIN_SECONDS = 300


def llm_ticket_ttl_seconds() -> int:
    raw = (os.environ.get("RUNTIME_TASK_TIMEOUT") or "").strip()
    try:
        task_timeout = int(raw)
    except (TypeError, ValueError):
        task_timeout = DEFAULT_TASK_TIMEOUT_SECONDS
    if task_timeout <= 0:
        task_timeout = DEFAULT_TASK_TIMEOUT_SECONDS
    return task_timeout + TICKET_TTL_BUFFER_SECONDS


def llm_ticket_grace_default_seconds() -> int:
    return llm_ticket_ttl_seconds() + GRACE_EXTRA_MARGIN_SECONDS


def llm_ticket_grace_min_minutes() -> int:
    return int(math.ceil(llm_ticket_ttl_seconds() / 60.0))


def llm_ticket_grace_default_minutes() -> float:
    seconds = llm_ticket_grace_default_seconds()
    if seconds % 60 == 0:
        return float(seconds // 60)
    return math.ceil(seconds / 60.0)
