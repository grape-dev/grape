# Issue #7755 — 任务拆解

## 本 PR
- [x] 行为锚与 typed 状态契约测试 `tests/runtime/test_issue_7755_service_split.py`
- [x] `complete_task` 拆分为入口 + 阶段/辅助函数（`CompleteTaskState`）
- [x] `fail_task` 拆分为入口 + 阶段/辅助函数（`FailTaskState`）
- [x] `_redispatch_event` 拆分为入口 + 阶段/辅助函数，业务下沉 `pipeline/redispatch_flow.py`
- [x] `_cross_pipeline_handoff` 拆分为入口 + 阶段/辅助函数（`CrossPipelineHandoffState`）
- [x] `scripts/check_pipeline_contract.py` 扩展入口/阶段行数与状态袋门禁
- [x] `tests/scripts/test_check_pipeline_contract.py` 补充门禁正反用例
- [x] 既有源级守卫测试适配拆分后函数位置
- [x] 既有门禁全绿：`check_lock_heavy_ops` / `check_read_path_lock` /
      `check_import_boundaries` / `check_pipeline_contract` / `check_undefined_names`

## 后续批次清单（@大脑复核排期）
| 批次建议 | 函数 | 行数 | 模块 |
|---------|------|-----:|------|
| 第二批 | `enqueue_task` | 546 | `engine/service.py` |
| 第二批 | `_check_stale_queued_tasks` | 477 | `engine/service.py` |
| 第二批 | `claim_by_tag` | 457 | `engine/service.py` |
| 第三批 | `get_event_detail` | 489 | `routes/events.py` |
| 第三批 | `_query_pr_subscription_events` | 335 | `routes/issues.py` |
| 第四批 | `_ensure_issue_worktree_impl` | 1043 | `engine/repogit.py` |
| 第四批 | `ensure_repo_base` | 395 | `engine/repogit.py` |
| 第四批 | `ensure_worktree_git_writable` | 312 | `engine/repogit.py` |
