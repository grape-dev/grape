"""共享异常处理器（Issue #596 P1：从 main.py 抽出，多入口复用）。

全局异常处理器：异常原文不回显客户端，响应通用文案 + request_id。

Issue #4248：全局兜底处理器的**唯一实现**在本模块。各入口（``build_app`` 以及
``main.py`` / ``grape_server.py`` 等在其后补的装配）统一经
``install_exception_handlers`` 注册，**禁止**在调用方再内联一份
``@app.exception_handler(Exception)``：FastAPI 以异常类为 key 存 handler，后注册会
静默覆盖先注册，导致改动只落在不生效的那份实现上。重复装配按幂等处理。

Issue #4295：新增 ``LockAcquireTimeout`` 专用处理器——进程级 ``db_lock`` 等锁超预算
是**本进程繁忙**（可重试），与「上游 VCS 故障」的 502 语义分离，统一返回
**503 + ``Retry-After``** 并记录带 owner/holder 的 ERROR，前端据此做"稍后自动重试"。
"""
import json
import traceback
import uuid

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from src.domains.mgmt.repo_hosting import UnhostedRepoError
from src.kernel.db_lock_metrics import LockAcquireTimeout

_INSTALLED_ATTR = "_grape_exception_handlers_installed"

# Issue #7395：建单缺省 repo_key 由 FastAPI 校验成 422，需补稳定错误码。
_AUTOPILOT_CREATE_PATH = "/api/autopilot/tasks"
_REPO_KEY_REQUIRED = "REPO_KEY_REQUIRED"

RETRY_AFTER_ENV = "DB_LOCK_RETRY_AFTER_S"
# Issue #5439：锁重试预算耗尽后的建议回退间隔——2s 远短于实际拥塞窗口（约 6 分钟
# 持续 503），客户端按 2s 回打继续失败；默认提升到 30s（env 可覆盖，建议 30–60s）。
# 这是**全局 LockAcquireTimeout 503 的统一默认**（不止 /api/tasks/complete）：503
# 的语义就是「本进程繁忙、稍后重试」，任何入口耗尽等锁预算都应给出可执行的退避
# 秒数，而不是只给收口路径特调；env 覆盖可让个别部署回落到更短间隔。
_RETRY_AFTER_DEFAULT_S = 30

# Issue #4458 C 组：异常日志字段截断（避免超长 repr/SQL 文本把日志撑爆）。
_EXC_REPR_MAX = 800
_STACK_FRAMES = 20
_STACK_LINE_MAX = 240

# Issue #7003：5xx 响应通用文案的唯一来源——路由自构造 HTTPException(500)、
# 全局兜底处理器与 run_webhook 入口共用同一文案，客户端口径不分叉。
INTERNAL_ERROR_MESSAGE = "服务器内部错误，请稍后重试"


def _request_id(request: Request) -> str:
    """请求作用域里的 request_id；缺失时生成并回写 scope，保证响应头/日志一致。"""
    rid = str(request.scope.get("request_id") or "").strip()
    if not rid:
        # 无 request-id 中间件的入口（测试/内部子应用）复用调用方头，缺失才生成。
        rid = str(request.headers.get("X-Request-ID") or "").strip()
    if not rid:
        rid = uuid.uuid4().hex[:12]
    request.scope["request_id"] = rid
    return rid


def _truncate(text, limit: int = _EXC_REPR_MAX) -> str:
    s = "" if text is None else str(text)
    return s[:limit] + ("…" if len(s) > limit else "")


def exception_log_fields(exc: BaseException) -> dict:
    """构造可诊断的异常字段：exc_type / exc_repr / 截断堆栈（Issue #4458）。

    保留为独立函数便于回归测试 ``str(exc) == ""`` 的异常形态：即使异常文本为空，
    ``exc_type`` 与 ``exc_repr`` 仍非空（``repr`` 恒包含类名）。
    """
    stack: list[str] = []
    try:
        for line in traceback.format_exception(type(exc), exc, exc.__traceback__)[-_STACK_FRAMES:]:
            for sub in str(line).rstrip("\n").splitlines():
                stack.append(sub[:_STACK_LINE_MAX] + ("…" if len(sub) > _STACK_LINE_MAX else ""))
    except Exception:  # pragma: no cover - 栈格式化失败不影响异常处理
        stack = []
    return {
        "exc_type": type(exc).__name__,
        "exc_repr": _truncate(repr(exc)),
        "exc_stack": stack[-_STACK_FRAMES:],
    }


