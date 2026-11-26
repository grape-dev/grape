# Issue #4000 方案设计

## 改动点

### 1. relay 入口断连收口（`src/domains/runtime/routes/runtime.py`）

现状（`runtime_traces_relay`）：

```
_max_body 校验 → body = await request.body()   # ← 异常在 try 之外
→ 413 判长 → httpx 转发（try 包住）→ 透传状态码
```

改为：

```
_max_body 校验
try:
    body = await request.body()
except ClientDisconnect:
    _relay_count("client_disconnect")
    log.info("trace relay client disconnected before body read: "
             f"request_id=... content_length=...")
    return _RelayResponse(status_code=204)
→ 413 判长 → httpx 转发（try 包住）→ 透传状态码
```

要点：
- 只捕获 `ClientDisconnect`（`from starlette.requests import ClientDisconnect`，与
  `src/api/exception_handlers.py` 同源），不吞其它异常；
- 204 无 body：OTLP/HTTP 语义「已接收、无可回执」，worker 侧 `relay_failure_kind()`
  对 2xx 走成功/复位分支，不触发重试放大；
- 打点与 200/502/503 共用 `_relay_count()`，`_relay_total` 未注册时静默（沿用既有语义）。

### 2. 观测 label

`grape_trace_relay_requests_total` 的 `status` 为字符串 label，无需预声明 —— 新取值
`client_disconnect` 首次出现即注册样本，不产生重复注册告警（`_PC(...)` 仍是模块内唯一定义）。

### 3. 全局处理器（不改代码，由 #4248 既有用例覆盖）

`src/api/exception_handlers.py` 在基线已由 #4248 收口：
- `ClientDisconnect` → 499 + `log.info("API client disconnected (...): ClientDisconnect")`；
- 其它异常 → `log.warning(f"API error ({path}): {exc_name}: {exc}")`，空消息异常也带类名。

本 PR 不改该文件，也**不重复**新增裸 FastAPI 断言：`tests/api/test_issue_4248_api_error_classname.py`
已按真实 `build_app` 装配链覆盖「空消息异常日志含类名 / ClientDisconnect→499」，本单仅在
CI 中把该文件与新用例同组复算，避免两处口径漂移（入口已收口时不应再依赖全局兜底产生 500）。

## 影响面

| 文件 | 改动 |
|---|---|
| `src/domains/runtime/routes/runtime.py` | 新增 import + 入口 try/except 收口分支（+17 行） |
| `tests/runtime/test_issue_4000_trace_relay_client_disconnect.py` | 新增 3 条用例 |
| `docs/issue-4000/{spec,plan,task}.md` | 新增文档 |

调用方契约：端点路由、鉴权（`_require_credential`）、请求体/响应头契约不变；唯一新增
行为是断连时由 500 变 204。指标新增一个 label 取值。

## 测试策略

- **断连**：裸 ASGI 调用（`http.request` 带 `more_body=True` + 随后 `http.disconnect`），
  断言 204、空 body、无 `API error` 告警、上游零请求；
- **打点**：调用前后 `get_sample_value(..., {"status": "client_disconnect"})` 差值为 1，
  并断言 `generate_latest` 里有该样本；
- **零回归**：真实 TestClient + 本地 `127.0.0.1` 临时 HTTP server，断言 200 且
  `/v1/traces` 收到原样 body；
- **配套**：全局处理器空消息日志口径不在本单重复断言，由
  `tests/api/test_issue_4248_api_error_classname.py` 在 CI 同组复算覆盖。

不用 `request.is_disconnected()` 前置判定：Starlette 1.6.0 的实现用
`anyio.CancelScope().cancel()` 探测一次 `receive()`，在消息未即时到达时会阻塞/丢消息
（本地 TestClient 实测挂起），作为必经路径风险高于收益。

## 风险

| 风险 | 应对 |
|---|---|
| 把正常上报误判为断连 | 只在 `body()` 抛 `ClientDisconnect` 时收口；正常读取路径零改动，并有 200 转发用例 |
| 204 被 worker 视为失败 | `relay_failure_kind()` 仅 429/5xx 可重试，2xx 复位退避；204 属成功语义 |
| 断连请求静默丢失无迹可寻 | INFO 含 `request_id`/`content-length`，并单独计数，指标与日志双通道可查 |

## 合入基线后收敛（arch-weekly-11-ljt `2b57597af`）

合入最新基线后，基线的 `init_database()` 初始化链会**提前载入 `src.domains.insight.observability`**，
registry 因此在会话级夹具阶段就存在、并跨用例存活；而 `tests/conftest.py::_isolate_src_modules_and_env`
逐用例弹出 `src.*` 模块 → 路由/引擎模块每次用例被重新导入，同名 Counter 二次构造抛
`DuplicateTimeseries`：

| 现象（合入基线实测） | 根因 | 收敛 |
|---|---|---|
| 本单打点用例与 #3749 的五条指标用例同组跑变红（基线自身跑该组本就 7 例红） | `_relay_total` 被 `except` 吞成 `None`：中继仍在转发，指标整体静默 | `_relay_counter()` 首次构造成功后把 collector 锚在 registry 上，重导入取回同一实例 |
| `test_selfcheck_warns_on_suffix_misconfiguration` 的 `len(warn)==1` 被无关告警污染 | `stale_uid.py` 两个 Counter 同样二次构造失败并逐条 WARNING | 同款锚点复用：指标连续、告警不再复现 |

两处都**不新增第二个构造点**（#3749 的源级守卫 `text.count('_PC("grape_trace_relay_requests_total"') == 1`
仍绿），请求路径语义不变：断连仍 204、上游不可达仍 502、禁用仍 503，仅把「二次构造失败后静默」
变成「复用既有实例」。
