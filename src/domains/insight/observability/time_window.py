"""可观测性读侧时间窗口归一（Issue #6936）。

`obs_log` / `grape_t_plugin_call_logs` 的 ts 写侧统一为 UTC ISO（normalize_event_time）；
读侧 since/until 必须先归一到同一口径再下推 SQL——存储值与过滤值都是 ISO 字符串，
字典序比较要求两侧同为 UTC，否则 `+08:00` 窗口整体右移、`1h` 被当字面串。

契约（Insight #6936 / #5039 显式契约）：
- 带时区（`Z` / `±HH:MM`）→ 转 UTC ISO；
- 无偏移 → 按 backend 语义补时区（mysql=CST / sqlite=UTC），复用
  `src.kernel.time_utils.normalize_event_time`；
- 相对时长（`45s` / `30m` / `1h` / `7d`）→ now − 时长（UTC ISO）；
- 其余无法解析 → `InvalidTimeRange`（路由转 400），禁止静默按字面串下推。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from src.kernel.time_utils import normalize_event_time


class InvalidTimeRange(ValueError):
    """since/until 无法归一。路由层转 400，不得静默按字面串比较。"""

    def __init__(self, param: str, raw: str) -> None:
        self.param = param
        self.raw = raw
        super().__init__(
            f"invalid {param}: {raw!r} — expect ISO-8601 (with or without tz offset) "
            "or relative duration like 45s/30m/1h/7d"
        )


#: 相对时长单位 → 秒（#5039 口径：相对时间 = now − 时长，两端同义）
_REL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_REL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$")


def _iso_parseable(s: str) -> bool:
    """与 normalize_event_time 同一解析分支探测（Z / 偏移 / 无偏移含空格分隔）。"""
    try:
        if s.endswith("Z"):
            datetime.fromisoformat(s[:-1] + "+00:00")
        elif len(s) > 10 and ("+" in s[10:] or "-" in s[10:]):
            datetime.fromisoformat(s)
        else:
            datetime.fromisoformat(s.replace(" ", "T"))
        return True
    except ValueError:
        return False


def normalize_bound(raw: str, param: str) -> "str | None":
    """单个窗口边界归一：空 → None；相对时长 → now−时长；ISO → UTC ISO；非法 → 抛错。"""
    s = str(raw or "").strip()
    if not s:
        return None
    m = _REL_RE.match(s)
    if m:
        seconds = float(m.group(1)) * _REL_UNITS[m.group(2)]
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    if not _iso_parseable(s):
        raise InvalidTimeRange(param, s)
    return normalize_event_time(s)


def resolve_window(since: str, until: str) -> tuple:
    """读侧时间窗口统一入口：返回生效 (since, until)（UTC ISO 或 None）。"""
    return (normalize_bound(since, "since"), normalize_bound(until, "until"))
