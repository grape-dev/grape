# Tasks: Issue #7465

- [x] `confirm_issue_done` 的 `skip_stage_if_no_change` 默认改为 True
- [x] 指令通道调用点（issue 评论 / chat）显式传 True
- [x] `set_issue_stage(done)` 前校验 status ∈ (completed, cancelled)，不满足 WARN 拒绝
- [x] 新增巡检自愈 `reconcile_done_stage_inconsistency` 回落在途 + done 错位单
- [x] 巡检 leader 轮挂载自愈并留痕
- [x] 新增回归测试覆盖 affected=0 / 非终态拒绝 / 合法确认 / 自愈
- [x] 关联回归测试通过
- [x] 与 #7466 成对合入说明写入 PR