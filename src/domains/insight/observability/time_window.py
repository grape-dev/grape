from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from src.kernel.time_utils import parse_event_time


class InvalidTimeRange(ValueError):

    def __init__(self, param: str, raw: str) -> None:
        self.param = param
        self.raw = raw
        super().__init__(
            f"invalid {param}: {raw!r} — expect ISO-8601 (with or without tz offset) "
            "or relative duration like 45s/30m/1h/7d"
        )


_REL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_REL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$")


def normalize_bound(raw: str, param: str) -> "str | None":
    s = str(raw or "").strip()
    if not s:
        return None
    m = _REL_RE.match(s)
    if m:
        seconds = float(m.group(1)) * _REL_UNITS[m.group(2)]
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    try:
        return parse_event_time(s).isoformat()
    except ValueError as e:
        raise InvalidTimeRange(param, s) from e


def resolve_window(since: str, until: str) -> "tuple[str | None, str | None]":
    return (normalize_bound(since, "since"), normalize_bound(until, "until"))
