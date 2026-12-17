# Task: Issue #6696

- [x] 信号终止归因模块：信号映射、来源分类、worker 上下文采集。
- [x] executor done 上报归因；engine/direct 收口透传归因帧。
- [x] failure_info 落 `termination_signal` / `termination_source` / `worker_context` / `recoverable`。
- [x] 可恢复来源幂等重派一次：按任务状态（回队后 `queued`）与 `attempts` 上限去重，迟到重复上报不再回队。
- [x] 升级窗口抑制 + 记录跳过原因；不可恢复/耗尽记录判定。
- [x] `termination_redispatch` 条目按来源维度可统计。
- [x] 测试：归因分类、failure_info 透传、重派一次/耗尽/窗口抑制/不可恢复。
- [x] 回归：`#4448` / `#5432` / `#4888` / failure_info 相关用例通过。