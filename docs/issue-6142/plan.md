# Plan: Issue #6142 — 托管权限预检 429 限流归因修正

> Target Branch: `weekly-mys`

## 改动点

| 文件 | 改动 |
|------|------|
| `src/domains/mgmt/routes/_vcs_error_map.py` | 共享限流口径：`_RETRY_HINT_RATE_LIMITED`、`_clamp_retry_after`、`upstream_retry_after`、`rate_limited_message`、`host_rate_limited_detail`（命中文案由 `rate_limited_message` 动态生成，不保留固定文案常量） |
| `src/domains/mgmt/routes/repos.py` | 模块级别名 `_host_rate_limited_detail` / `_upstream_retry_after`；`_v5_host_precheck` 的 `except RuntimeError` 改用 `_classify_host_error(e)`；`_host_http_error_code` 识别 `RATE_LIMITED` |
| `tests/mgmt/test_issue_6142_host_precheck_rate_limited.py` | 新增 429 归因、Retry-After 解析、404/401/403/5xx 回归与端到端 429 用例 |

## 关键决策

1. **唯一分类源**：预检分支不再自行正则解析状态码，统一走 `_classify_host_error(e)`；
   429（及潜在其它状态码）的归因与同文件既有口径一致，避免第二套映射漂移。
2. **429 独立 detail**：新增 `host_rate_limited_detail` 而不是复用 `host_502_detail`，
   保证 `error_code=RATE_LIMITED`、`retryable=true`、结构化 `retry_after` 与响应头同源。
3. **Retry-After 取值**：`UpstreamAPIError.headers` 优先（保留上游真实响应头），已预计算的
   `retry_after` 直读，文本内嵌兜底，缺省 60s；默认按上游原值执行，仅
   `GRAPE_HOST_RATE_LIMIT_{MIN,MAX}_SECONDS` 配置时才收窄，避免无据的本地经验上限。
4. **防泄露**：detail 只含阶段/状态码等结构化字段，不拼上游 URL/报文；上游原文仅 `log.warning`。
5. **诊断落库**：429 时 `fail_record("precheck_permission","rate_limited","partial")`，
   与前端 `host_status/host_step/host_error` 展示口径一致。
6. **透传链路**：预检 `HTTPException` 在 `host_repo` 的 `except HTTPException: raise` 直接透传；
   FastAPI 自定义 HTTPException 处理器保留 `headers`，429 + `Retry-After` 直达客户端。

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| 502→429 改变前端重试分支 | 429 标准语义 + `retryable/retry_hint` 明确等待；保留 `code/message` |
| 分类器替换导致状态码漂移 | 404/401/403/500/503 参数化回归用例锁定 |
| Retry-After 缺失/非法 | 缺省 60s；越界仅在运维显式配置 env 边界时收窄；非数字回落缺省 |
| 泄露上游信息 | 仅结构化字段；测试断言响应不含上游 URL/报文 |