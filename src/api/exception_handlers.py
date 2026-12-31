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
from src.api.startup_selfcheck import (
    EXCEPTION_HANDLERS_ATTR,
    log_install_state,
)
from src.kernel.db_lock_metrics import LockAcquireTimeout

_INSTALLED_ATTR = EXCEPTION_HANDLERS_ATTR

_AUTOPILOT_CREATE_PATH = "/api/autopilot/tasks"
_REPO_KEY_REQUIRED = "REPO_KEY_REQUIRED"

RETRY_AFTER_ENV = "DB_LOCK_RETRY_AFTER_S"
_RETRY_AFTER_DEFAULT_S = 30

_EXC_REPR_MAX = 800
_STACK_FRAMES = 20
_STACK_LINE_MAX = 240

INTERNAL_ERROR_MESSAGE = "服务器内部错误，请稍后重试"


def request_id(request: Request) -> str:
    rid = str(request.scope.get("request_id") or "").strip()
    if not rid:
        rid = str(request.headers.get("X-Request-ID") or "").strip()
    if not rid:
        rid = uuid.uuid4().hex[:12]
    request.scope["request_id"] = rid
    return rid


def _truncate(text, limit: int = _EXC_REPR_MAX) -> str:
    s = "" if text is None else str(text)
    return s[:limit] + ("…" if len(s) > limit else "")


def exception_log_fields(exc: BaseException) -> dict:
    stack: list[str] = []
    try:
        for line in traceback.format_exception(type(exc), exc, exc.__traceback__)[-_STACK_FRAMES:]:
            for sub in str(line).rstrip("\n").splitlines():
                stack.append(sub[:_STACK_LINE_MAX] + ("…" if len(sub) > _STACK_LINE_MAX else ""))
    except Exception:
        stack = []
    return {
        "exc_type": type(exc).__name__,
        "exc_repr": _truncate(repr(exc)),
        "exc_stack": stack[-_STACK_FRAMES:],
    }


_H11_CLIENT_ABORT_MESSAGES = frozenset({
    "Too little data for declared Content-Length",
})


def is_client_abort_error(exc: BaseException) -> bool:
    if isinstance(exc, ClientDisconnect):
        return True
    try:
        import h11
    except Exception:
        return False
    if isinstance(exc, h11.LocalProtocolError) and str(exc) in _H11_CLIENT_ABORT_MESSAGES:
        return True
    return False


def is_db_busy_error(exc: BaseException) -> bool:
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


def retry_after_s() -> int:
    try:
        import os
        raw = os.environ.get(RETRY_AFTER_ENV, "")
        val = int(float(raw)) if str(raw).strip() != "" else _RETRY_AFTER_DEFAULT_S
    except (TypeError, ValueError):
        val = _RETRY_AFTER_DEFAULT_S
    return max(1, val)


_retry_after_s = retry_after_s


def log_api_error(request: Request, exc: BaseException, *, reason: str = "",
                  cause: BaseException | None = None) -> str:
    from src.kernel.config import log
    rid = request_id(request)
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

    if getattr(app.state, _INSTALLED_ATTR, False):
        return
    setattr(app.state, _INSTALLED_ATTR, True)
    log_install_state(app)

    @app.exception_handler(LockAcquireTimeout)
    async def db_lock_timeout_handler(request: Request, exc: LockAcquireTimeout):
        from src.kernel.config import log
        rid = request.scope.get("request_id", "-")
        retry_after = retry_after_s()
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
        return JSONResponse(status_code=403, content={"detail": exc.as_body()})

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(request: Request, exc: RequestValidationError):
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
        detail = exc.detail
        headers = getattr(exc, "headers", None)
        if exc.status_code >= 500:
            cause = exc.__cause__ or exc.__context__
            rid = log_api_error(request, exc, reason="http_exception_500", cause=cause)
            headers = dict(headers) if headers else {}
            headers["X-Request-ID"] = rid
            if isinstance(detail, dict) and not getattr(exc, "_grape_flat_envelope", False):
                detail = {**detail, "request_id": rid}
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
        rid = request_id(request)
        if is_client_abort_error(exc):
            exc_name = type(exc).__name__
            if isinstance(exc, ClientDisconnect):
                log.info(f"API client disconnected ({request.url.path}): {exc_name} request_id={rid}")
                return JSONResponse(
                    status_code=499, headers={"X-Request-ID": rid},
                    content={"code": 499, "message": "客户端已断开", "request_id": rid})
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
        if is_db_busy_error(exc):
            rid = log_api_error(request, exc, reason="db_busy")
            retry_after = retry_after_s()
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
        rid = log_api_error(request, exc)
        return JSONResponse(
            status_code=500, headers={"X-Request-ID": rid},
            content={"code": 500, "message": INTERNAL_ERROR_MESSAGE,
                     "request_id": rid})