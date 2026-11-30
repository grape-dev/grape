# Task: Issue #4902

- [x] 新增 finish_reason 终态单一来源模块
- [x] liveness 补心跳 + 无进展双判据 stall_verdict
- [x] scheduler 超时/无进展收口写终态语义（failure_phase/finish_reason）
- [x] service/cascade 失败归因落 finish_reason/terminal/stalled
- [x] 事件/段/pipeline 聚合透出三元组
- [x] health_scorer 纳入 timeout_failed 与非零退出 completed
- [x] 聚合 mismatch（stage_not_advanced / no_delivery）
- [x] 回归用例：静默挂起 / 超时截断 / completed 无 PR 分支
- [x] 现有测试回归通过
