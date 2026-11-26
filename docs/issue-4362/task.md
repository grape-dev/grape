# 任务拆解：Issue #4362

| # | 任务 | 状态 |
|---|------|------|
| 1 | `engine/node_artifacts.py`：声明解析（分组/简写/未知键忽略/未知 source warning/空=不校验）+ 保存端 strict 校验 | ✅ |
| 2 | `engine/node_artifacts.py`：节点解析（node_matches_agent_role 复用）+ validate（pass/missing 两分支 + deploy_evidence 校验器复用 + commit.trailer/pr.marker 回读回指）+ run 标记双路解析 | ✅ |
| 3 | 灰度：gate_version_floor / client_version_ok（GRAPE_ARTIFACT_GATE_VERSION，默认 0.3.5）+ evaluate_finish_gate 闸门评估（active/降级/fail-open） | ✅ |
| 4 | `engine/run_identity.py`：run_id 生成（uuid4）/ ensure_task_run 幂等落 agent_tasks.run_id/generation / inject_run_env / bind_takeover_session / merge_event_run_payload | ✅ |
| 5 | 迁移 `migrations/agent_run_columns.py`（202611250012，原 202611250001 撞号已 renumber，三列 + post_check）+ db_setup 注册 | ✅ |
| 6 | `routes/tasks.py`：finish 闸门（409 artifact_required + artifacts_warnings 降级 + client_version 字段）+ 外部上报 artifacts_missing 记 events.payload（不 409）+ VCS 回读 helper | ✅ |
| 7 | `routes/runs.py`：GET /api/runs/{run_id} 只读反查（复用 _require_repo_access，404 run_not_found / 跨仓 403）+ main.py 挂载 | ✅ |
| 8 | `engine/takeover.py`：claim 生成 run_id + 落 session/events.payload + build_bundle 注入 GRAPE_RUN_ID/GRAPE_GENERATION + expected_artifacts 前置提示 | ✅ |
| 9 | mgmt `scenes.py`：SceneNodeInput.artifacts 字段 + 保存端重复 key 400（create/update/market 四入口） | ✅ |
| 10 | 单测 `tests/runtime/test_issue_4362_node_artifacts.py`：36 用例（声明解析/校验两分支/灰度降级/code 区分/fail-open/标记双路/路由封装/外部上报） | ✅ |
| 11 | 回归：test_repogit + test_issue_3482_workspace_order + test_issue_2245_git_writable（66 passed）；make lint 全过；check-arch.py PASS；既有 test_task_complete 3 失败为基线既有（origin/weekly-mys 复核一致） | ✅ |
| 12 | CLI `grape runs status --run_id`：grape-cli 侧随契约发布（本仓范围外） | ⏳ |
