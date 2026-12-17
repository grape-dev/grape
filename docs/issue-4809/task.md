# Task 拆解: Issue #4809

- [x] T1 纯判据 `kernel/sandbox_orphan.py`：回执核验、孤儿双条件判据（任务态由 `kernel/task_states.py` 派生）
- [x] T2 指标 `kernel/sandbox_orphan_metrics.py` + observability 安装
- [x] T3 `client.complete/fail` 回执核验（ack 才出队）
- [x] T4 `cleanup.sweep_stuck_agent_tasks_once` started_at 为空回退 created_at 计龄
- [x] T5 `engine/sandbox_orphan_sweep.py` 双向对账（desync 收敛 + 孤儿杀箱 + 槽位归还 + 指标）
- [x] T6 `cleanup.sweep_tasks_loop` 挂接对账；mgmt public 提供 kill 配置
- [x] T7 回归：现有 runtime 测试 + make lint + check-arch
- [x] T8 `kernel/sandbox_states.py`：沙箱台账状态单一词表，`ledger.py` / sweeper / runtime public 共同引用
- [x] T9 sweeper 执行分段：读+决策 → 锁外杀箱 → 写入（持锁时长不含远程调用）
- [x] T10 sweeper 扫描分窗：live 态升序全量 + 终态按 `last_refresh_at` 下界降序
- [x] T11 desync 写入状态集合与决策层同源（dispatched/running，排队回队不误杀）