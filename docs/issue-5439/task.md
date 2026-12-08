# Task: Issue #5439 任务拆解

- [x] T1 收口路径持锁窗口审计（锁内无网络 I/O，短事务；证据见 plan.md §T1）
- [x] T2 锁等待超时有界退避重试（1s→2s→4s→8s→16s，默认等锁预算 30s；sleep 不计入预算，五档全部可达）
- [x] T3 503 语义：Retry-After 默认 30s（30–60s）+ retryable（全局 LockAcquireTimeout 统一默认）
- [x] T4 收口写入合并/单写者排队（T1 审计确认锁内无慢操作，本轮不启用）
- [x] T5 新增并发收口回归 `tests/runtime/test_5439_concurrent_complete.py`（含持锁超单次预算、落在总预算内的 4 并压测）
- [x] T6 补齐 complete 锁重试指标与耗尽日志重试次数
- [x] T7 自审查 + 敏感增量扫描 + 提交 + PR（base=weekly-mys）