# Plan: Issue #6650

## 兜底位置
两条收尾路径共用同一辅助函数，避免只修一条、另一条继续崩：

| 路径 | 收尾点 | 现行行为 |
|---|---|---|
| 进程内 `HermesACPBackend.stream_execute` | 循环结束、`stop_reason` 已定 | 裸调用 → AttributeError → `exit_code=-1` |
| 云沙箱 `_run_acp_session` | 同上（`executor.py` 云沙箱入口） | 同签名，同一崩溃面 |

`_consume_pending_prompt_errors(client, label)`：`getattr(client, "consume_pending_errors", None)`，为 `None` 时 `log.warning`（含 client 类型）返回 `[]`；存在时照旧消费。缺失只影响「引擎错误明细」这一辅助能力，`stopReason=error` 的 `result.error` / `turn_end error` 仍由 `_prompt_error_events` 写入 `error_events`。

## 改动点（文件 → 位置）
1. `hermes_acp.py`：`_prompt_error_events` 之后新增 `_consume_pending_prompt_errors`。
2. `hermes_acp.py:644`（`stream_execute` 收尾）：改调辅助函数。
3. `hermes_acp.py:1913`（`_run_acp_session` 收尾）：改调辅助函数。

## 测试（tests/runtime/test_issue_6650_hermes_pending_errors_optional.py）
- 进程内路径：fake hermes 子进程（`end_turn`）+ `delattr(_ACPSimpleClient, "consume_pending_errors")` 复现版本不一致 → `exit_code=0`、errors 无 AttributeError、warning 命中。
- 云沙箱路径：fake `ACPTransport` 应答 initialize/session/new/session/prompt + 同一 `delattr` → 同上断言。
- 回归：`test_issue_6128_hermes_acp_error_payload.py`（方法存在时的错误载荷消费）与 hermes 相关存量用例。