# Issue #7748 — 运行域模块归位与依赖收口迁移清单

> 基线快照：`ee2efbb9a93159d31b8cd1539d5624ef6d036eb6`（目标分支 `dev`）

## 1. `src/api` 的 14 个 `sys.modules` 别名文件逐项处置

处置结论：全部删除（真 canonical 模块已在 `src.kernel` / `src.domains` 存在；删前用 `sys.modules[__name__] = canonical` 保证同对象语义，迁移为直接 import canonical 后语义等价）。

| 别名文件 | canonical 模块 | 迁移前引用数 | 处置 | 剩余旧路径引用 |
|---|---|---:|---|---:|
| `src/api/a2a_context.py` | `src.kernel.a2a_context` | 5 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/event_payload_view.py` | `src.kernel.event_payload_view` | 2 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/time_utils.py` | `src.kernel.time_utils` | 67 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/auth_token.py` | `src.kernel.auth_sdk.auth_token` | 64 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/jwt_utils.py` | `src.kernel.auth_sdk.jwt_utils` | 53 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/event_pipeline.py` | `src.domains.runtime.pipeline.event_pipeline` | 170 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/event_store.py` | `src.domains.runtime.event_store` | 645 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/issues_center.py` | `src.domains.runtime.issues_center` | 563 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/knowledge.py` | `src.domains.mgmt.knowledge` | 63 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/onboarding.py` | `src.domains.runtime.onboarding` | 27 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/pipeline_config.py` | `src.domains.mgmt.pipeline_config` | 378 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/pipeline_failure_notify.py` | `src.domains.runtime.pipeline_failure_notify` | 4 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/pr_merged_sre_retry.py` | `src.domains.runtime.pr_merged_sre_retry` | 17 | 删除，全仓调用点改直连 canonical | 0 |
| `src/api/scene_precheck.py` | `src.domains.runtime.scene_precheck` | 11 | 删除，全仓调用点改直连 canonical | 0 |

剩余别名文件：**0**；无 waiver 项。

## 2. 热路径批次与 canonical 归位

| 模块 | 迁移前位置 | canonical 位置 | 处置 | 迁移后旧路径引用 |
|---|---|---|---|---:|
| `qa_gate` | `src/api/qa_gate.py`（3050 行） | `src/domains/runtime/qa_gate.py` | 实现迁入 runtime；全仓调用点改新路径 | 0 |
| `pipeline_status` | `src/api/pipeline_status.py`（1146 行） | `src/domains/runtime/pipeline_status.py` | 实现迁入 runtime；worker 打包清单与装配自检路径同步 | 0 |
| `a2a_dispatch` | `src/api/a2a_dispatch.py`（2745 行）+ `src/domains/runtime/a2a_dispatch.py`（3038 行） | `src/domains/runtime/a2a_dispatch.py` | 双模块合并，`A2ADispatchDeps` + 派发实现同模块；删除 api 副本 | 0 |
| `git_repo_api` runtime 传输部分 | `src/api/git_repo_api.py` | `src/domains/runtime/vcs/git_repo_support.py` | 抽出 runtime 侧 VCS 传输依赖闭包（`_vcs_req/_vcs_url/_provider_module/_pull_files_fetch_all/resolve_live_pr_head_tip` 等），API 路由层保留并 import canonical | 见第 3 节 |

### a2a_dispatch 双模块合并前后

| 指标 | 合并前 | 合并后 |
|---|---:|---:|
| `src/api/a2a_dispatch.py` | 2745 行 | 已删除 |
| `src/domains/runtime/a2a_dispatch.py` | 3038 行 | 5792 行（含 `A2ADispatchDeps` 与派发实现） |
| 全仓 `src.api.a2a_dispatch` 精确引用 | 见前序基线 | 0 |

## 3. runtime → `src.api` 反向导入逐文件计数（棘轮 baseline）

依据：`scripts/check_import_boundaries.py`，baseline 文件 `configs/import_boundaries_baseline.json`。
汇总：迁移前 132 个文件 / 800 处；迁移后 117 个文件 / 461 处。

