"""系统留痕事件的唯一口径（时间线折叠 / 最新事件聚合 / 重派门禁共用）。

这些留痕事件由 `stall_observe.record_observability_timeline` 写入（source=system、
actor=grape-runtime），天生没有任务、没有引擎、没有执行日志：真正的执行挂在
`payload.event_seq`（或 `payload.task_id` 反查）指向的原事件上。它们可以出现在
时间线里，但不能被当成执行载体任何地方「顶替」原节点状态，也不能作为重派/A2A
的目标。

单一声明点：改这里即可同时影响读侧判定、写侧清扫与聚合查询；这里放在 kernel
（无业务依赖），避免 `src/api` / `src/domains` 之间为了共用清单互相上行导入。
"""

# 留痕事件类型（重派 / 停滞 / 阻塞 / 处置）
SYSTEM_TRACE_EVENT_TYPES = ("runtime_retry", "runtime_stalled", "runtime_blocked", "runtime_disposal")

# 留痕种类（下发给前端，前端只按它选文案与徽标）
TRACE_KIND_BY_EVENT_TYPE = {
    "runtime_retry": "retry",
    "runtime_stalled": "stalled",
    "runtime_blocked": "blocked",
    "runtime_disposal": "disposal",
}

# 写入方标识（record_observability_timeline 固定写这两列）
TRACE_ACTOR = "grape-runtime"
TRACE_SOURCE = "system"


def is_system_trace_event(e) -> bool:
    """判断事件是否为系统留痕（非执行载体）。

    读侧两列任一命中即认定，避免老行缺列时漏判。
    """
    if not isinstance(e, dict):
        return False
    if str(e.get("event_type") or "") not in SYSTEM_TRACE_EVENT_TYPES:
        return False
    return (
        str(e.get("actor") or "") == TRACE_ACTOR
        or str(e.get("source") or "") == TRACE_SOURCE
    )