# Plan: Issue #6890 实现方案

## 改动清单
1. `src/domains/runtime/pipeline/dispatch_env_declaration.py`（新增）
   - 声明分组：`declaration_kind` 显式声明优先，否则按名字前缀推断 deploy/org/model；
   - `apply_dispatch_env_declarations`：部署业务变量派生 + 模型 url/model/key 组装为 `AI_MODELS`；
   - `apply_org_env`：组织上下文成对注入；
   - `validate_interpreter`：存在 + `X_OK` 校验（派发侧 `_inject_task_python_env` 只下发候选路径）；
   - `validate_task_interpreter`：执行侧 `_apply_runtime_env_contract` 按执行主机校验并回退；
   - `append_dispatch_env_audit`/`parse_dispatch_env_audit`：快照审计（仅名字/状态）。
2. `src/domains/runtime/pipeline/event_pipeline.py`
   - `_inject_scene_env` 末尾统一调用 `_apply_dispatch_declaration_tail`（四个派发入口共用）；
   - `_inject_task_python_env` 仅注入候选解释器路径（不按派发主机判定）；
   - 组织上下文成对注入只在 `apply_org_env` 单点执行，移除内联重复解析。
2a. `src/domains/runtime/agents/executor.py`：`_apply_runtime_env_contract` 对 qa 任务按执行主机校验 `GRAPE_PYTHON`，不可用回退 `python3` 或置 `GRAPE_PYTHON_UNAVAILABLE`。
3. `src/kernel/scene_custom_env.py`：`normalize_custom_field` 透传 `declaration`。
4. `src/domains/mgmt/routes/scenes.py`：preset 合并保留 `declaration`。
5. `src/domains/runtime/routes/runtime.py`：任务详情返回 `dispatch_env_missing`。
6. `src/domains/runtime/routes/task_logs.py`：任务日志信息条返回 `dispatch_env_missing`。
7. `src/api/frontend/app/src/views/EventView.vue`：信息条展示缺失变量名。
8. `src/domains/mgmt/scene_env_detect.py`：部署/模型变量示例占位。
9. 测试：`tests/runtime/test_issue_6890_dispatch_env_declaration.py`（四类注入/缺失标记/执行侧解释器校验/详情展示）。

## 关键设计决策
- 派生只做仓库身份可锚定的值（应用名、clone 地址、产物来源），布局类变量不猜测，缺项显式标记。
- 审计只落变量名/状态/原因码，密钥与非密同构脱敏，随 `agent_tasks.env_extra` 加密快照持久化。
- 部署组仅在场景声明或 env 已带 `DEPLOY_*`（含 `DEPLOY_SERVER_IP/PORT` 端点）时激活；未声明的普通 SRE 合入任务零改动。

## 验证
- `python3 -m pytest tests/runtime/test_issue_6890_dispatch_env_declaration.py`
- `python3 -m pytest tests/runtime/test_issue_5317_qa_gate_entry.py`
- 相关 env 注入回归：`tests/runtime/test_issue_6299_runtime_env_contract_dispatch.py`