| runtime 文件 | 迁移前 | 迁移后 | 变化 |
|---|---:|---:|---:|
| `src/domains/runtime/a2a_aggregate.py` | 1 | 1 | +0 |
| `src/domains/runtime/a2a_dispatch.py` | 34 | 48 | +14 |
| `src/domains/runtime/a2a_event_identity.py` | 1 | 0 | -1 |
| `src/domains/runtime/agents/command_audit.py` | 1 | 0 | -1 |
| `src/domains/runtime/agents/executor.py` | 2 | 1 | -1 |
| `src/domains/runtime/engine/a2a_dispatch_compensate.py` | 2 | 0 | -2 |
| `src/domains/runtime/engine/a2a_skill_selection.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/agent.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/binding_health.py` | 1 | 0 | -1 |
| `src/domains/runtime/engine/branch_guard.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/cleanup.py` | 2 | 2 | +0 |
| `src/domains/runtime/engine/direct_executor.py` | 16 | 7 | -9 |
| `src/domains/runtime/engine/engine_select.py` | 12 | 1 | -11 |
| `src/domains/runtime/engine/health.py` | 1 | 0 | -1 |
| `src/domains/runtime/engine/plugin_negotiation.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/plugin_state.py` | 1 | 0 | -1 |
| `src/domains/runtime/engine/qa_review_dispatch_guard.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/qa_verdict_dispatch_guard.py` | 3 | 1 | -2 |
| `src/domains/runtime/engine/repogit.py` | 3 | 2 | -1 |
| `src/domains/runtime/engine/review_anchor.py` | 1 | 0 | -1 |
| `src/domains/runtime/engine/sandbox_resource.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/scheduler.py` | 3 | 1 | -2 |
| `src/domains/runtime/engine/service.py` | 49 | 18 | -31 |
| `src/domains/runtime/engine/skill_mismatch_converge.py` | 1 | 1 | +0 |
| `src/domains/runtime/engine/takeover.py` | 14 | 5 | -9 |
| `src/domains/runtime/engine/target_repo_dispatch.py` | 2 | 2 | +0 |
| `src/domains/runtime/engine/terminal_replay.py` | 5 | 0 | -5 |
| `src/domains/runtime/engine/transient_retry.py` | 2 | 0 | -2 |
| `src/domains/runtime/engine/worktree_guard.py` | 3 | 2 | -1 |
| `src/domains/runtime/event_store.py` | 6 | 3 | -3 |
| `src/domains/runtime/handoff_guard.py` | 1 | 1 | +0 |
| `src/domains/runtime/im/handler_async.py` | 5 | 3 | -2 |
| `src/domains/runtime/im/notify.py` | 1 | 1 | +0 |
| `src/domains/runtime/im/vod_handler_async.py` | 5 | 3 | -2 |
| `src/domains/runtime/issue_cancel.py` | 1 | 0 | -1 |
| `src/domains/runtime/issue_closed_autoclose.py` | 3 | 3 | +0 |
| `src/domains/runtime/issue_resume.py` | 3 | 1 | -2 |
| `src/domains/runtime/issues_center.py` | 58 | 47 | -11 |
| `src/domains/runtime/llm_broker_revocations.py` | 2 | 2 | +0 |
| `src/domains/runtime/llm_broker_settings.py` | 4 | 4 | +0 |
| `src/domains/runtime/migrations/acp_state_db_metrics_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/agent_run_columns.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/agent_runtimes_probe_columns.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/agent_tasks_event_seq_domain.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/agent_tasks_event_seq_unmapped.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/agent_tasks_failure_category.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/agent_tasks_recovery_attempts.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/agent_tasks_repo_issue_index.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/agent_tasks_repo_lower_index.py` | 3 | 3 | +0 |
| `src/domains/runtime/migrations/agent_tasks_sandbox_server_url.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/attachments_json_column.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/autopilot_execution_error_code.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/backend_health_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/broadcast_enabled_column.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/channel_health_owner_last_ok.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/chat_plugins_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/codearts_tasks_metrics_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/env_visibility_columns.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/event_agent_logs.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/events_cascade_columns.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/events_payload_mediumtext.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/events_pr_number_column.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/issue_external_sync_no_dispatch.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/issue_ident_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/issue_no_dispatch.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/issue_review_pass_record.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/issue_skip_terminal_sre.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/issue_stage_backfill.py` | 3 | 3 | +0 |
| `src/domains/runtime/migrations/max_concurrent_source_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/model_alignment_columns.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/node_disk_capacity_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/node_metrics_table.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/org_id_backfill.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/payload_guard_uuid_pk.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/plugin_desired_plugins_and_install_queue.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/pool_explicit_column.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/pr_failure_disposition.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/pr_intervention_ticket.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/pr_review_anchor_table.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/probe_reason_column.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/proc_orphan_metrics_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/release_guard_cross_repo_columns.py` | 3 | 3 | +0 |
| `src/domains/runtime/migrations/run_id_registry_table.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/runtime_credential_max_concurrent.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/runtime_health_scores_zero_delivery_column.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/sandbox_queue_state_columns.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/session_circuit_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/session_tmpdir_metrics_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/skill_allow_user_column.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/takeover_lease_columns.py` | 3 | 3 | +0 |
| `src/domains/runtime/migrations/task_commit_bindings_table.py` | 2 | 2 | +0 |
| `src/domains/runtime/migrations/task_messages_tool_call_id.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/tmp_janitor_metrics_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/vcs_legacy_auth_metrics_columns.py` | 1 | 1 | +0 |
| `src/domains/runtime/migrations/worker_instances_table.py` | 1 | 1 | +0 |
| `src/domains/runtime/onboarding.py` | 1 | 1 | +0 |
| `src/domains/runtime/pipeline/comment_increment.py` | 1 | 1 | +0 |
| `src/domains/runtime/pipeline/event_pipeline.py` | 145 | 45 | -100 |
| `src/domains/runtime/pipeline/verdict_comment.py` | 1 | 0 | -1 |
| `src/domains/runtime/pipeline_failure_notify.py` | 1 | 1 | +0 |
| `src/domains/runtime/pipeline_status.py` | 0 | 4 | +4 |
| `src/domains/runtime/pr_issue_auto_close.py` | 4 | 4 | +0 |
| `src/domains/runtime/pr_merged_sre_retry.py` | 1 | 0 | -1 |
| `src/domains/runtime/public/__init__.py` | 1 | 0 | -1 |
| `src/domains/runtime/qa_gate.py` | 0 | 4 | +4 |
| `src/domains/runtime/routes/chat.py` | 24 | 19 | -5 |
| `src/domains/runtime/routes/chat_files.py` | 1 | 1 | +0 |
| `src/domains/runtime/routes/commit_binding.py` | 2 | 2 | +0 |
| `src/domains/runtime/routes/events.py` | 48 | 22 | -26 |
| `src/domains/runtime/routes/im.py` | 2 | 2 | +0 |
| `src/domains/runtime/routes/issues.py` | 90 | 27 | -63 |
| `src/domains/runtime/routes/pipeline.py` | 18 | 5 | -13 |
| `src/domains/runtime/routes/pr_review_anchor.py` | 2 | 2 | +0 |
| `src/domains/runtime/routes/repo_access.py` | 1 | 1 | +0 |
| `src/domains/runtime/routes/runs.py` | 2 | 2 | +0 |
| `src/domains/runtime/routes/runtime.py` | 11 | 9 | -2 |
| `src/domains/runtime/routes/task_logs.py` | 3 | 2 | -1 |
| `src/domains/runtime/routes/tasks.py` | 16 | 10 | -6 |
| `src/domains/runtime/routes/webhook.py` | 58 | 29 | -29 |
| `src/domains/runtime/scene_name_resolve.py` | 1 | 0 | -1 |
| `src/domains/runtime/scene_precheck.py` | 6 | 3 | -3 |
| `src/domains/runtime/sre_merge_exempt.py` | 3 | 3 | +0 |
| `src/domains/runtime/task_access.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/files_enrich.py` | 2 | 0 | -2 |
| `src/domains/runtime/vcs/guard_impact.py` | 3 | 0 | -3 |
| `src/domains/runtime/vcs/human_token.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/oauth_401_retry.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/providers/card_module.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/providers/gitcode.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/providers/gitee.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/providers/github.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/providers/gitlab.py` | 1 | 1 | +0 |
| `src/domains/runtime/vcs/release_guard.py` | 1 | 1 | +0 |
| `src/domains/runtime/webhook_inbox.py` | 1 | 0 | -1 |

