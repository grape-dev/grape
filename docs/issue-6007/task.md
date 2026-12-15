# Task: Issue #6007 任务拆解

1. [x] 注册表有效性/候选解析原语（`pipeline_config.py`）
2. [x] 注入侧接入（`session_store.resolve_scene_id` / `event_pipeline._scene_binding_valid`）
3. [x] 执行前快照校正接入（`_issue_authoritative_scene` / `reconcile_task_scene_env`）
4. [x] `scenes detail` 结构化错误补充 `candidates`
5. [x] 文档与 runbook 404 降级路径
6. [x] 新增回归测试 `tests/mgmt/test_issue_6007_scene_registry_resolution.py`
7. [x] 回归 `tests/runtime/test_issue_1745_scene_env_truth.py` / `test_issue_568_scene_visibility_unification.py` /
   `test_issue_533/534` / `tests/mgmt/test_issue_4502_scene_detail_issue_context.py` 等
8. [x] `make lint` + `python3 scripts/check-arch.py`