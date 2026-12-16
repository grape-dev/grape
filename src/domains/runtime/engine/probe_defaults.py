"""引擎探活缺省参数的唯一来源。

Issue #6187：探针会话复用（session/resume）把「每轮新建 Hermes 会话」压到稳态
0 条之后，剩余噪声与 LLM 空转全部与**探针频率**线性相关（每轮一次 prompt 即一次
title_generation），因此默认间隔由 600s 上调为 1800s。

为什么单独建叶子模块：worker 侧周期探测（``engine/agent.py::_PROBE_INTERVAL``）、
server 侧 re-register 守卫的新鲜窗口（``routes/runtime.py::_resolve_probe_fresh_window``，
缺省 = 2×间隔）、以及 insight 侧探活循环（``insight/observability/engine_probe.py``）
必须共用**同一缺省值**——窗口短于间隔会让 #700 的 healthy 抖动复发，两个驱动不同源
还会互相抵消降噪收益。

Issue #6187 复审 F2：三个消费面不仅共用缺省值，``RUNTIME_PROBE_INTERVAL`` 的
解析（整数校验 / 1~86400 范围校验 / 非法值告警回退）也收敛到本模块的
``resolve_probe_interval_seconds()`` 单一函数——此前 worker 侧导入期 ``int()`` 对
非法值直接 ValueError（模块起不来），server 侧却回退打 warning，同一判定两个方向；
insight 循环又完全不读 env。收敛后三面行为一致。本模块只依赖标准库，不 import
任何项目模块（叶子），不新增模块级导入边，不影响 check-arch R5 环白名单的集合口径。
"""

import logging
import os

DEFAULT_PROBE_INTERVAL_SECONDS = 1800
_PROBE_INTERVAL_MIN = 1
_PROBE_INTERVAL_MAX = 86400

log = logging.getLogger("devops-bot")


def resolve_probe_interval_seconds() -> int:
    """解析探活间隔（秒）——worker 周期 / server 新鲜窗口 / insight 循环三面同源。

    ``RUNTIME_PROBE_INTERVAL`` 覆盖缺省值；非整数或超出 [1, 86400] 范围时记一条
    warning 并回退 ``DEFAULT_PROBE_INTERVAL_SECONDS``（不抛异常——import 期崩溃会让
    worker 侧 agent 模块起不来，比误配本身更坏）。
    """
    raw = (os.environ.get("RUNTIME_PROBE_INTERVAL") or "").strip()
    if not raw:
        return DEFAULT_PROBE_INTERVAL_SECONDS
    try:
        value = int(raw)
    except ValueError:
        log.warning(f"RUNTIME_PROBE_INTERVAL 非法值 '{raw}'（非整数），"
                    f"回退默认 {DEFAULT_PROBE_INTERVAL_SECONDS}s")
        return DEFAULT_PROBE_INTERVAL_SECONDS
    if value < _PROBE_INTERVAL_MIN or value > _PROBE_INTERVAL_MAX:
        log.warning(f"RUNTIME_PROBE_INTERVAL 非法值 '{raw}'（超出 1~86400 范围），"
                    f"回退默认 {DEFAULT_PROBE_INTERVAL_SECONDS}s")
        return DEFAULT_PROBE_INTERVAL_SECONDS
    return value
