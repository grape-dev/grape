# Plan: Issue #6438

## 实现步骤
1. `src/kernel/a2a_handoff_hint.py`：新增跨场景交办可复制样例常量（含 `carried_context`）与 mgmt 405 重定向构造器。
2. `src/domains/runtime/routes/webhook.py`：错误信封样例改用内核常量，消除两处 `target_scene_id`/`target_node` 漂移。
3. `src/api/grape_server.py`：mgmt 兜底返回结构化可执行 a2a 指引（字段名 + 样例 + 替代入口）。
4. `src/api/openapi.py`：`SIDE_PROCESS_CONTRACT_GROUPS` 增加 `/api/pipeline` → event webhook；live `/openapi.json` 合并 `pipeline_handoff`。
5. `tests/runtime/test_issue_6438_pipeline_handoff_routing.py`：event 挂载、a2a 等价透传、mgmt 可执行重定向、live 契约对齐。

## 测试
- 新增：`tests/runtime/test_issue_6438_pipeline_handoff_routing.py`
- 回归：`test_pipeline_handoff_api.py`、`test_issue_4922_cross_pipeline_handoff_errors.py`、`test_a2a_contract_split.py`、`test_openapi.py`