# Plan: Issue #5377 — edit-approval 工具名归一 + tool_use 补齐

## 根因
hermes 引擎的 edit-approval（写权限审批）调用只发 `tool_call_update`（带 `toolCallId=edit-approval-*` + `status`），不预先发 `tool_call`，且无 name/title：
- `tool_call_update` 取名仅走「缓存 → title → unknown」，缓存空、title 空 → `unknown`；
- `_handle_notification` 只在 `tool_call` 分支发 `tool_use`，故无匹配 use 事件。

## 方案
1. `acp_tool_names.py` 新增 `tool_name_from_call_id()`：仅识别 `edit-approval` 前缀，未知前缀返回空串（不误伤其他工具）。
2. `resolve_tool_name(cached, title, tool_call_id="")` 取名优先级扩展为：缓存 → title 解析 → toolCallId 前缀 → title 原文 → unknown。
3. 基类 `acp_client._handle_notification`：记录已发 `tool_use` 的 `tool_call_id` 集合 `_tool_use_ids`；`tool_call_update` completed/failed 时，若该 id 未发过 use 且可被 call_id 前缀识别，则先补发 `tool_use`（输入走 hook `_tool_input_from_update`，hermes 覆写为 #976 增强提取）。
4. `hermes_acp` / `aishell_acp` 覆写/独立 `_handle_notification` 同步：记录已发 use id、取名加 call_id 前缀、幂等补发。
5. `sandbox/wrappers/acp_wrapper.py` 内联同口径实现。

## 幂等与回归
- 补发以 `tool_call_id` 为键，重复 update 只补一次。
- 仅对 call_id 前缀可识别的调用补发；普通工具（terminal/read/patch）行为不变。

## 测试
- 新增 `tests/runtime/test_issue_5377_edit_approval_normalization.py`，覆盖归一、幂等、其他工具无回归、沙箱路径。