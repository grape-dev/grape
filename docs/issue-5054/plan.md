# Issue #5054 方案设计

## 落点

1. `src/domains/runtime/engine/resource_stack.py`
   - `tail_lines(path, lines)`：从文件末尾按 8KB 块回读（上限回溯 1MB），不整文件载入；
   - `read_process_output(stdout, stderr, exit_code, lines)`：返回
     `{exit_code, stdout_tail, stderr_tail, log_path}`，缺失/不可读降级为空值；
   - `TaskResourceStack.track_process_output()` / `.read_process_output()`：任务级登记与回读。

2. `src/domains/runtime/agents/acp_client.py`
   - 新增 hook `_decorate_tool_output(output_text, update) -> (text, extra)`，默认原样返回；
   - `tool_call_update(completed/failed)` 先过 hook，再发 `tool_finish`（`extra` 合入）与
     `tool_result`（装饰后文本）。`extra` 为空时事件契约与旧版逐字段相等。

3. `src/domains/runtime/agents/hwcloud_acp.py`
   - `_parse_process_snapshot` / `_format_tail_section` / `_has_no_wrap_flag` 等纯函数；
   - `_HwcloudACPSimpleClient._decorate_tool_output` 覆写：识别 `[process: ...]` +
     `── output files ──` 快照 → 经 TaskResourceStack 回读尾部并追加段落；
   - `HwcloudACPBackend.stream_execute` 注入 `output_tail_lines` / `no_wrap_all` /
     `process_output_reader`，`done` 追加 `process_results`。

## 配置

| 配置 | 默认 | 语义 |
|------|------|------|
| `HWCLOUD_OUTPUT_TAIL_LINES` | 20 | 尾部回显行数（任务 env 优先，回退 os.environ，下限 1） |
| `HWCLOUD_SESSION_NO_WRAP` | 关 | 全局原样透传（1/true/yes/on） |
| 命令含 `--no-wrap` | — | 该工具结果原样透传，不做尾部装饰 |

## 兼容与降级

- 普通命令完整输出（非快照）不做任何改动；
- 日志文件缺失/为空：仅回显已知的日志路径与退出码；
- `process_results` 仅在存在快照时出现，旧消费者无感知。

## 测试

`tests/runtime/test_issue_5054_long_command_output.py`：尾部回读、结构化字段、
`--no-wrap` / 全局开关透传、非快照不变、缺失文件降级。