# Issue #6976：h11 在响应 send/EndOfMessage 阶段因客户端提前断开抛出的精确形态。
# 仅白名单等值命中——``Too much data for declared Content-Length`` 等属服务端
# 写超量的真实缺陷，必须仍走 500 + ERROR，不得借同类型被吞掉。
_H11_CLIENT_ABORT_MESSAGES = frozenset({
    "Too little data for declared Content-Length",
})


def is_client_abort_error(exc: BaseException) -> bool:
    """客户端主动中止判定（Issue #6976）。

    覆盖 ``starlette.requests.ClientDisconnect`` 与 h11 响应阶段中断形态
    ``LocalProtocolError('Too little data for declared Content-Length')``。
    判定只看异常类型与异常文本，不看请求路径——路径级静默会掩盖真实 5xx。
    """
    if isinstance(exc, ClientDisconnect):
        return True
    try:
        import h11
    except Exception:  # pragma: no cover - 无 h11 的环境无该形态可判
        return False
    if isinstance(exc, h11.LocalProtocolError) and str(exc) in _H11_CLIENT_ABORT_MESSAGES:
        return True
    return False


def is_db_busy_error(exc: BaseException) -> bool:
    """数据库繁忙/锁竞争类异常判定（Issue #6292）。

    事故时段大量 500 的根因是 DB 写锁竞争（``database is locked`` / MySQL 1205
    锁等待超时 / 1213 死锁）——这是**可重试**的瞬时故障，不应以 500 外泄。
    ``db_lock`` 等锁超预算已有 ``LockAcquireTimeout`` → 503（#4295）；这里补上
    ``db.commit()``/直写连接绕过进程锁后的 ``OperationalError`` 形态。
    """
    try:
        import sqlite3
        if isinstance(exc, sqlite3.OperationalError):
            msg = str(exc).lower()
            return "locked" in msg or "busy" in msg
    except Exception:
        pass
    name = type(exc).__name__
    msg = str(exc).lower()
    if name in ("OperationalError", "DatabaseError", "InterfaceError"):
        return ("lock wait timeout" in msg or "deadlock" in msg
                or "database is locked" in msg or "too many connections" in msg)
    return False


def _retry_after_s() -> int:
    """锁等待超时后的建议重试间隔（秒，``DB_LOCK_RETRY_AFTER_S``，默认 30）。"""
    try:
        import os
        raw = os.environ.get(RETRY_AFTER_ENV, "")
        val = int(float(raw)) if str(raw).strip() != "" else _RETRY_AFTER_DEFAULT_S
    except (TypeError, ValueError):
        val = _RETRY_AFTER_DEFAULT_S
    return max(1, val)


def log_api_error(request: Request, exc: BaseException, *, reason: str = "",
                  cause: BaseException | None = None) -> str:
    """5xx 四项 ERROR 日志的唯一实现（exc_type / exc_repr / request_id / 截断堆栈）。

    Issue #4458 复审（Required-3）：路由在**自己**返回 500（不进全局处理器）时，
    也必须落同一形状的日志——否则 enqueue 失败 / 仓删失败两条路径只有 warning，
    排障时既无异常类型也无 request_id。全局处理器与此处共用本函数，保证
    ``API error (<path>): exc_type=... exc_repr=... request_id=...`` 日志口径一致
    （Loki 规则 ``API error (/webhook/gitcode)`` 依赖该前缀）。返回 request_id。

    Issue #7003：路由把 ``str(e)`` 换成通用文案后，原始异常是唯一根因线索——
    ``cause`` 沿 ``__cause__``/``__context__`` 传入时，同一行 ERROR 追加
    ``cause_type=``/``cause_repr=`` 与 cause 的截断堆栈，避免日志只剩外层
    HTTPException 而根因丢失。
    """
    from src.kernel.config import log
    rid = _request_id(request)
    fields = exception_log_fields(exc)
    suffix = f" reason={reason}" if reason else ""
    stack_lines = list(fields["exc_stack"])
    extra = {"exc_type": fields["exc_type"], "exc_repr": fields["exc_repr"],
             "request_id": rid, "exc_stack": fields["exc_stack"],
             "http_path": request.url.path, "reason": reason}
    if cause is not None and cause is not exc:
        cause_fields = exception_log_fields(cause)
        suffix += (f" cause_type={cause_fields['exc_type']}"
                   f" cause_repr={cause_fields['exc_repr']}")
        stack_lines += ["", "cause traceback:"] + cause_fields["exc_stack"]
        extra.update({"cause_type": cause_fields["exc_type"],
                      "cause_repr": cause_fields["exc_repr"],
                      "cause_exc_stack": cause_fields["exc_stack"]})
    log.error(
        "API error (%s): exc_type=%s exc_repr=%s request_id=%s%s\n%s",
        request.url.path, fields["exc_type"], fields["exc_repr"], rid, suffix,
        "\n".join(stack_lines),
        extra=extra,
    )
    return rid


