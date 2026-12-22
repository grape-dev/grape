# Issue #7677 需求文档

## 目标

收口 #7651/PR #4369 划为「后续」的两类锁内残留：

1. `claim()` 的 `db_lock` 临界区内，候选复核按候选数线性放大（每候选多条 SELECT/守卫查询）；
2. `_repo_lock` 内仍存在 rebase/reset 与锁内 fetch。

## 定界

repogit 侧以 #7653 / PR #4366 为唯一实现单。本单不重复实现锁外对齐/自愈/交付刷新迁移，
只做：消费其合入结果、校验 `_repo_lock` 块行数相对 867 下降、baseline 残留逐条 waive、
门禁扩展。本单唯一新增实现为 claim 侧候选批量化 + 门禁规则。

## 行为要求

- 锁外一条 `WHERE id IN (...)` 取候选全部判定字段；runtime 级守卫（engine_uid、
  agent_tags、磁盘判定）各取一次；一条 busy-session 集合快照；纯 Python 预筛有序队列。
- 取数异常 → 队列为空（fail-closed）。
- 锁内一条 `WHERE id IN (...)` 批量复核 + 一条 busy-session 复核 + 首个通过候选的
  原子 `UPDATE ... WHERE id=? AND status='queued'` + 停放期过滤；rowcount=0 内存顺延。
- 成功路径固定保留 `refresh_busy_snapshot` 与 `SELECT event_seq`。
- bound 路径保持 fail-closed，不尝试其它任务。
- 不改对外 API、状态字段、幂等与租约语义。

## 门禁

- `scripts/check_lock_heavy_ops.py` 新增锁内逐候选 SQL 放大规则；
- `reset/checkout/am/format-patch/cherry-pick/clean` 纳入 rebase 类重活动词；
- baseline 每条存量必须有 `configs/lock_heavy_ops_waivers.md` 登记。

## 验收

- claim 锁内 SQL 条数与候选数无关（1/5/20 候选计数一致）；
- 并发争抢、会话串行槽、停放期、bound fail-closed 行为不变；
- `check_lock_heavy_ops.py` 通过且新增规则带正/负样例；
- 不自行合入 dev。