baseline 登记迁移后存量逐文件计数（只拦新增/增长，不误伤存量）。`qa_gate.py` 与 `pipeline_status.py` 迁入 canonical 后仍保留的 `pipeline_constants` / `a2a_dispatch_idempotency` 引用已登记在该 baseline。

`a2a_dispatch.py` 的 +14 来自双模块合并：`src/api/a2a_dispatch.py` 副本原持有的 `session_store` / `a2a_*_guard` 等调用随实现迁入 canonical 模块，全仓 runtime→api 总数仍由 800 降至 461；这些 `api-mgmt-helper/runtime-pending` 模块列入第 6 节后续批次迁出，本单不再新增反向依赖。

`src/api/git_repo_api.py` 从 `git_repo_support` 再导出的私有符号用于测试 `patch.object` 与路由壳内部调用点兼容，迁移后保持该补丁面；运行时实现单一来源已收口至 canonical `src/domains/runtime/vcs/git_repo_support.py`。

## 4. `src/api` 剩余文件归属判定

分类口径：`api-route`（对外路由/OpenAPI/服务器装配，保留在 API 层）；`api-runtime-support`（已迁 canonical 的 runtime 实现/路由壳）；`api-mgmt-helper`（管理域/平台辅助，后续批次）；`api-helper`（通用契约/错误/协议辅助，后续批次）。

