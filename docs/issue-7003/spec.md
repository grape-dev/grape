# Issue #7003 需求文档（spec）

> 来源：Issue #7003 评论 id=210578733（issue agent 二次门禁 go / rating=ready）。
> 基线快照 `dev-liufei@1ae8ee8b`（target_base_sha=1ae8ee8bcb3986a0e71abc79aff7dffb78c4842f）。

## 问题

路由层多处 `except Exception as e: raise HTTPException(500, detail={..., str(e)})`：

1. 自构造的 `HTTPException` 只进 `http_exception_handler`（无任何日志）——12-14 16:40–16:45
   29 次 500，`API error` 前缀 ERROR 0 条，排障双盲；
2. `detail.message` 回吐异常原文（内部路径/SQL），违反 #4458「异常原文不回显」约定。

## 目标

- 所有 5xx（含路由自构造 `HTTPException(500)`）必然产出一条四项字段 ERROR
  （`exc_type` / `exc_repr` / `request_id` / 截断堆栈，前缀 `API error (<path>)`）；
- In Scope 枚举的路由调用点 5xx 响应体不再含异常原文，统一通用文案
  「服务器内部错误，请稍后重试」（处理器兜底路径同样满足）；仓内其余存量
  回吐 `str(e)` 的 500 站点由后续 Issue 显式承接；
- 根因不丢：删 `str(e)` 的同时沿 `__cause__`/`__context__` 记录原始异常；
- 4xx/499/503/db_busy/db_lock 零回归。

## In Scope

1. `src/api/exception_handlers.py::http_exception_handler`：`status_code >= 500` →
   `log_api_error(request, exc, reason="http_exception_500", cause=...)`；响应头补 `X-Request-ID`；
   `_grape_flat_envelope` 分支信封不变。
2. 路由调用点改通用文案 + `raise ... from e`（文案以
   `exception_handlers.INTERNAL_ERROR_MESSAGE` 为唯一来源）：
   scenes.py 2775/4138/4468/6068、skills.py 3162/3215、agents.py 938、
   autopilot.py 1201/1215、orgs.py 586、patrol.py 72/130。路由内禁止再调 `log_api_error`
   （日志唯一出口 = 处理器）。
3. `src/api/run_webhook.py:35`：JSONResponse 500 不进处理器 → 通用文案 + `log_api_error(request, exc)`。
4. 新增 `tests/api/test_issue_7003_http_exception_500_logging.py`。

## Out of Scope

4xx/502/503/504 文案与外泄口径、统一错误信封重构、Loki 规则调整。
