"""mgmt 域的数值配置项解析（B2）。

口径（与 src/api/frontend_flags.py 的字符串校验一致，但这里返回数值）：

- 缺省/空白 → ``None``（= 未配置，调用方走保守语义，不发明默认值）；
- 非数值、负数、``inf`` / ``nan`` / ``1e999`` 这类非有限值 → ``None``；
- 合法有限值 → 该数值。

非有限值必须显式拒绝：``float("inf")`` 会让 ``math.isfinite`` 之外的实现把
``int()`` 抛出 ``OverflowError``（模块导入即崩），或把 TTL 变成「永不过期」。
"""
from __future__ import annotations

import math
import os


def non_negative_number(name: str) -> float | None:
    """非负有限数值配置；非法/非有限/缺省返回 None。"""
    raw = str(os.environ.get(name, "")).strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def non_negative_int(name: str) -> int | None:
    """非负整数配置；非法/非有限/缺省返回 None。"""
    value = non_negative_number(name)
    if value is None or not value.is_integer():
        return None
    return int(value)
