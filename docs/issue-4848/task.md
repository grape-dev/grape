# Task — Issue #4848 沙箱引擎健康分自愈复位与双维度透出

## 任务拆解与状态
- [x] T1 统计口径：`_aggregate_task_rows` 平台侧拒绝单列计数 +
  `last_self_failure_at`（`failed_platform` / `failed_platform_effective`）。
- [x] T2 数据透出：`_compute_and_persist` 输出 `failed_platform_tasks` 等字段，
  平台计数变化打 info 日志。
- [x] T3 自动复位：`_sandbox_auto_reset_quiet_seconds` / `_is_sandbox_runtime` /
  `_maybe_auto_reset_sandbox`，并在 `_compute_and_persist` 中接线与当轮重算。
- [x] T4 engine-status 双维度：`dispatch_blocked` / `dispatch_block_reason`
  （`_engine_health_entry`）。
- [x] T5 前端徽章拒派标记 + i18n 词条 + 前端 ratchet/cacheVer 同步。
- [x] T6 新增 `tests/runtime/test_issue_4848_sandbox_health_selfheal.py`。
- [x] T7 回归：`tests/runtime/test_health_scorer.py`、
  `tests/runtime/test_issue_4888_sandbox_resource.py`、前端 ratchet 三件套。

## 验收命令
```bash
python3 -m pytest tests/runtime/test_issue_4848_sandbox_health_selfheal.py -q
python3 -m pytest tests/runtime/test_health_scorer.py tests/runtime/test_issue_4888_sandbox_resource.py -q
python3 -m pytest tests/api/test_frontend_cache_version_ratchet.py \
  tests/api/test_frontend_bundle_source_ratchet.py \
  tests/api/test_i18n_locale_cache_ratchet.py -q
node tests/js/test_issue_3508_scene_engine_health.js
```

## 已知基线项
- `tests/runtime/test_health_scorer.py::TestBroadcastNoRegression::test_pick_engine_all_unhealthy_fallback`
  在改动前即为红（本机基线复现：`pick_engine` 返回 None），与本单改动无关，
  QA 复核时按基线失败处理（不因本单引入）。

## 产出
- 分支 `feat/issue-4848` → PR（base `dev-zj`）。
- 文档：`docs/issue-4848/{spec,plan,task}.md`。
- 测试：本单新增用例 + 上述回归命令全绿（基线既有失败除外）。