# Issue #5300 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 完成哨兵与等待回读 | `resource_stack.py`（`exit_code_ready` / `wait_for_exit_code` / `read_process_output(wait=...)`） | 完成 |
| 2 | 装饰层按快照状态等待后回读 | `hwcloud_acp.py` `_HwcloudACPSimpleClient._decorate_tool_output` | 完成 |
| 3 | 敏感命令结果未知提示 | `hwcloud_acp.py` `_is_retry_unsafe_command` + warning/`retry_unsafe` | 完成 |
| 4 | 等待上限配置 | `HWCLOUD_PROCESS_WAIT_SECONDS`（默认 120s，任务 env 优先） | 完成 |
| 5 | 复现单测 | `tests/runtime/test_issue_5300_process_output_timing.py` | 完成 |
| 6 | 降级指引 | `docs/issue-5300/runbook-fallback.md` | 完成 |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_5300_process_output_timing.py tests/runtime/test_issue_5054_long_command_output.py -q
make lint
python3 scripts/check-arch.py
```