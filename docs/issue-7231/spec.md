# Spec: Issue #7231 — #4471 合入后维护单（R1/R2/R3 + 两项拆层）

> 承接 Issue #4471 / PR #4019。评级 ready，Spec 正文见 Issue 评论 211067448。
> 开发基线：`weekly-mys`；分支：`feat/issue-7231`。

## 目标

清零 #4471 合入后遗留的五项维护性 Required，重点闭合 queue-triage N+1 与
sweeper 相关锁/卡顿风险，并补齐实测定值。

## 范围

- **R1 批量化**：`queue_triage` 与 `alerts_task_waiting_claim` 按 task_id 集合用
  `IN + GROUP BY` 批量取占槽兄弟与首条消息，消除逐行跨主机往返；SQLite 单库形态
  实测 p95 回填 `docs/issue-4471/spec.md` 待决策清单。
- **R2 列探测收敛 + fail-closed**：三处同形列探测收敛到后端无关的
  `_table_has_column`；`_converge_waiting_task` 读失败放弃本轮、不写
  `event_seq=0` 的终态；两条行为回归覆盖。
- **R3 实测定值**：SQLite 单库形态 db_lock 持锁分布实测（候选 200/500/1000）并定值，
  解除 `DEFAULT_SWEEP_LIMIT` 等四处 `<undecided>` 标注。
- **纯维护性拆层**：`queue_triage` 拆为取数/判定/聚合三层；
  `sweep_waiting_claim_once` 抽出单任务处理函数、循环体单层卫语句。

## 非目标

- 不改 sweeper 候选集既有收敛逻辑（#4019 已修）。
- 不做 PostgreSQL 后端迁移本身；不改 `/api/obs/queue-triage` 对外响应结构。

## 验收标准

- [x] R1：批量取数后 queue-triage 请求往返次数与行数无关；SQLite p95 已实测回填。
- [x] R2：三处列探测统一走 `_table_has_column`；回归①探测失败不阻断同轮写、
  回归②`_converge` 读失败不产终态写。
- [x] R3：db_lock 持锁分布实测并定值，四处 `<undecided>` 解除。
- [x] 两项拆层完成、职责单一；现有测试通过并补充行为回归。