# Plan — Issue #4219

## 改动清单

| 文件 | 类型 | 改动 |
|---|---|---|
| `src/domains/runtime/engine/local_probe.py` | 改 | `_probe_one` / `probe_local_engines` 失败分级（`probe_fail_class` + `hard`） |
| `src/domains/runtime/public/__init__.py` | 改 | `upsert_local_runtimes` UPDATE 分支：阈值口径 + `probe_last_ok_at`，老库缺列降级 |
| `src/domains/runtime/engine/service.py` | 改 | `_has_verified_executor` 本机 degraded 放行、`_check_pool_selector_reachable` 同尺、拒绝日志限流 + 恢复 INFO、指标埋点 |
| `src/kernel/claim_metrics.py` | 新增 | claim 闸门计数器（kernel 层，install 前 no-op） |
| `src/domains/insight/observability/__init__.py` | 改 | 注册 claim 指标 |
| `src/api/db_setup.py` | 改 | `register_migration("202611260006")` 幂等补 `probe_last_ok_at` 列 |
| `src/api/frontend/app/src/views/ObservabilityView.vue` | 改 | 探活状态支持 `degraded`（图标/配色/文案） |
| `tests/runtime/test_issue_4219_probe_trip.py` | 新增 | 分级 / 阈值 / 闸门 / 限流 / 指标用例 |

## 关键实现决策

1. **阈值在 Python 侧算，不用 CASE 拼 SQL**：UPDATE 前先 `SELECT COALESCE(probe_fail_count,0), healthy, COALESCE(probe_last_ok_at,'')`，算出最终值再写。原因：CASE + 十多个占位符极易参数错位（本单开发过程中即出现两处），Python 侧可单测、可读。
2. **老库降级而非报错**：新列/新语义用一次 try/except 包裹，异常回落到改动前 SQL 形状；`upsert_local_runtimes` 是唯一写入口，不能因缺列让本机引擎整批不落库。
3. **`probe_status` 三态**：`ok` / `degraded`（软失败未达阈值）/ `failed`（达阈值或硬失败）。`degraded` 只对本机行放行，远端 `degraded` 语义（backend_status）不受影响。
4. **限流键 `(runtime_id, reason)`，窗口 env 可调**：与既有 `_log_pool_skip_once`（60s）同范式，但窗口放宽到 600s（= 一个探活周期），避免 10 分钟周期内跨周期重复。
5. **指标基数有界**：`runtime_id` 整数 + `reason` 枚举（`not_installed`/`probe_pending`/`probe_failed`/`spawn_failed`/`degraded_denied`/`model_unreachable`/`backend_unavailable`）。

## 风险与缓解

| 风险 | 缓解 |
|---|---|
| 阈值窗口内真坏引擎仍可认领（#9491 保护被削弱） | 硬/软分级：结构性失败（未安装/版本失败/spawn/model_not_found）零窗口；软失败窗口 1 个周期 |
| 新枚举 `degraded` 被其它读取点误判 | 逐点核对 `probe_status` 读取点（`_has_verified_executor`、`_check_pool_selector_reachable`、`engine_health_ok`、`health_scorer`、`local_claimer`）；非闸门/评分点不识别 `degraded` 即为"非 ok"，与改动前 `failed` 行为等价（更保守） |
| 老库缺 `probe_last_ok_at` | 迁移幂等补列 + 写入侧 try/except 回落 |
| 日志限流掩盖问题 | 窗口到期强制 1 条摘要（含 suppressed 计数）+ 恢复 INFO + 计数器指标 |

## 不做

- 不做跨引擎降权调度（degraded 只表达「可认领」，不参与优先级重排）。
- 不改 `grape-admin` 页面（关联仓另单）。