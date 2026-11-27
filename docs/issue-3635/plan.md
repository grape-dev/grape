# Plan: Issue #3635

## 关键设计
| 项 | 选择 | 理由 |
|---|---|---|
| 同会话查询 | 抽公共 helper `_session_serial_conds` / `_session_serial_guard_sql` / `_session_serial_holder` | 防 claim 与判死双库语义漂移 |
| 900s 定位 | 保留为最后安全网 | 无任何可认领证据时兜底，避免队列永久滞留 |
| 900s 文案 | `_fail_task_pool_unclaimed` 原因分类 | 区分满载/能力不匹配/物理不可达/净未认领 |
| 600s 无会话 | 自动重派 1 次（`NO_SESSION_REDISPATCH` 审计条目） | 控制会话建立压力，保留可追溯 |
| 重派范围 | 仅带 `issue_session_id` 的流水线任务 | 无会话标识的历史/直连任务无法按会话语义重建 |

## 兼容性
- schema：新增两列（同一注册式迁移 `202611260017`，owner=runtime）：
  - `serial_wait_since`：同会话串行占槽的 900s 计时基线，**不改写** `created_at`
    （后者同时驱动 FIFO `ORDER BY created_at` 与任务年龄/审计）；
  - `no_session_redispatch_count`：无会话自动重派专用计数，**不复用** 通用 `attempts`
    （dispatched/running 回收与 `_do_requeue` 都会自增 attempts，复用会误抑制重派）。
- 重派同时清空 `pool_engine_ids` / `pool_engine_uids` 并置 `pool_engine_source='degraded'`，
  降级为广播，保证池绑定任务可被另一健康引擎认领。
- 审计仍写 `agent_tasks.errors` 结构化条目（`redispatch_attempt=1`，同 #2793/#3339 惯例）。
- 认领侧不再凭单次可达性快照判死，统一交由 `_check_stale_queued_tasks` 限时窗口裁决
  （恢复 #1487 C 语义，`tests/runtime/test_issue_1487_local_engine_reachability.py` 转绿）。

## 风险与缓解
- `service.py` 为双主共跑模块 → 合入后按既有流程 scp 同步双主并验证一致性。
- 判死放宽会拉长 queued 停留 → 监控队列深度与引擎 max_concurrent，异常回调阈值。
- 自动重派放大会话建立压力 → 严格限 1 次并保留审计字段。