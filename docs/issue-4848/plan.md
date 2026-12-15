# Plan — Issue #4848 沙箱引擎健康分自愈复位与双维度透出

## 实现路径

### 1. 健康统计口径透出（`src/domains/runtime/engine/health_scorer.py`）
- `_aggregate_task_rows`：
  - 命中 `failure_category='sandbox_resource'` 的行累计 `failed_platform`
    （7 天窗）与 `failed_platform_effective`（衰减窗内），仍不参与
    `total/failed/failed_effective/连败`；
  - 非平台失败行记录 `last_self_failure_at`（最近一次自因失败时间）。
  - 返回值新增上述三键；旧 3 列行（无 category）行为不变。
- `_compute_and_persist`：把 `failed_platform` 透出为 `failed_platform_tasks` /
  `failed_platform_tasks_effective`，并带 `last_self_failure_at` /
  `health_auto_reset_at`；平台计数变化时 `log.info` 一条（值未变不刷屏）。
- 说明：`runtime_health_scores` 表无平台计数列，故存储读路径（`allow_compute=False`）
  不含该字段；平台拒绝的可观测主出口仍是 #4888 的 `SANDBOX_RESOURCE_STATS` 与
  `/observability/sandbox-resource`。本单不加列/不加迁移。

### 2. 沙箱自动复位（同文件）
- `_sandbox_auto_reset_quiet_seconds()`：每次读 env
  `HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES`（默认 30），坏值回退默认。
- `_is_sandbox_runtime(runtime_id)`：`runtime_type ∈ {sandbox, cloud}` 或
  `runtime_info` 含 `provider_id/platform/template_id`；读失败按非沙箱（fail-closed，
  不自动复位）。
- `_maybe_auto_reset_sandbox(runtime_id, stats, heartbeat_alive, score, blocked, probe_streak, reason)`：
  1. 心跳离线 → 返回空；
  2. 非沙箱 → 返回空；
  3. 计算当前分：分数 ≥ 阈值且连败未达上限（小样本豁免同 `is_healthy`）→ 返回空；
  4. `last_self_failure_at` 在静默窗口内 → 返回空；
  5. 既有 `health_reset_at` 在静默窗口内 → 返回空（防刷写）；
  6. `UPDATE agent_runtimes SET health_reset_at=now`，写 `[SANDBOX_AUTO_RESET]`
     info 日志，返回复位时间戳。
- `_compute_and_persist` 顺序：`_fetch_task_stats` → `_fetch_heartbeat` → 自动复位
  （命中则重读统计）→ probe 连败豁免 → 计分 → 派生异常标记 → 缓存/落表。
  复位点前移后 `_effective_window_start` 交集语义自动生效（当轮回升）。

### 3. engine-status 双维度（`src/domains/mgmt/routes/scenes.py`）
- `_engine_health_entry` 末尾补：
  - `dispatch_blocked`：`dispatch_eligible is None` 时回退 `health_abnormal`，
    否则取反 `dispatch_eligible`；
  - `dispatch_block_reason`：被拒派时取 `reason_code`，回退 `health_reason`。

### 4. 前端徽章（`src/api/frontend/app/src/views/DashboardView.vue` + locales）
- `engineHealthChipHtml` / `engineModalHealthChip`：被拒派时在健康分后追加
  `t('engine_dispatch_blocked')`。
- `shell/locales/{zh,en}/dashboard.json` 新增 `engine_dispatch_blocked`；
  同步四页 cacheVer 与 `tests/api/test_i18n_locale_cache_ratchet.py` 指纹、
  `dashboard-view.js` 页面版本与源指纹 ratchet。

### 5. 测试（`tests/runtime/test_issue_4848_sandbox_health_selfheal.py`）
- 聚合：平台行不计失败、单列计数、`last_self_failure_at` 只看自因、旧 3 列行不变。
- 自动复位矩阵：触发 / 非沙箱 / 离线 / 近期自因失败 / 近期平台拒绝不阻断 /
  健康不触发 / 刚复位不重复 / env 静默窗口可调 / `runtime_info` 判据。
- 卡片：`dispatch_blocked` 与原因码（拒派/可派发两向）。
- 回归：`tests/runtime/test_health_scorer.py`、`test_issue_4888_sandbox_resource.py`。

## 影响面
| 文件 | 变更 |
|------|------|
| `src/domains/runtime/engine/health_scorer.py` | 统计计数、自动复位、数据透出 |
| `src/domains/mgmt/routes/scenes.py` | engine-status 双维度字段 |
| `src/api/frontend/app/src/views/DashboardView.vue` | 徽章拒派标记 |
| `src/api/frontend/shell/locales/{zh,en}/dashboard.json` | 新增词条 |
| 前端 ratchet/cacheVer 守卫（index/admin/register/forgot、locales 指纹） | 同步 |
| `tests/runtime/test_issue_4848_sandbox_health_selfheal.py` | 新增 |

## 风险与缓解
| 风险 | 影响 | 缓解 |
|------|------|------|
| 自动复位掩盖真实故障 | 中 | 五条件缺一不可；复位只移统计窗口，不改 status/errors；日志可检索 |
| 每轮刷新重复写赦免点 | 低 | 距上次复位 < 静默窗口直接跳过 |
| 平台拒绝计数与 #4888 分类漂移 | 低 | 复用同一 `failure_category` 常量与聚合入口，不另设判定 |
| 前端 ratchet 漏同步 | 低 | 运行 `test_frontend_cache_version_ratchet.py` / `test_frontend_bundle_source_ratchet.py` / `test_i18n_locale_cache_ratchet.py` 验证 |
| 存储读路径缺平台计数 | 低 | 明确写入文档：可观测主出口为 #4888 obs stats；本单不加列 |