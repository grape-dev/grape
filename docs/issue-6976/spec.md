# Spec: Issue #6976 — /static/openapi.json 客户端中断被记为 ERROR

> 完整 Spec 见 Issue #6976 评论 id=210536647（issue agent 发布）；本文件为开发侧落档摘要。

## Objective
客户端在响应阶段提前断开（h11 `LocalProtocolError('Too little data for declared Content-Length')`）不再被记为 ERROR/5xx，与服务端真实故障可区分。

## Scope
- In：`src/api/exception_handlers.py` 新增客户端中断谓词（ClientDisconnect + 精确匹配 h11 该 message）；全局兜底 handler 分流 WARNING + 499 + reason=client_abort（禁调 log_api_error、不计 5xx）；日志 extra reason=client_abort；单测（降级 / ClientDisconnect 不回归 / 真实 500 仍 ERROR+500 / 反向用例）。
- Out：/static 路径级静默（禁止）；流式响应与去 BaseHTTPMiddleware 双重 send；Loki 规则运维侧；不改 `src/domains/insight/**`。

## Acceptance
见 Issue 评论 Acceptance Criteria；Schema 变更：无。