def install_exception_handlers(app: FastAPI) -> None:
    """注册全局异常处理器（唯一注册点；对同一 app 幂等）。"""

    if getattr(app.state, _INSTALLED_ATTR, False):
        return
    setattr(app.state, _INSTALLED_ATTR, True)

    @app.exception_handler(LockAcquireTimeout)
    async def db_lock_timeout_handler(request: Request, exc: LockAcquireTimeout):
        """db_lock 有界等锁超时 → 503 + Retry-After（Issue #4295）。

        不再落进 500 兜底：503 让前端/调用方可辨别"稍后重试"而非"服务异常"，
        ``Retry-After`` 给出可执行的等待秒数；响应体带 reason 与 request_id 便于对账。
        """
        from src.kernel.config import log
        rid = request.scope.get("request_id", "-")
        retry_after = _retry_after_s()
        log.error(
            f"API db_lock acquire timeout ({request.url.path}): "
            f"waiter={exc.owner} waited={exc.waited:.2f}s budget={exc.timeout:.2f}s "
            f"holder={exc.holder} request_id={rid}")
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(retry_after)},
            content={
                "code": 503,
                "message": "服务繁忙（数据库锁等待超时），请稍后重试",
                "reason": "db_lock_acquire_timeout",
                "retryable": True,
                "retry_after_s": retry_after,
                "request_id": rid,
            },
        )

    @app.exception_handler(UnhostedRepoError)
    async def unhosted_repo_handler(request: Request, exc: UnhostedRepoError):
        # Issue #4246：未托管仓库在仓库级读接口统一 403 + code=unhosted。
        # 与 HTTPException 的响应信封保持一致（错误体放在 detail 下）。
        return JSONResponse(status_code=403, content={"detail": exc.as_body()})

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(request: Request, exc: RequestValidationError):
        """Issue #7395：autopilot 建单缺省 repo_key 的 422 追加稳定错误码。

        仅命中 ``POST /api/autopilot/tasks`` 且校验错误定位到 ``repo_key`` 时补充
        ``error_code``；其余校验错误委托 FastAPI 默认处理器，保持原有 422 契约不变。
        默认响应体经 ``jsonable_encoder`` 序列化，直接复用可避免把 ``ctx`` 中的
        异常对象原样输出。
        """
        if request.method == "POST" and request.url.path == _AUTOPILOT_CREATE_PATH:
            for err in exc.errors():
                loc = [str(part) for part in err.get("loc", ())]
                if "repo_key" in loc:
                    resp = await request_validation_exception_handler(request, exc)
                    body = json.loads(resp.body.decode())
                    body["error_code"] = _REPO_KEY_REQUIRED
                    return JSONResponse(status_code=resp.status_code, content=body)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        """Issue #4811：A2A 失败信封顶层化，同时保留 ``detail`` 副本。

        默认 FastAPI 会把路由 ``detail`` 包进 ``{"detail": ...}``；A2A 路由给
        异常打 ``_grape_flat_envelope`` 标记后，这里把同一批字段提升到顶层
        （含 code/reason_code/retryable/queue/details），并**保留 detail 副本**
        兼容既有 ``resp.json()["detail"]["error_code"]`` 消费方。未打标记的
        异常走原默认形态，行为不变。
        """
        detail = exc.detail
        headers = getattr(exc, "headers", None)
        # status_code >= 500 统一经 log_api_error 落一条可诊断 ERROR（沿
        # __cause__/__context__ 带出原始异常）；4xx 不落 ERROR。
        if exc.status_code >= 500:
            cause = exc.__cause__ or exc.__context__
            rid = log_api_error(request, exc, reason="http_exception_500", cause=cause)
            headers = dict(headers) if headers else {}
            headers["X-Request-ID"] = rid
        if getattr(exc, "_grape_flat_envelope", False) and isinstance(detail, dict):
            content = dict(detail)
            content.setdefault("detail", detail)
            return JSONResponse(status_code=exc.status_code, content=content,
                                headers=headers)
        return JSONResponse(status_code=exc.status_code,
                            content={"detail": detail}, headers=headers)

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        from src.kernel.config import log
        rid = _request_id(request)
        if is_client_abort_error(exc):
            # Issue #4248：空异常串（``ClientDisconnect`` 的 str 为空）会让排障出现盲区，
            # 日志至少带上异常类名。
            exc_name = type(exc).__name__
            if isinstance(exc, ClientDisconnect):
                # 客户端主动中止（页面卸载/切换，nginx 记 499）不是服务端故障：
                # 降级 info 并返回 499，不污染 5xx 错误率与 ERROR 日志。
                log.info(f"API client disconnected ({request.url.path}): {exc_name} request_id={rid}")
                return JSONResponse(
                    status_code=499, headers={"X-Request-ID": rid},
                    content={"code": 499, "message": "客户端已断开", "request_id": rid})
            # Issue #6976：响应已 start 后 h11 在 EndOfMessage 抛
            # LocalProtocolError('Too little data for declared Content-Length')——
            # starlette ServerErrorMiddleware 先调用本 handler 再始终 re-raise，
            # 故此处的 499 响应体在真实形态下发不出去（服务端另按 re-raise 记
            # 带堆栈的 ERROR）。能落地的是这条 WARNING：前缀不含 "API error"、
            # reason=client_abort，不进 log_api_error 的 5xx 口径，Loki 按 reason
            # 单独聚合。exc_repr 与其它出口同口径写进正文，按正文 grep 不漏。
            exc_repr = _truncate(repr(exc))
            log.warning(
                "API client aborted (%s): exc_type=%s exc_repr=%s request_id=%s reason=client_abort",
                request.url.path, exc_name, exc_repr, rid,
                extra={"exc_type": exc_name, "exc_repr": exc_repr,
                       "request_id": rid, "http_path": request.url.path,
                       "reason": "client_abort"},
            )
            return JSONResponse(
                status_code=499, headers={"X-Request-ID": rid},
                content={"code": 499, "message": "客户端已断开",
                         "reason": "client_abort", "request_id": rid})
        # Issue #6292：SQLite database is locked / MySQL 1205/1213 等 DB 繁忙是瞬时、
        # 可重试故障，统一降级 503 + Retry-After（含 reason=db_busy），不再以 500 外泄
        # 并污染错误率。日志带完整堆栈（log_api_error）便于定位持锁方。
        if is_db_busy_error(exc):
            rid = log_api_error(request, exc, reason="db_busy")
            retry_after = _retry_after_s()
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": str(retry_after), "X-Request-ID": rid},
                content={
                    "code": 503,
                    "message": "服务繁忙（数据库繁忙），请稍后重试",
                    "reason": "db_busy",
                    "retry_after_s": retry_after,
                    "request_id": rid,
                },
            )
        # Issue #4458 C 组：异常原文不回显客户端（#380/#395），但日志必须可诊断——
        # exc_type / repr / request_id / 截断堆栈四项齐全，``str(exc)==""`` 也不再盲区。
        # 与路由自行返回 500 的路径共用同一实现（log_api_error），日志口径唯一。
        rid = log_api_error(request, exc)
        return JSONResponse(
            status_code=500, headers={"X-Request-ID": rid},
            content={"code": 500, "message": INTERNAL_ERROR_MESSAGE,
                     "request_id": rid})