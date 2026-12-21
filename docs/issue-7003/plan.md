# Issue #7003 方案设计（plan）

## 1. `log_api_error` 支持链式原因（最小侵入）

新增可选参数 `cause: BaseException | None = None`：非空时在同一行 ERROR 追加
`cause_type=` / `cause_repr=` 与 cause 的截断堆栈，`extra` 同步补字段；前缀仍为
`API error (<path>)`，既有两参调用（webhook 路由、db_busy 分支）输出不变。

## 2. `http_exception_handler` 500 分支

```python
rid = None
if exc.status_code >= 500:
    rid = log_api_error(request, exc, reason="http_exception_500",
                        cause=exc.__cause__ or exc.__context__)
    headers = dict(headers) if headers else {}
    headers["X-Request-ID"] = rid
```

- 500 时无论是否 `_grape_flat_envelope` 都落日志（flat 分支响应信封形状不变，仅补头）；
- 4xx 不落 ERROR；409 等 4xx 路由分支不受影响。

## 3. 路由调用点

`detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}` + `raise ... from e`
（orgs.py:586 已带 `from e`，只换文案）。409 分支文案不动。

## 4. `run_webhook.py`

自有 `Exception` 处理器改：`log_api_error(request, exc)` → 500 + `X-Request-ID` +
`{"code": 500, "message": INTERNAL_ERROR_MESSAGE}`。

## 5. 测试 seam

按 #4248/#6292 的装配链（`build_app` / `FastAPI()` + `install_exception_handlers`），
TestClient + caplog 断言：

- 500：`API error (` / `exc_type=` / `exc_repr=` / `request_id=` / `cause_type=ValueError` /
  cause repr 含 `boom-internal`；响应体不含 `boom-internal`；头含 `X-Request-ID`；
- 同一 500 只有一条 `API error`（路由内不调 `log_api_error`）；
- 4xx 不产生 ERROR；
- flat envelope 500 信封不变。

## 提交拆分（TDD 红/绿）

1. `test(#7003): 失败测试` —— 新测试文件（先红）。
2. `feat(#7003): 处理器 500 落日志 + 链式原因` —— exception_handlers.py + run_webhook.py。
3. `feat(#7003): 调用点通用文案 + from e` —— 六个路由文件。
