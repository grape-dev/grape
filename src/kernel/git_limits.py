"""git 超时上限的单一事实源：引擎建树与沙箱后端建箱共用同一份取值。

两条路径都对大仓执行 clone/fetch，各自写死一份就会一侧放开、另一侧照旧被杀；
调用方只在此基础上叠加自己的任务级收敛，不再各自解析 env。
"""
from __future__ import annotations

import math
import os

#: clone/fetch 单次窗口的 env 覆盖名，优先级高于 DEFAULT_GIT_CLONE_TIMEOUT。
GRAPE_GIT_CLONE_TIMEOUT_ENV = "GRAPE_GIT_CLONE_TIMEOUT"

#: 明确业务要求：大仓 repo_base clone/fetch 必须拿到 600s 的完整窗口，不得被看门狗夹短。
#: <undecided: 大仓 repo_base clone/fetch 耗时分布（p95/p99），用于确认 600s 是否够用>
DEFAULT_GIT_CLONE_TIMEOUT = 600.0

#: 与无进展看门狗阈值之间保留余量的 env 覆盖名。
GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV = "GRAPE_GIT_CLONE_WATCHDOG_MARGIN"

_DEFAULT_WATCHDOG_MARGIN = 30.0


def _positive_seconds(raw) -> "float | None":
    """正数秒；空/非数字/非正/非有限值一律视为脏值返回 None。

    非有限值（``inf``、``1e400``）必须挡在这里：``int()`` 对无穷会抛
    OverflowError，脏 env 会把建树/建箱的超时解析直接打崩，而不是回落默认值。
    """
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value if value > 0 else None


def resolve_clone_timeout(default: "float | None" = None) -> int:
    """clone/fetch 单次窗口（整秒，int）：env 优先，脏值回落 ``default`` 或共享默认值。

    取整就在这里做一次，调用方不再对结果取整——否则同一个 env 会在引擎侧
    得到 600.5s、在建箱侧被截成 600s，两侧窗口不一致。
    """
    fallback = DEFAULT_GIT_CLONE_TIMEOUT if default is None else default
    value = _positive_seconds(os.environ.get(GRAPE_GIT_CLONE_TIMEOUT_ENV))
    # 正的小数取整后可能落到 0（0.5 秒），0 会让调用方立刻超时而不是回落，
    # 故下限钉在 1 秒；上限由看门狗预算再收敛。
    return max(1, int(fallback if value is None else value))


def resolve_watchdog_margin() -> float:
    """clone/fetch 与无进展看门狗之间保留的余量（秒）：env 优先，脏值回落默认。"""
    return (_positive_seconds(os.environ.get(GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV))
            or _DEFAULT_WATCHDOG_MARGIN)


# 余量只经 resolve_watchdog_margin() 读取（调用期），不在模块导入时定格快照：
# 与 resolve_clone_timeout() 同一语义，进程内改 env 两侧都生效。
# <undecided: 看门狗与 clone/fetch 失败时序的实测余量>
