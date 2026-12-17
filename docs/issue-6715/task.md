# Task: Issue #6715

- [x] `issue.no_dispatch` 列：schema DDL + 注册式迁移 202612130002
- [x] `ensure_issue_task` 持久化标记（新建/复用），`create_task_via_issue` 传入
- [x] `persist_issue_no_dispatch` / `is_issue_dispatch_suppressed`（标记早写 + 唯一读口）
- [x] `event_pipeline.run_pipeline` issue_opened 派发入口守卫 + 审计
- [x] webhook 接入侧（gitcode/github/generic）守卫 + 审计
- [x] 显式触发清除标记 / 失败回滚恢复标记
- [x] 外部建单超时降级：`grape_t_issue_external_sync.trigger_pipeline` 列 + 迁移 202612130003，
      补挂行持久化建单意图
- [x] 补挂 finalize 读回意图：false 时建档写 `no_dispatch=1`、保持 `stage=created`、跳过 `run_pipeline`
- [x] 回归测试：false 建单不派发、回声被拦、显式触发入链、超时降级 false 不派发