"""通用审计注解 `@audited`：所有写接口一行接入；六要素 + trace 由上下文自动补齐。

社区同构做法（借鉴点）：
- Kubernetes audit：在 **response 阶段** 落记录，带 status/结果（本注解在 handler
  返回后写，抛 HTTPException 也写）；
- AWS CloudTrail：principal / sourceIPAddress / userAgent / requestID / errorCode
  （本注解落 actor / ip / user_agent / request_id / error_code）；
- OTel audit 语义：trace_id/span_id 关联（本注解落 trace 三元组）；
- django-auditlog / audited(gem)：声明式注解 + 显式 action/target（本装饰器参数同形）。

用法：
    @router.post("/x", operation_id="x")
    @audited
    def handler(...): ...

    @audited(event_type="scene_pin", target_type="scene", target_id="from_path")

不改变函数调用方式；wrapper 带 `__signature__`（已求值的真实签名），使 FastAPI
依赖注入在 `from __future__ import annotations` 模块里仍把 `Request` 识别为注入参数
（不依赖 FastAPI 版本对 `__wrapped__.__globals__` 的跟随方式）；同步函数仍走线程池；未装 writer 时是零成本透传。
"""
from __future__ import annotations

import functools
import inspect
import logging
import time
from typing import Any, Callable

from . import contexts
from .eventing import WRITE_METHODS, build_event, route_info, target_from_route
from .kinds import classify
from .mask import response_payload
from .metrics import inc as _metric_inc
from .model import Actor, Target
from .skip import resolve_operation as resolve_skip

_WRITER: Any | None = None
_ACTOR_RESOLVER: Callable[[dict], Actor] | None = None
_REPO_RESOLVER: Callable[[dict], str] | None = None
_DOMAIN_RESOLVER: Callable[[dict], str] | None = None
_ROUTE_MAP: dict | None = None
_ON_ERROR: Callable[[str, Exception], None] | None = None
_log = logging.getLogger("devops-bot")


def configure(writer: Any, *, actor_resolver: Callable[[dict], Actor] | None = None,
              repo_key_resolver: Callable[[dict], str] | None = None,
              domain_resolver: Callable[[dict], str] | None = None,
              route_map: dict | None = None,
              on_error: Callable[[str, Exception], None] | None = None) -> None:
    """由 install() 调用：注入写入器与身份解析。"""
    global _WRITER, _ACTOR_RESOLVER, _REPO_RESOLVER, _DOMAIN_RESOLVER, _ROUTE_MAP, _ON_ERROR
    _WRITER = writer
    _ACTOR_RESOLVER = actor_resolver
    _REPO_RESOLVER = repo_key_resolver
    _DOMAIN_RESOLVER = domain_resolver
    _ROUTE_MAP = route_map
    _ON_ERROR = on_error


def get_writer() -> Any | None:
    return _WRITER


def _status_of(rv: Any, exc: BaseException | None) -> tuple[int, bool]:
    if exc is not None:
        code = getattr(exc, "status_code", None)
        if isinstance(code, int):
            return code, False
        return 500, True
    code = getattr(rv, "status_code", None)
    if isinstance(code, int):
        return code, code >= 500
    return 200, False


def _resolve_detail(detail: Any, rv: Any, exc: BaseException | None) -> dict | None:
    if callable(detail):
        try:
            value = detail(exc if exc is not None else rv)
            return value if isinstance(value, dict) else None
        except Exception:
            return None
    return detail if isinstance(detail, dict) else None


