# Plan: Issue #6976

## 方案
在全局异常分类唯一实现/唯一注册点（`src/api/exception_handlers.py`）按「异常类型 + 异常文本」精确识别客户端中断：

1. 谓词 `is_client_abort_error(exc)`：`ClientDisconnect` 直接命中；`h11.LocalProtocolError` 仅 message 白名单等值（`Too little data for declared Content-Length`）命中；不看请求路径。
2. `global_exception_handler` 在 `log_api_error` 之前分流：WARNING（前缀不含 `API error`，extra 带 `reason=client_abort`）→ 499 + `reason=client_abort`；ClientDisconnect 既有 499+INFO 分支保持不变（行为等价并入谓词覆盖）。
3. `is_db_busy_error`（503）与兜底 500 路径顺序不变。

## 测试 seam
复用既有 seam：`FastAPI + install_exception_handlers` + `starlette.testclient`（同 tests/api 既有异常处理器测试形态），新增 `tests/api/test_issue_6976_client_abort.py`。
