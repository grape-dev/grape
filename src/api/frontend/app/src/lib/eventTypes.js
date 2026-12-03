// 系统「时间线留痕」事件类型 —— 与后端同源：
//   src/domains/runtime/engine/cleanup.py::_TIMELINE_EVENT_TYPES
//   src/domains/runtime/migrations_ddl.py:111（NOT IN 同一清单）
// 这类行由 stall_observe / 人工重派写入，**不携带任务**：执行归属在 payload.task_id /
// payload.event_seq 指向的真实任务与原事件上，自身 status 由被引用任务终态收敛。
// 因此它们不是执行事件：列表不展示、详情不给执行语义（终止/重派都无意义）。
// 新增留痕类型时只改这里，三个视图统一引用，避免四处漂移（架构审查 A8 / CS1-14）。
export const TIMELINE_EVENT_TYPES = ['runtime_retry', 'runtime_stalled', 'runtime_blocked']

export function isTimelineTrace(ev) {
  return TIMELINE_EVENT_TYPES.indexOf(String((ev && ev.event_type) || '')) >= 0
}

export function withoutTimelineTrace(list) {
  return (Array.isArray(list) ? list : []).filter((ev) => !isTimelineTrace(ev))
}