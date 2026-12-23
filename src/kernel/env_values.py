"""env 覆盖值解析收口（CS-04）：int/float、非法/空值回落默认、下限夹紧。

此前 create_task_metrics / repo_archive_watch 各自手写同构的
``os.environ.get`` + strip + try/parse + 回落 + 夹紧样板（4 份拷贝），
本模块按「一次解析一个值」收口，语义与原实现逐一等同：

- env 未设置 / 空白 → default（不改行为）；
- 非法值（TypeError/ValueError）→ default（显式回落，不抛）；
- 解析成功且 ``minimum`` 给定 → ``max(minimum, v)`` 夹紧；
- 上限夹紧不在此层做（如 alert_threshold 依赖 ``_max_threshold`` 的组合
  语义），由调用方组合。
"""
from __future__ import annotations

import logging
import math
import os

log = logging.getLogger(__name__)


def env_int(name: str, default: int, minimum: int | None = None) -> int:
    """读 env 整数值：空/非法回落 default，可选下限夹紧。"""
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("env %s=%r invalid int, fallback %r", name, raw, default)
        return default
    return max(minimum, v) if minimum is not None else v


def env_float(name: str, default: float, minimum: float | None = None) -> float:
    """读 env 浮点值：空/非法回落 default，可选下限夹紧。"""
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("env %s=%r invalid float, fallback %r", name, raw, default)
        return default
    if not math.isfinite(v):
        log.warning("env %s=%r non-finite float, fallback %r", name, raw, default)
        return default
    return max(minimum, v) if minimum is not None else v


def env_positive_float(name: str, default: float) -> float:
    """读 env 正浮点值：空/非法/非正回落 default（CS1-14 收口，两份拷贝合一）。"""
    v = env_float(name, default)
    if v > 0:
        return v
    raw = os.environ.get(name)
    if raw is not None and str(raw).strip() != "":
        log.warning("env %s=%r non-positive, fallback %r", name, raw, default)
    return default


def env_positive_int(name: str, default: int) -> int:
    """读 env 正整数值：空/非法/非正回落 default。"""
    v = env_int(name, default)
    if v > 0:
        return v
    raw = os.environ.get(name)
    if raw is not None and str(raw).strip() != "":
        log.warning("env %s=%r non-positive, fallback %r", name, raw, default)
    return default


def env_flag_on(value) -> bool:
    """布尔入参原样返回；字符串按 1/true/on/yes（大小写不敏感）判真。"""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "on", "yes")
