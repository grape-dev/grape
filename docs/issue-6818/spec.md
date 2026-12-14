# Issue #6818 — /api/obs/events 读路径健康分读写分离

## 目标

`/api/obs/events`（及其任务来源复用的 `get_ops_overview`）在请求持有的全局
`db_lock` 临界区内不再触发健康分「现算 + 落表」，请求内持锁峰值回落到 1s 以内，
看门狗不再对该 owner 降级。健康分的计算与回写收敛到 runtime 域自己的后台周期
scorer / 任务终态触发（短锁落表）。

## 现状（dev-liufei 代码事实）

- `src/domains/insight/routes/dashboard.py:657` `get_ops_overview` 在
  `with db_lock:` 临界区内、`dashboard.py:1050-1051` 对每个引擎调用
  `runtime/public.get_health_score(rid)`——未传 `allow_compute=False`。
- `runtime/engine/health_scorer.py:1044` `get_health_score(rid, allow_compute=True)`
  缺省允许现算：读档无记录或读档抛错（#6808 缺列放大器 → 1054）时直接
  `_compute_and_persist`（health_scorer.py:1098）——全量任务快照 + 聚合 + 落表，
  全部发生在请求已持有的全局锁之内，叠加成 5.8–7.6s 单次持锁。
- 写路径本身已短锁：`_persist_score`（health_scorer.py:1001-1008）只在
  `lock_owner("health:persist") + _lock()` 内一次 upsert；`_snapshot_task_rows`
  已是 #3927 的「短锁快照读 + `_aggregate_task_rows` 锁外聚合」。
- 后台周期 scorer 已存在：`_refresh_all_loop`（health_scorer.py:1329，默认 60s
  一轮，逐引擎 `_compute_and_persist`）；任务终态触发为
  `record_task_completion`。

## 方案

- insight 读路径只读 `runtime_health_scores` 现值：
  `dashboard.py` 改传 `get_health_score(rid, allow_compute=False)`
  （与 mgmt/scenes.py:746、dispatch_decision.py:121 既有只读口径一致）；
  无档返回 None 时 `health_score` 置 None（前端占位回退展示）。
- 计算与回写不引入新入口：后台 scorer / 终态触发现有链路即落表owner，
  落表已是 runtime 域短锁；insight 不直连写 runtime 表（跨域只经
  `runtime/public` 只读入口传参）。
- `_fetch_task_stats` 维持 #3927 的「短锁快照读（索引
  `idx_agent_tasks_runtime_status`）+ 锁外聚合」结构：本 Issue 的根因是
  「请求路径在持有全局锁时调用了它」，摘出调用点后该函数只在 runtime 域
  后台/终态路径执行，其锁足迹已是短锁快照（test_3927_lock_scope.py 编码了
  这一架构契约，重写为 SQL 聚合会破坏既有 seam 与口径等价性，且属无必要的
  风险引入——健康分口径不得回退）。

## 不在范围

- owner 维度 db_lock 持锁面板（二期）。
- `runtime_health_scores` 建表/补列 DDL（#6808）。
- runtime 域自有路由的 admin 详情（`force_refresh=True` 是显式管理动作）。

## 验收

- `/api/obs/events` 请求路径（obs_events → unified_events → _task_events →
  get_ops_overview）不再出现 `_compute_and_persist` / `_persist_score` 调用，
  GET 不写表。
- 无档引擎 `health_score` 为 None（回退展示），不抛错。
- 健康分口径不变：`is_healthy` / `claim_by_tag` 语义不变（未改动其调用）。
- 后台 scorer（`_refresh_all_loop`）测试覆盖：逐引擎 `_compute_and_persist`。
- 既有测试全过；SQLite（测试环境）与 MySQL（无方言新语法）双后端兼容。
