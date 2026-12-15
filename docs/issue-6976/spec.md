# Spec: Issue #6976 — /static/openapi.json 客户端中断被记为 ERROR

> 完整 Spec 见 Issue #6976 评论 id=210536647（issue agent 发布）；本文件为开发侧落档摘要。

## Objective
客户端在响应阶段提前断开（h11 `LocalProtocolError('Too little data for declared Content-Length')`）不再被记为 ERROR/5xx，与服务端真实故障可区分。

## Scope
- In：`src/api/exception_handlers.py` 新增客户端中断谓词（ClientDisconnect + 精确匹配 h11 该 message）；全局兜底 handler 经谓词分流：WARNING + reason=client_abort（禁调 log_api_error、不计 5xx；正文含 exc_type/exc_repr/request_id）；ClientDisconnect 保留 499+INFO；单测（send 阶段降级 / ClientDisconnect 不回归 / 真实 500 仍 ERROR+500 / 反向用例）。
- Out：/static 路径级静默（禁止）；流式响应与去 BaseHTTPMiddleware 双重 send；Loki 规则运维侧；不改 `src/domains/insight/**`。

## 生产形态与 499 可达性
生产是响应已 start 后 h11 在 `EndOfMessage` 抛 `LocalProtocolError('Too little data for declared Content-Length')`。此时 starlette `ServerErrorMiddleware` 先调用本 handler，再**始终** re-raise（仅在响应未 start 时才发 handler 响应，见 `starlette/middleware/errors.py`），因此：

- **该形态下 499 响应体不可发**（响应已 start，handler 返回的 JSONResponse 被丢弃），异常穿出应用由 ASGI 服务端另记带堆栈的 ERROR；
- 能落地的是本模块的 WARNING 日志：前缀不含 `API error`、`reason=client_abort`、正文含 `exc_type`/`exc_repr`/`request_id`，不进 `log_api_error` 的 5xx 口径，Loki 按 reason 单独聚合。

测试用 `StreamingResponse` 在 send 阶段抛同一形态覆盖该阶段，断言 WARNING + 无 `API error` 行，**不断言 499 可达**。

## Acceptance
见 Issue 评论 Acceptance Criteria；Schema 变更：无。
