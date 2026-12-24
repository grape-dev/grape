"""LLM 代理票据 TTL 与轮换宽限默认值的单一来源。

票据 TTL 由任务级看门狗 ``RUNTIME_TASK_TIMEOUT`` 加收尾缓冲派生（默认
3600s + 300s = 3900s）。轮换宽限期必须覆盖在途票据的最大剩余寿命，
因此 ``llm_broker`` 宽限默认值与策略校验共用本模块，避免
``security_rotation``（kernel）反向依赖 runtime 域、也避免两处魔数漂移。
"""
from __future__ import annotations

import math
import os

# rationale: 与 runtime 任务看门狗默认 RUNTIME_TASK_TIMEOUT=3600s 对齐（既有默认值）。
DEFAULT_TASK_TIMEOUT_SECONDS = 3600
# <undecided: 需任务看门狗收尾与 LLM 请求排干时序实测> INSUFFICIENT DATA TO VERIFY
TICKET_TTL_BUFFER_SECONDS = 300
#: 轮换默认宽限相对最大票 TTL 的额外余量（覆盖时钟偏差/收尾排干）
# <undecided: 需任务看门狗收尾与 LLM 请求排干时序实测> INSUFFICIENT DATA TO VERIFY
GRACE_EXTRA_MARGIN_SECONDS = 300


def llm_ticket_ttl_seconds() -> int:
    """LLM 代理票据最大 TTL（秒）：任务超时（默认 3600）+ 300s 缓冲。"""
    raw = (os.environ.get("RUNTIME_TASK_TIMEOUT") or "").strip()
    try:
        task_timeout = int(raw)
    except (TypeError, ValueError):
        task_timeout = DEFAULT_TASK_TIMEOUT_SECONDS
    if task_timeout <= 0:
        task_timeout = DEFAULT_TASK_TIMEOUT_SECONDS
    return task_timeout + TICKET_TTL_BUFFER_SECONDS


def llm_ticket_grace_default_seconds() -> int:
    """``llm_broker`` 省略 grace 配置时的默认宽限（秒）：票 TTL + 余量。"""
    return llm_ticket_ttl_seconds() + GRACE_EXTRA_MARGIN_SECONDS


def llm_ticket_grace_min_minutes() -> int:
    """满足宽限 >= 票 TTL 所需的最小 ``grace_minutes``（向上取整）。"""
    return int(math.ceil(llm_ticket_ttl_seconds() / 60.0))


def llm_ticket_grace_default_minutes() -> float:
    """``llm_broker`` 省略 grace 配置时的默认 ``grace_minutes`` 值。"""
    seconds = llm_ticket_grace_default_seconds()
    if seconds % 60 == 0:
        return float(seconds // 60)
    return math.ceil(seconds / 60.0)