| 文件 | 行数 | 归属判定 | 后续行动 |
|---|---:|---|---|
| `src/api/__init__.py` | 1 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/a2a_dispatch_guard.py` | 861 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/a2a_dispatch_idempotency.py` | 1669 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/a2a_dispatch_rate_limit.py` | 223 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/a2a_handoff_anchor.py` | 184 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/a2a_skip_nodes.py` | 310 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/a2a_terminal_guard.py` | 544 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/auth_caps.py` | 315 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/chat_session_env.py` | 101 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/chat_task_manager.py` | 392 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/code_version.py` | 98 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/contract_versioning.py` | 275 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/contracts_wiring.py` | 223 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/d109_startup.py` | 149 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/db_setup.py` | 15888 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/deps.py` | 1194 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/diagnostics.py` | 82 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/drain_state.py` | 113 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/errors.py` | 108 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/event_archive.py` | 255 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/event_bus.py` | 187 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/event_rule.py` | 340 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/exception_handlers.py` | 261 | api-route | 真 API 路由/装配层，保留 |
| `src/api/external_node_report.py` | 104 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/feedback_defect_fp.py` | 120 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/feedback_issue_converter.py` | 744 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/feedback_status.py` | 354 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/frontend_assets.py` | 71 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/frontend_flags.py` | 121 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/git_proxy.py` | 394 | api-route | 真 API 路由/装配层，保留 |
| `src/api/git_repo_api.py` | 7968 | api-route+runtime-shell | 路由层保留；runtime 传输实现已迁 `src/domains/runtime/vcs/git_repo_support.py` |
| `src/api/grape_context_wiring.py` | 55 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/grape_event_server.py` | 96 | api-route | 真 API 路由/装配层，保留 |
| `src/api/grape_insight_server.py` | 100 | api-route | 真 API 路由/装配层，保留 |
| `src/api/grape_server.py` | 896 | api-route | 真 API 路由/装配层，保留 |
| `src/api/grape_worker_server.py` | 173 | api-route | 真 API 路由/装配层，保留 |
| `src/api/health_capabilities.py` | 211 | api-route | 真 API 路由/装配层，保留 |
| `src/api/health_endpoints.py` | 250 | api-route | 真 API 路由/装配层，保留 |
| `src/api/issue_vcs_index.py` | 460 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/json_safe.py` | 47 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/main.py` | 1085 | api-route | 真 API 路由/装配层，保留 |
| `src/api/merge_gate.py` | 472 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/merge_readiness.py` | 193 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/middleware.py` | 290 | api-route | 真 API 路由/装配层，保留 |
| `src/api/oauth_token.py` | 166 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/openapi.py` | 1019 | api-route | 真 API 路由/装配层，保留 |
| `src/api/openapi_merge.py` | 419 | api-route | 真 API 路由/装配层，保留 |
| `src/api/org_context.py` | 221 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/patrol.py` | 2283 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/patrol_compensate.py` | 690 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/pipeline_constants.py` | 104 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/pipeline_executor.py` | 436 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/pipeline_handoff_proxy.py` | 123 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/platform_object_ddl.py` | 173 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/review_format_gate.py` | 142 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/routing.py` | 67 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/run.py` | 85 | api-route | 真 API 路由/装配层，保留 |
| `src/api/run_webhook.py` | 40 | api-route | 真 API 路由/装配层，保留 |
| `src/api/scene_binding_repair.py` | 105 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/scene_plugin_scope.py` | 196 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/scene_skill_scope.py` | 592 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/scene_targets.py` | 250 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/server_common.py` | 1346 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/server_tasks.py` | 1184 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/session_repo_scope.py` | 461 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/session_store.py` | 1046 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/skill_display.py` | 131 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/spa.py` | 525 | api-route | 真 API 路由/装配层，保留 |
| `src/api/terminal_disposition.py` | 195 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/uuid_pk_migration.py` | 211 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/version_check.py` | 31 | api-helper | 通用辅助，保留并在后续批次评估 |
| `src/api/watchdog_redispatch_guard.py` | 767 | api-mgmt-helper/runtime-pending | 列入后续批次（本单 Out of Scope，不新增 runtime→api 依赖） |
| `src/api/website_mount.py` | 15 | api-route | 真 API 路由/装配层，保留 |

## 5. 导入边界门禁

- 新增 `scripts/check_import_boundaries.py`：`src/domains/runtime/**/*.py` 禁止新增 `import src.api` / `from src.api ...`；`src/api/**/*.py` 禁止新增 `sys.modules[__name__] = ...` 别名文件。
- `configs/import_boundaries_baseline.json` 登记迁移后存量逐文件计数，棘轮只拦新增/增长。
- 接入 `make lint`；新增 `tests/scripts/test_check_import_boundaries.py` 覆盖新增拦截、baseline 放行与存量不误伤。

## 6. 后续批次（本单不做，另建 issue 排期）

- 剩余 `api-mgmt-helper` 模块的 runtime 反向依赖（`a2a_dispatch_guard` / `a2a_dispatch_idempotency` / `session_store` / `pipeline_constants` 等）迁往 canonical domain。
- Step 6 巨型文件拆分、Step 7 注释治理（Out of Scope）。
