# Issue #4000 需求文档（Spec 摘要）

## 目标

`POST /api/runtime/traces`（worker OTLP trace 中继入口）在客户端**读取 body 阶段断开**时，
不再被兜成服务端 500 / `API error (path): ` 空 detail；断连按「客户端主动中止」静默收口并
可观测，使该端点 5xx 口径只反映真实服务端故障。

## 现象（生产实测）

- `{service_name="grape-worker"} |= "/api/runtime/traces"`：1h 594/5、6h 1722/34、
  24h 1889/34（200/500）；24h 内 4464 个 503 属 #3749 relay disabled 时段，与本缺陷分离。
- 同一 trace 紧跟一条 `level=WARNING` `API error (/api/runtime/traces): `，冒号后为空。
- Tempo 三例 trace：`exception.type=starlette.requests.ClientDisconnect`、`message` 为空、
  子 span `http receive` 带 `asgi.event.type=http.disconnect`，且**无 relay 转发 span**。

## 根因

1. `src/domains/runtime/routes/runtime.py` 的 `body = await request.body()` 在 relay 的
   `try/except` 之外；客户端在 body 读完前断开时 Starlette 抛 `ClientDisconnect`
   （`str()` 为空），未进入转发逻辑即冒泡。
2. 该端点无 `ClientDisconnect` 分支 → 落到全局 `Exception` 处理器。
3. 全局处理器（`src/api/exception_handlers.py`）历史版用 `{exc}` 直出，空消息异常只留
   `路径: `；该处已由 **#4248** 收口（日志带类名、`ClientDisconnect` 降级 499 + info），
   本 Issue 只需在**入口**把断连当成正常终止，避免依赖全局兜底与 5xx 口径。

## 范围（本条收口）

- relay 入口 `runtime_traces_relay`：把 `await request.body()` 纳入捕获；
  捕获 `ClientDisconnect` → 打点 `status="client_disconnect"` + INFO（含 `request_id`）
  + 返回 **204**（OTLP/HTTP 语义「已接收、无可回执」；2xx 不触发 worker 出口重试）。
- 只捕获 `ClientDisconnect`，不 `except Exception`：上游不可达仍 502、内部故障仍 500。
- 观测：`grape_trace_relay_requests_total{status="client_disconnect"}` 出现样本，
  现有 `status`（200/503/502/`relay_unreachable`）取值不受影响。
- 回归：新增 `tests/runtime/test_issue_4000_trace_relay_client_disconnect.py`。

## 非目标

- 不重做 #4248 已收口的全局处理器（其空消息异常日志已带类型名，本 PR 补一条配套断言即可）。
- 不改 OTLP payload 校验、trace 解析/转发链路、后端存储语义。
- 不改网关超时/重试策略与 worker exporter 配置；不放宽 5xx 告警阈值。

## 设计取舍

| 决策 | 选择 | 理由 |
|---|---|---|
| 断连返回码 | **204** | OTLP/HTTP 语义「已接收无可回执」；2xx 不触发 worker 重试；499 是 nginx 私有码 |
| 判定时机 | **捕获 `ClientDisconnect`** | 实测 Starlette 1.6.0 的 `request.is_disconnected()` 在 TestClient/无即时消息时会阻塞（anyio CancelScope 探测），前置判定不作为必经路径；读 body 抛异常即上游已断，覆盖完整 |
| 日志级别 | **INFO** | 客户端主动中止不是服务端故障，避免污染 ERROR/WARNING 检索 |

## 验收

- [x] 半截 body + `http.disconnect` → 204，响应体为空，无 `API error (...)` 告警，上游未被转发。
- [x] `grape_trace_relay_requests_total{status="client_disconnect"}` 计数 +1 且有样本。
- [x] 正常 OTLP 批量上报仍 200 且 body 原样转发（零回归）。
- [x] 全局处理器在 `str(exc)==""` 时日志仍含异常类名（已由 #4248 的 `tests/api/test_issue_4248_api_error_classname.py` 覆盖，本单不重复断言）。
- [x] 既有 relay / 4248 相关用例全绿；`make lint`、`scripts/check-arch.py` 通过。
- [ ] 上线后 24h 内 `/api/runtime/traces` 500 计数为 0（运维观测项，完成后勾选）。
