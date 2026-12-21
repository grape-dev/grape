# Issue #7247 任务拆解

- [x] 派发失败响应保留事件 seq（a2a_dispatch 早退 + webhook 异常兜底）。
- [x] 回读 events.failure_info / failed_node 并回显。
- [x] 两态 dispatch_outcome 与 suggested_command 透出。
- [x] 契约字段补充。
- [x] 回归测试：派发异常端到端回显、seq=0 未派发、既有失败诊断用例。
