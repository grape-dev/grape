# Task: Issue #6190 — DEVOPS_EVENT_TYPE 对 a2a_event 复派发为空

- [x] 统一事件类型解析 helper（`type` / `event_type`）
- [x] `build_task_env` 写入 `DEVOPS_EVENT_TYPE`（空串不写）
- [x] 派发/重派/失败快照/对话入队/local direct 接线
- [x] 复派发字段组装与 local direct evt 按事件行补真值（事件行优先）
- [x] 失败快照任务行 event_type 统一走 `event_type_from_evt`
- [x] 文档说明 events 反推降级路径，`auto-review-pr` 技能入口落地反推兜底，`qa-cli` 补充反推口径说明
- [x] 新增回归测试并通过