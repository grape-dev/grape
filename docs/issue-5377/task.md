# Task 拆解: Issue #5377

- [x] `acp_tool_names.py`：新增 `EDIT_APPROVAL_TOOL`、`tool_name_from_call_id()`，扩展 `resolve_tool_name()`。
- [x] `acp_client.py`：新增 `_tool_use_ids` 集合与 `_tool_input_from_update()` hook；`tool_call_update` 补发 use。
- [x] `hermes_acp.py`：记录已发 use id；`_tool_input_from_update` 覆写为 #976 提取口径。
- [x] `aishell_acp.py`：独立 `_handle_notification` 同步归一名与幂等补发。
- [x] `sandbox/wrappers/acp_wrapper.py`：内联 callId 前缀解析与幂等补发。
- [x] 新增回归测试 `tests/runtime/test_issue_5377_edit_approval_normalization.py`。
- [x] 运行相关单测 + `make lint` + `scripts/check-arch.py`。