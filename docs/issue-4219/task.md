# Task — Issue #4219（任务拆解与执行状态）

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 探活失败分级（`probe_fail_class` + `hard`） | `src/domains/runtime/engine/local_probe.py` | ✅ |
| 2 | 落库阈值口径 + `probe_last_ok_at` + 老库降级 | `src/domains/runtime/public/__init__.py` | ✅ |
| 3 | 认领闸门识别本机 `degraded`（闸门 + selector 可达性 + backend 状态映射） | `src/domains/runtime/engine/service.py`、`backend_capability.py` | ✅ |
| 4 | 拒绝日志按 `(runtime_id, reason)` 限流 + 恢复 INFO | `src/domains/runtime/engine/service.py` | ✅ |
| 5 | claim 指标（`grape_claim_rejected_total` / `grape_claim_degraded_total`） | `src/kernel/claim_metrics.py`、`insight/observability/__init__.py` | ✅ |
| 6 | 迁移补列（`probe_last_ok_at`） | `src/domains/runtime/migrations/agent_runtimes_probe_columns.py`、`src/api/db_setup.py` | ✅ |
| 7 | 观测页探活状态支持 `degraded` | `ObservabilityView.vue` + `shell/locales/{zh,en}/observability.json` + `shell/index.html` cacheVer 96 | ✅ |
| 8 | 单测（分级 / 阈值 / 闸门 / 限流 / 指标） | `tests/runtime/test_issue_4219_probe_trip.py`（30 条） | ✅ |
| 9 | i18n 棘轮同步（指纹 + cacheVer） | `tests/api/test_i18n_locale_cache_ratchet.py` | ✅ |

## 验证记录

| 命令 | 结果 |
|---|---|
| `python3 -m pytest tests/runtime/test_issue_4219_probe_trip.py -q` | 30 passed |
| `python3 -m pytest tests/insight/test_local_probe.py tests/test_local_probe_model_call_2545.py tests/runtime/test_claim_executor_guard.py tests/runtime/test_issue_3928_claim_backend_gate.py` | 29 passed |
| `python3 -m pytest tests/insight/test_local_probe.py ... tests/runtime/test_issue_2133_recovery.py` | 仅 1 条失败：`test_1982_reproduction_*`（基线同一失败：测试调用 async `runtime_heartbeat` 未 await，与本次改动无关） |
| `python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py tests/runtime/test_issue_2245_git_writable.py -q` | 61 passed（AGENTS.md §6 门禁） |
| `python3 -m pytest tests/api/test_i18n_locale_cache_ratchet.py tests/api/test_migration_track_guard.py tests/arch/test_migration_version_integrity.py -q` | 11 passed |
| `node tests/js/test_observability_i18n.js` | 审计通过（t() 326 键） |
| `python3 scripts/check-arch.py` | PASS |
| `make lint` | 通过（import OK / F811 未新增 / async-blocking 未新增） |
| 基线对照（`git worktree add --detach HEAD` 独立树） | `test_local_direct_fallback`(9)/`test_issue_520_bound_claim`(5)/`busy_slots_real_count`(2)/`test_issue_1011_claim_v2`(3)/`test_issue_1208_review_fixes`(1) 共 20 条**基线即失败**，与本次改动无关 |

## 残余风险

- 阈值窗口（默认 1 个探活周期 = 10 分钟）内真坏但硬失败判定不到的引擎仍可认领一次——由认领后执行失败回炉既有路径兜底。
- 页面侧 `grape-admin`（关联仓）的引擎详情展示未在本单改（数据已可读），另单跟进。