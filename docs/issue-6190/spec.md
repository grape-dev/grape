# Spec: Issue #6190 — DEVOPS_EVENT_TYPE 对 a2a_event 复派发为空

> 来源：Issue #6190（用户反馈 27480）| 优先级 P1 | 类型 bug
> 目标分支：weekly-mys

## Objective

a2a_event 复派发任务启动时，服务端在统一 env 组装点写入真实事件类型
`DEVOPS_EVENT_TYPE=a2a_event`，与 issue_opened / issue_comment 口径一致；
技能入口在变量缺失时按 `issues detail` 的 events 反推并记录降级边界。

## Scope

### In Scope
- 任务派发/复派发的统一 env 注入点（`build_task_env`）写入事件类型。
- 重派/排队链路事件重建后仍能解析事件类型（`type` / `event_type` 两种键）。
- 技能侧 events 反推降级路径文档说明。

### Out of Scope
- 不改变事件去重、派发对象确定、重派与超时判定等编排规则。
- 不新增对外接口或字段契约。

## Acceptance Criteria
- [x] a2a 复派发任务中 `DEVOPS_EVENT_TYPE` 非空且值为 `a2a_event`
- [x] issue_opened / issue_comment / a2a_event 三类入口均注入对应事件类型
- [x] 技能入口在变量缺失时具备 events 反推兜底，并在文档说明降级路径
- [x] 现有测试通过，新增测试覆盖三类入口注入与复派发兜底