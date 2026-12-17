# Issue #6260 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 状态分类与空输出语义 | `resource_stack.py`（`classify_process_status`、`read_process_output`） | 已完成 |
| 2 | 超大输出摘要 | `resource_stack.py`（`summarize_output`） | 已完成 |
| 3 | 装饰层状态落结构化与文案 | `hwcloud_acp.py`（`_decorate_tool_output` / `_format_tail_section` / `_call_process_reader`） | 已完成 |
| 4 | 后到终态覆盖 process_results | `hwcloud_acp.py` | 已完成 |
| 5 | 摘要脱敏 | `executor.py` | 已完成 |
| 6 | 判读帮助文档 | `help/usage/cli.md`、`docs/issue-5300/runbook-fallback.md` | 已完成 |
| 7 | 回归与新增单测 | `tests/runtime/test_issue_6260_process_result_status.py` | 已完成 |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_6260_process_result_status.py \
  tests/runtime/test_issue_5300_process_output_timing.py \
  tests/runtime/test_issue_5054_long_command_output.py -q
```