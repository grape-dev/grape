# Issue #3759 — 任务拆解与落地清单（task）

| # | 任务 | 状态 | 证据 |
|---|------|------|------|
| T1 | 窗口日志去重原语（kernel） | done | `src/kernel/log_dedupe.py`；`tests/kernel/test_issue_3759_log_dedupe.py`（8 例） |
| T2 | 永久失败判定 + 退避档位 | done | `is_permanent_status` / `backoff_seconds`；`TestClassification`（14 参数化例） |
| T3 | 仓库级存在性探测 + 台账列 + 幂等迁移 | done | `probe_repo`；`migrations/repo_vcs_health_columns.py`（`202611250005`，基线 #4262 renumber 后分配，`db_setup.py` 字面量登记） |
| T4 | 熔断判定与短路（`_vcs_get_issue` / `issues get` 路由） | done | `TestProbeAndFuse` / `TestReadPathShortCircuit` |
| T5 | 自动恢复 + 运维 reset 入口 + 列表字段 | done | `note_recovery` / `POST vcs-health/reset` / `/managed` 的 `vcs_*` |
| T6 | `_vcs_req` 与 `api_client` 日志降噪 | done | `TestUpstreamReqDedupe`（含 429 不标 permanent 与状态码透传回归） |
| T7 | 文档（spec/plan/task） | done | `docs/issue-3759/*` |
| T8 | 复审 Required 1：仓库级事实与调用方凭据解耦（`note_caller_error` 零写库 / `credential` / `is_repo_absence_status`） | done | `TestCredentialDecoupling`（7 例） |
| T9 | 复审 Required 1 影响链：熔断期合成 missing 不软删 issue 卡 | done | `TestConfirmMissingFailsOpen`（2 例） |
| T10 | 复审 Required 2：`allow_read` 原子占位 + 60s 租约 + unknown 保留熔断 | done | `TestProbeRelease`（4 例） |
| T11 | 复审 Optional：`note_recovery` 缓存优先、记账节流单锁、api_client 折叠用例、契约 `change_reason` 列明吸收的漂移 | done | `TestRecoveryCache` / `TestApiClientLogDedupe`；两份 baseline `change_reason` |
| T12 | 复审 Nit：`_VCS_HEALTH_COLUMNS` 私有化；reset 写语义下沉 mgmt | done | `test_ops_reset_clears_ledger_through_mgmt`；`tests/kernel/test_gsb_route.py` |
| T13 | 二轮复审 Required 1：rebase 基线尖端 + 迁移 renumber 到未占用的 `202611250003` + `db_setup.py` 字面量登记（守卫可见） | done | `test_migration_registered_literally_and_uniquely`；`MIGRATION["version"]` 断言 |
| T14 | 二轮复审 Required 2：`_vcs_get_issue` 凭据解析/客户端构建放回 try，异常降级 `unknown`（不抛异常契约） | done | `test_s28_credential_resolution_error_degrades_to_unknown` |
| T15 | 二轮复审 Optional：熔断口径写入端点文档/plan；`note_caller_error` 日志窗口聚合 | done | `docs/openapi/02-repos.md`、`help/api/02-repos.md`；`TestCallerErrorLogDedupe`（2 例） |

## 回归命令

```bash
python3 -m pytest tests/kernel/test_issue_3759_log_dedupe.py \
                  tests/runtime/test_issue_3759_vcs_breaker.py \
                  tests/mgmt/test_issue_3759_repo_vcs_health_columns.py -q
python3 -m pytest tests/runtime/test_repogit.py \
                  tests/runtime/test_issue_3482_workspace_order.py \
                  tests/runtime/test_issue_2245_git_writable.py -q
make lint && python3 scripts/check-arch.py
```

## 基线已知红（与本改动无关，已在 PR 说明中列明）

- `tests/kernel/test_gsb_route.py::test_public_primitives_registry_sync`：`PUBLIC_PRIMITIVES`
  与 public 实际面存在 40 项历史漂移（本 Issue 只新增 2 项且已登记）。
- `tests/runtime/test_issue_1819_account_env_injection.py`（2 例）、
  `tests/runtime/test_issue_1005_milestone_resolution.py::test_milestones_list_adds_id_from_url`：
  `open_with_policy` / milestone 归一的历史失败，改动前后一致。
- `tests/api/test_api_routes.py`（13 例）、`tests/mgmt/test_2121_repo_cache_invalidation.py`（4 例）：
  `src.kernel.token_resolver` 缺 `create_provider` 的历史漂移，改动前后同为 19 failed / 124 passed。