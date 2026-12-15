# Plan: Issue #6976

## 方案
在全局异常分类唯一实现/唯一注册点（`src/api/exception_handlers.py`）按「异常类型 + 异常文本」精确识别客户端中断：

1. 谓词 `is_client_abort_error(exc)`：`ClientDisconnect` 直接命中；`h11.LocalProtocolError` 仅 message 白名单等值（`Too little data for declared Content-Length`）命中；不看请求路径。
2. `global_exception_handler` 统一用 `is_client_abort_error` 入口分流：ClientDisconnect 保留既有 INFO 日志与 499；其余命中（h11 形态）落 WARNING（前缀不含 `API error`，正文含 `exc_type`/`exc_repr`/`request_id`，extra 带 `reason=client_abort`）。生产形态下响应已 start，499 响应体发不出，只有该 WARNING 可落地（见 spec.md「生产形态与 499 可达性」）。
3. `is_db_busy_error`（503）与兜底 500 路径顺序不变。

## 测试 seam
复用既有 seam：`build_app(...)` + `install_exception_handlers(app)` + `starlette.testclient`（同 `tests/api/test_issue_4248_api_error_classname.py` 的真实入口装配链，覆盖二次注册覆盖缺陷），新增 `tests/api/test_issue_6976_client_abort.py`。send 阶段形态用 `StreamingResponse` 复现。
