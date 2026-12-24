# Spec: Issue #5426 — 收尾写操作 503/熔断吞产出与伪成功

> 目标分支：weekly-mys | 来源：Issue #5426 上游 Spec v2

## Objective
任务收尾阶段发布结论/评论的平台 API 调用遭遇 credential 维度 5xx/熔断时：
- 产出与错误分开记录，result 保留既有产出；
- 事件不再按纯 completed 计为成功；
- credential 熔断窗口随事件可观测；
- 巡检/健康分口径同步纠偏。

## Scope
- 识别「result 被 5xx/网关不可用/credential 熔断错误整体替换」的收尾形态。
- complete_task 用任务消息中最近一条正常 agent 正文恢复产出，错误落结构化字段。
- 新增终态 `completed_with_errors`，不计成功。
- failure_info 透出 session_circuit_open/until 等熔断窗口字段。
- 健康分聚合把 `completed_with_errors` 与错误 result 计为非成功。

## Out of Scope
- 调整熔断阈值、时长与恢复策略。
- 重构任务日志存储与大盘。

## Acceptance Criteria
- 收尾 503/熔断时 result 保留既有产出，错误单独可读。
- 事件任务状态不为纯成功（finish_reason=completed_with_errors）。
- 熔断 open/close 窗口可从 failure_info 或 session_state 查询。
- 健康分/巡检不把该类事件计为成功。
- 新增测试覆盖错误识别、产出恢复与错误路径。
