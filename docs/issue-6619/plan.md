# Plan: Issue #6619 — /faro/collect 降噪与 RUM 开关单一来源

> 目标合入分支：`dev-ljt` | 开发分支：`feat/issue-6619`

## 方案取舍

未启用 RUM 时的响应从 503 改为 **204 + 可识别 header**：

- 503 是 5xx，无论服务端日志怎么降级，网关状态码分布、Loki access log 与错误率口径都把它
  记成事故；浏览器缓存了旧 HTML 的客户端（页面已无 SDK，缓存里还有）会按 5xx 反复重试。
- 204 是「已接收并丢弃」，与 RUM best-effort 语义一致（与 #6292 上游 5xx 降级同口径），
  且不违反「不隐藏配置故障」：`X-Grape-Faro` / `X-Grape-Faro-Reason` 与 reason 日志都能定位。
- 保留 503 再补 `Retry-After` 无法满足「1 小时 0 条 503」的验收项，故不采用。

`Retry-After` 分两档：未启用 3600s（配置状态，重试无意义），上游故障 60s（瞬时状态）。

## 改动

| 文件 | 改动 |
|------|------|
| `src/api/frontend_flags.py` | `feature_flags()` 新增 `rum`（= `faro_enabled()`），与 `__FARO_ENABLED__` 同判据 |
| `src/api/frontend/shell/js/faro.js` | 门控改为 `__FARO_ENABLED__ === false \|\| __FEATURES__.rum === false` |
| `src/api/frontend/shell/index.html` | `faro.js?v=9` → `?v=10`（内容变更必须 bump） |
| `src/api/spa.py` | disabled → 204 + headers；上游 5xx / 异常 204 补 header 与 `Retry-After` |
| `src/api/middleware.py`、`src/api/server_common.py` | 删除只为 503 存在的 access-log 特判分支（端点不再产生 503） |
| `.env.example`、`deploy/README.md` | `GRAPE_FARO_UPSTREAM` 启用 / 禁用与 beta 操作步骤 |
| `deploy/grafana/{README.md,dashboards,alerts}` | 「固定 503」口径改为 204，面板应为 0 |
| `tests/api/test_issue_6619_faro_rum_gate.py` | 新增：204 header / 空体 / 双前缀 / flag 一致性 / faro.js 门控 |
| 既有 faro 测试 | #3743、#4248、#1077 断言按新契约更新 |

## 验证

- `pytest tests/api tests/insight`：新契约与既有 faro 用例全绿。
- `pytest tests/api/test_frontend_cache_version_ratchet.py`：`?v=` 冻结映射同步。
- beta 实机 1 小时窗口 0 条 503、前端无 Faro error 由 sre 验证。