def _emit(scope: dict, method: str, path: str, status: int, error: bool,
          duration_ms: float, *, event_type: str, target_type: str, target_id: str,
          detail: Any, rv: Any, exc: BaseException | None,
          subject_id: str, force: bool) -> None:
    writer = _WRITER
    if writer is None:
        return
    route, operation_id, module, handler = route_info(scope, _ROUTE_MAP)
    method = str(scope.get("method") or "").upper()
    kind = classify(method, route or path, handler)
    if not force:
        if resolve_skip(operation_id, module, handler):
            return
    actor = _ACTOR_RESOLVER(scope) if _ACTOR_RESOLVER else Actor()
    repo_key = _REPO_RESOLVER(scope) if _REPO_RESOLVER else ""
    domain = _DOMAIN_RESOLVER(scope) if _DOMAIN_RESOLVER else ""
    target = Target(target_type, target_id) if target_type or target_id else None
    if (target is None or not target.id) and isinstance(rv, dict):
        for key in ("id", "org_id", "task_id", "runtime_id", "scene_id", "skill_id",
                    "plugin_id", "credential_id", "token_id", "uid", "user_id"):
            if rv.get(key) not in (None, ""):
                inferred_type = target_type or (target.type if target else "")
                if not inferred_type:
                    inferred_type = target_from_route(route).type
                target = Target(inferred_type, str(rv[key])[:191])
                break
    payload = _resolve_detail(detail, rv, exc)
    resp = response_payload(rv)
    if resp is not None:
        payload = dict(payload or {})
        payload["resp"] = resp
    event = build_event(
        scope, method=method, path=path, status=status, error=error,
        duration_ms=duration_ms,
        event_type=event_type or "http_write",
        actor=actor, repo_key=repo_key, target=target, subject_id=subject_id,
        detail=payload, source="decorator", domain=domain, route_map=_ROUTE_MAP,
    )
    if exc is not None and not event.error_code:
        code = getattr(exc, "status_code", None)
        event.error_code = "" if isinstance(code, int) else type(exc).__name__
    if scope.get("_audit_capture") is not None and event.request_id:
        contexts.defer_event(event.request_id, event)
    else:
        writer.write(event)
    _metric_inc("emitted", {"domain": event.domain or "unknown",
                            "source": event.source or "decorator"})
    contexts.mark_explicit(event.request_id or None)


def _should_skip_method(scope: dict, event_type: str, sensitive: bool) -> bool:
    method = str(scope.get("method") or "").upper()
    if method in WRITE_METHODS:
        return False
    return not (event_type or sensitive)


def audited(func: Callable | None = None, *, event_type: str = "",
            target_type: str = "", target_id: str = "", detail: Any = None,
            subject_id: str = "", sensitive: bool = False, force: bool = False):
    """装饰器/装饰器工厂；不传参也可直接 `@audited`。"""

    def finalize(scope: dict, started: float, rv: Any, exc: BaseException | None) -> None:
        try:
            if contexts.is_explicit(contexts.request_id_var.get()):
                return
            status, error = _status_of(rv, exc)
            _emit(scope, str(scope.get("method") or "").upper(),
                  str(scope.get("path") or ""), status, error,
                  (time.perf_counter() - started) * 1000,
                  event_type=event_type, target_type=target_type,
                  target_id=target_id, detail=detail, rv=rv, exc=exc,
                  subject_id=subject_id, force=force)
        except Exception as exc:
            _metric_inc("errors", {"phase": "decorator_finalize"})
            _log.warning(f"audit decorator finalize failed: {type(exc).__name__}: {exc}")
            if _ON_ERROR is not None:
                try:
                    _ON_ERROR("audit_decorator_finalize_failed", exc)
                except Exception:
                    pass

    def decorate(fn: Callable) -> Callable:
        # 显式落已求值的真实签名：路由模块常带 `from __future__ import annotations`，
        # 注解为字符串；FastAPI 旧版按 wrapper.__globals__（本模块，无 Request 等路由类型）
        # 求值失败，会把 request 当必填 query 参数（422）。__signature__ 让
        # inspect.signature 直接给出解析后的注解对象，不依赖调用方版本。
        try:
            sig = inspect.signature(fn, eval_str=True)
        except (NameError, TypeError, ValueError):
            sig = inspect.signature(fn)
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                scope = contexts.scope_var.get()
                if scope is None or _WRITER is None or _should_skip_method(scope, event_type, sensitive):
                    return await fn(*args, **kwargs)
                started = time.perf_counter()
                rv = None
                exc: BaseException | None = None
                try:
                    rv = await fn(*args, **kwargs)
                    return rv
                except BaseException as err:
                    exc = err
                    raise
                finally:
                    finalize(scope, started, rv, exc)
            setattr(async_wrapper, "__signature__", sig)
            return async_wrapper

        @functools.wraps(fn)
        def sync_wrapper(*args, **kwargs):
            scope = contexts.scope_var.get()
            if scope is None or _WRITER is None or _should_skip_method(scope, event_type, sensitive):
                return fn(*args, **kwargs)
            started = time.perf_counter()
            rv = None
            exc: BaseException | None = None
            try:
                rv = fn(*args, **kwargs)
                return rv
            except BaseException as err:
                exc = err
                raise
            finally:
                finalize(scope, started, rv, exc)
        setattr(sync_wrapper, "__signature__", sig)
        return sync_wrapper

    if func is not None:
        return decorate(func)
    return decorate
