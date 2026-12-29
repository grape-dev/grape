# Task: Issue #7231

1. [x] 读 Issue / Spec（评论 211067448）与源码落点。
2. [x] R1：新增 `serial_holders` 批量取数；`queue_triage` 拆取数/判定/聚合三层并批量取首条消息；告警聚合同步批量化。
3. [x] R2：三处列探测收敛到 `_table_has_column`；`_converge_waiting_task` 读失败 fail-closed。
4. [x] 维护性：`sweep_waiting_claim_once` 抽 `_process_one_waiting_task`。
5. [x] R3：SQLite 单库实测 db_lock 持锁分布（200/500/1000）与 queue-triage p95，定值并回填 `docs/issue-4471/spec.md`、解除四处 `<undecided>`。
6. [x] 行为回归：批量/逐行对照、读失败不产终态写、探测失败不阻断同轮写。
7. [ ] 自审查（5 轴 + 开源前置增量检查）→ 建 PR → 通知 QA。