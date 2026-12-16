"""失败记账共享内核（Issue #6706）。

同因计数归一与指数退避计算只有这一份实现：autopilot 执行重试（#6694）与卡片节点
重派（#6706）都经本模块，避免两套计数口径漂移。

约定：
- 计数只在**同因**时累加：``error_code`` 与上一轮相同才 ``+1``，不同则从 1 起重来，
  否则「换了原因的偶发失败」会被算成同一条连败链。
- 退避从第 1 次失败起算（``base × 2^(n-1)``），封顶 ``cap``；首派（``n=0``）不延迟。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

#: 退避基数（秒）：第 n 次失败后等待 base × 2^(n-1)。与 #6694 既有常量同值。
DEFAULT_BACKOFF_BASE_SECONDS = 60
#: 退避封顶（秒）：长时间连败不得把下一次尝试推到无穷远。
DEFAULT_BACKOFF_CAP_SECONDS = 1800


def next_consecutive(prev_error_code: str, prev_consecutive, error_code: str) -> int:
    """同因失败计数归一：与上一轮同因则 +1，否则从 1 起。"""
    prev_code = str(prev_error_code or "")
    prev_n = int(prev_consecutive or 0)
    return (prev_n + 1) if prev_code == str(error_code or "") else 1


def compute_backoff_seconds(consecutive, base_seconds=DEFAULT_BACKOFF_BASE_SECONDS,
                            cap_seconds=DEFAULT_BACKOFF_CAP_SECONDS) -> int:
    """第 ``consecutive`` 次失败后的退避秒数：``base × 2^(n-1)``，封顶 ``cap``。

    ``consecutive <= 0``（尚未失败）返回 0——首派不延迟。
    """
    n = int(consecutive or 0)
    if n <= 0:
        return 0
    base = max(int(base_seconds or DEFAULT_BACKOFF_BASE_SECONDS), 1)
    cap = max(int(cap_seconds or DEFAULT_BACKOFF_CAP_SECONDS), 1)
    return min(base * (2 ** (n - 1)), cap)


def compute_backoff_until(consecutive, now: datetime, *,
                          base_seconds=DEFAULT_BACKOFF_BASE_SECONDS,
                          cap_seconds=DEFAULT_BACKOFF_CAP_SECONDS) -> str:
    """退避到期时刻（ISO 字符串，UTC）；``consecutive <= 0`` 时返回空串（无退避）。"""
    delay = compute_backoff_seconds(consecutive, base_seconds, cap_seconds)
    if delay <= 0:
        return ""
    _now = now if now is not None else datetime.now(timezone.utc)
    if _now.tzinfo is None:
        _now = _now.replace(tzinfo=timezone.utc)
    return (_now + timedelta(seconds=delay)).isoformat()