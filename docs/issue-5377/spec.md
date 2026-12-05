# Spec: Issue #5377 — edit-approval 调用日志 tool=unknown 且缺 tool_use

> 来源：Issue Agent 已发布 Spec（Issue #5377 评论「📋 Spec Document」），本文为 coding 侧落盘基线，口径与其一致。

## Objective
修复 agent_logs 采集侧对 edit-approval（写权限审批）调用的记录：工具名由 `unknown` 归一为真实名 `edit-approval`，并按 `tool_call_id` 幂等补齐缺失的 `tool_use`，使每次审批调用具备完整的 use/finish 事件对，可据 id 还原审批的编辑内容。

成功标准：复现窗口（seq 158491 / 158560）同类记录不再出现 `tool=unknown`；edit-approval 具备匹配的 `tool_use` 与 `tool_finish`；terminal/read/patch 等其他工具无回归。

## Scope
### In Scope
- ACP 归一化侧按 `toolCallId` 前缀 `edit-approval-*` 兜底解析真实工具名（`src/domains/runtime/agents/acp_tool_names.py`）。
- `tool_call_update` 到达 completed/failed 且该 `toolCallId` 尚未发过 `tool_use` 时，幂等补发 `tool_use`（`acp_client.py`、`hermes_acp.py`、`aishell_acp.py`）。
- 沙箱独立脚本 `sandbox/wrappers/acp_wrapper.py` 同口径对齐。
- 新增回归单测，覆盖仅 finish、幂等、其他工具无回归、沙箱路径。

### Out of Scope
- 不修改引擎侧审批业务逻辑、权限白名单与审批决策。
- 不回溯历史数据，仅保证增量采集。
- 不改变 terminal/read/patch 等已有工具的日志记录行为。

## Acceptance Criteria
- [ ] `edit-approval-*` 的 `tool_finish` 工具名为 `edit-approval`，不再为 `unknown`。
- [ ] 仅收到 `tool_call_update` 的 edit-approval 调用被补发匹配的 `tool_use`，且按 `tool_call_id` 幂等不重复。
- [ ] terminal/read/patch 等工具不产生重复 `tool_use`，行为与既有口径一致。
- [ ] 现有测试通过，新增回归用例覆盖新功能。