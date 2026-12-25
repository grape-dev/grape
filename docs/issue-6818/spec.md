# Spec — Issue #6818（摘自 Issue 评论 210127885，落地口径）

## 目标
`/api/obs/events` 请求路径上的「健康分计算 + 回写」从全局 db_lock 临界区摘出：
请求内持锁峰值 < 1.0s，看门狗不再对该 owner degraded。

## 根因链（生产 holder_stack）
`insight/routes/observability.py obs_events` → `events_view.unified_events`
→ `_task_events` → `dashboard.get_ops_overview`（`with db_lock:` 全局锁内）
→ 逐引擎 `get_health_score(rid)`（默认 `allow_compute=True`）
→ 读档恒 1054（#6808 缺 zero_delivery_tasks 列）→ 100% 落 `_compute_and_persist`
→ `_fetch_task_stats`（全量快照）+ `_persist_score`，N 引擎叠加 5.8–7.6s 单次持锁。

## 行为契约
- GET 读路径（obs_events / unified_events / get_ops_overview）取健康分 = 只读
  `runtime_health_scores` 现值；无档/读档失败返回空值（health_score=None），
  不触发 `_compute_and_persist` / `_persist_score`，GET 不写表。
- 计算与落表只保留在 runtime 域后台周期 scorer / 任务终态触发，短锁落表。
- 跨域读只走 `src/domains/runtime/public/` 只读入口，insight 不直连写 runtime 表。
- `is_healthy` / `claim_by_tag` 拒派判据语义不变。
- 无新表 / 不改 table_ownership；仅登记式迁移新增 `idx_agent_tasks_runtime_completed_id`
  支持 (completed_at, id) 键集分页；#6808 关联验收但不夹带其 schema 变更。

## 验收
请求内持锁峰值 <1.0s；读路径无 compute/persist 调用栈且 GET 不写表；
健康分口径不回退、无档空值有回退展示；后台 scorer 测试覆盖；MySQL/SQLite
双后端兼容；现有测试全过。
