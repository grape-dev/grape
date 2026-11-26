"""进程退出归因埋点（Issue #4458 A 组，kernel 级、可被 mgmt/worker 复用）。

背景（2026-11-26 现网事件）：event 进程在 ``bg:asyncio_9`` 持锁 102.83s 后重启，
日志里没有 SIGTERM / ``Shutting down`` / 异常栈 / OOM 记录，运维无法区分崩溃、被
杀还是人工重启；启动序列（``kernel ports bound``）也无法与上一轮退出配对。

本模块提供统一的三路退出登记：

- 信号：``SIGTERM`` / ``SIGINT``（链式调用前一个 handler，不接管进程退出）；
- ``atexit``：正常解释器退出兜底；
- ASGI lifespan shutdown：uvicorn 优雅退出最可靠的路径；
- 未捕获异常：``sys.excepthook``。

所有路径经 ``emit_exit(reason)`` 汇聚：同一 ``boot_id`` 只落一条结构化
``service_exit``，reason 按 信号 > 未捕获异常 > lifespan > atexit 优先级，
更高优先级可在低优先级之后替换记录（``service_exit_update``）。记录含：

``boot_id / pid / exit_reason / last_request / last_lock(owner,held_s) / inflight``

启动序列行追加同一 ``boot_id``（见 ``contracts_wiring.bind_all``），运维可用一条
查询把「启动 ↔ 退出」配对。**不接管退出**：信号 handler 只记录并转交前一个
handler（通常是 uvicorn 的 should_exit），不主动 ``sys.exit``。
"""
from __future__ import annotations

import atexit
import os
import signal
import sys
import threading
import time
import traceback
import uuid
from typing import Any

_BOOT_ID = uuid.uuid4().hex[:12]
_LOCK = threading.Lock()
_SERVICE = "grape"
_STARTED_AT = time.time()
_LAST_REQUEST: dict | None = None

# reason -> 优先级（高者可替换低者）
_REASON_PRIORITY = {
    "signal:sigterm": 40,
    "signal:sigint": 41,
    "uncaught_exception": 30,
    "lifespan_shutdown": 20,
    "atexit": 10,
}
# 同一 reason 只发一次；更高优先级可替换当前记录
_EMITTED_REASONS: set[str] = set()
_CURRENT_EXIT: dict | None = None
_HOOKS_INSTALLED = False
_PREV_HANDLERS: dict[int, Any] = {}
_PREV_EXCEPTHOOK: Any = None

_RECORD_MAX = 400
_STACK_FRAMES = 20
_STACK_LINE_MAX = 240

_METRIC = None  # 可选 prometheus Counter（install_metrics 注入）
_METRIC_REGISTRY = None


def boot_id() -> str:
    """本进程的启动标识（进程生命周期内恒定）。"""
    return _BOOT_ID


def new_boot_id() -> str:
    """供重启/测试显式换一个 boot_id（不改变已发出的启动行语义）。"""
    global _BOOT_ID
    _BOOT_ID = uuid.uuid4().hex[:12]
    return _BOOT_ID


def startup_attrs() -> dict:
    """启动日志追加字段（``kernel ports bound`` 等启动序列行使用）。"""
    return {"boot_id": _BOOT_ID, "pid": os.getpid()}


def mark_service(service: str) -> None:
    """声明当前进程角色并记录启动（不注册信号钩子，lifespan 入口使用）。"""
    global _SERVICE
    _SERVICE = str(service or "grape")
    record_start("start")


def record_start(event: str = "start", extra: dict | None = None) -> dict:
    """记录一次进程启动（与退出记录共用 boot_id）。"""
    from src.kernel.config import log

    rec = {"event": event, "boot_id": _BOOT_ID, "pid": os.getpid(),
           "service": _SERVICE, "started_at": _STARTED_AT}
    if extra:
        rec.update(extra)
    try:
        log.info("service_lifecycle: event=%s boot_id=%s pid=%s service=%s",
                 event, _BOOT_ID, rec["pid"], _SERVICE,
                 extra={**rec, "service_event": event})
    except Exception:  # pragma: no cover - 启动日志失败不得阻断启动
        pass
    _inc_metric(event)
    return rec


def _inc_metric(event: str) -> None:
    if _METRIC is None:
        return
    try:
        _METRIC.labels(event=event).inc()
    except Exception:  # pragma: no cover - 指标绝不阻断主流程
        pass


def install_metrics(registry) -> None:
    """把 ``grape_service_lifecycle_events_total{event}`` 注册到 registry（幂等）。"""
    global _METRIC, _METRIC_REGISTRY
    if registry is _METRIC_REGISTRY and _METRIC is not None:
        return
    try:
        from prometheus_client import Counter
        _METRIC = Counter(
            "grape_service_lifecycle_events_total",
            "Process lifecycle events (start/exit) for boot_id pairing (Issue #4458).",
            ["event"],
            registry=registry,
        )
        _METRIC_REGISTRY = registry
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
        return
    except Exception:  # pragma: no cover
        return
    _METRIC.labels(event="start").inc()
    if _CURRENT_EXIT is not None:
        _METRIC.labels(event="exit").inc()


def record_request(method: str, path: str, status: int) -> None:
    """中间件调用：记录最后处理过的请求（退出记录会带上）。"""
    global _LAST_REQUEST
    try:
        _LAST_REQUEST = {"method": str(method or ""), "path": str(path or "")[:200],
                         "status": int(status), "at": time.time()}
    except Exception:  # pragma: no cover
        pass


def last_request() -> dict | None:
    return dict(_LAST_REQUEST) if _LAST_REQUEST else None


def _truncate(value: Any, limit: int = _RECORD_MAX) -> str:
    text = "" if value is None else str(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def _stack_summary(exc: BaseException | None = None) -> list[str]:
    try:
        if exc is not None:
            lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        else:
            lines = traceback.format_stack()
    except Exception:  # pragma: no cover
        return []
    out = []
    for line in lines[-_STACK_FRAMES:]:
        for sub in str(line).rstrip("\n").splitlines():
            out.append(sub[:_STACK_LINE_MAX] + ("…" if len(sub) > _STACK_LINE_MAX else ""))
    return out[-_STACK_FRAMES:]


def _last_lock() -> dict | None:
    try:
        from src.kernel.db_lock_metrics import last_hold_snapshot
        return last_hold_snapshot()
    except Exception:  # pragma: no cover
        return None


def _inflight() -> int:
    try:
        from src.kernel.db_lock_metrics import snapshot
        return len(snapshot())
    except Exception:  # pragma: no cover
        return 0


def _priority(reason: str) -> int:
    return _REASON_PRIORITY.get(str(reason or ""), 0)


def emit_exit(reason: str, exc: BaseException | None = None,
              *, extra: dict | None = None) -> dict | None:
    """登记一次进程退出（幂等 + reason 优先级）。

    返回本次落地的记录；重复 reason 或更低优先级返回 ``None``。
    """
    global _CURRENT_EXIT
    reason = str(reason or "unknown")
    with _LOCK:
        prior = _CURRENT_EXIT
        if prior is not None and _priority(reason) <= _priority(prior.get("exit_reason", "")):
            return None
        if reason in _EMITTED_REASONS:
            return None
        _EMITTED_REASONS.add(reason)
        rec = {
            "service_exit": True,
            "service": _SERVICE,
            "boot_id": _BOOT_ID,
            "pid": os.getpid(),
            "exit_reason": reason,
            "uptime_s": round(time.time() - _STARTED_AT, 3),
            "last_request": last_request(),
            "last_lock": _last_lock(),
            "inflight_lock_holders": _inflight(),
        }
        if prior is not None:
            rec["previous_exit_reason"] = prior.get("exit_reason")
        if exc is not None:
            rec["exc_type"] = type(exc).__name__
            rec["exc_repr"] = _truncate(repr(exc))
            rec["exc_stack"] = _stack_summary(exc)
        if extra:
            rec.update(extra)
        _CURRENT_EXIT = rec
    _log_exit(rec, update=prior is not None)
    _inc_metric("exit")
    return rec


def _log_exit(rec: dict, *, update: bool) -> None:
    from src.kernel.config import log

    label = "service_exit_update" if update else "service_exit"
    lr = rec.get("last_request") or {}
    ll = rec.get("last_lock") or {}
    msg = (
        f"{label}: boot_id={rec['boot_id']} pid={rec['pid']} "
        f"exit_reason={rec['exit_reason']} uptime={rec['uptime_s']}s "
        f"last_request={lr.get('method', '-')} {lr.get('path', '-')} "
        f"status={lr.get('status', '-')} "
        f"last_lock={ll.get('owner', '-')} held={ll.get('held_s', '-')}s "
        f"owner_kind={ll.get('owner_kind', '-')} inflight={rec['inflight_lock_holders']}"
    )
    if rec.get("exc_type"):
        msg += f" exc_type={rec['exc_type']} exc_repr={rec.get('exc_repr', '')}"
        stack = rec.get("exc_stack") or []
        if stack:
            msg += "\n" + "\n".join(stack)
    extra = {k: v for k, v in rec.items() if k != "service_exit"}
    try:
        if rec["exit_reason"] in ("uncaught_exception",) or _priority(rec["exit_reason"]) >= 30:
            log.error(msg, extra=extra)
        else:
            log.warning(msg, extra=extra)
    except Exception:  # pragma: no cover - 退出日志失败不得影响退出
        pass


def current_exit() -> dict | None:
    """最近一次落地的退出记录（测试/调试用）。"""
    return dict(_CURRENT_EXIT) if _CURRENT_EXIT else None


def _signal_handler(signum, frame):  # pragma: no cover - 真实信号路径
    name = "sigterm" if signum == getattr(signal, "SIGTERM", None) else (
        "sigint" if signum == getattr(signal, "SIGINT", None) else f"sig{signum}")
    emit_exit(f"signal:{name}")
    prev = _PREV_HANDLERS.get(signum)
    if callable(prev) and prev is not _signal_handler:
        try:
            prev(signum, frame)
        except Exception:
            pass


def _excepthook(exc_type, exc, tb):  # pragma: no cover - 真实未捕获异常
    try:
        emit_exit("uncaught_exception", exc)
    finally:
        prev = _PREV_EXCEPTHOOK
        if callable(prev):
            try:
                prev(exc_type, exc, tb)
            except Exception:
                pass
        else:
            sys.__excepthook__(exc_type, exc, tb)


def install_lifecycle(service: str = "grape") -> bool:
    """注册三路退出钩子（幂等；非主线程信号注册失败只降级，不抛）。

    返回是否首次安装。调用方应在进程启动早期调用一次。
    """
    global _SERVICE, _HOOKS_INSTALLED, _PREV_EXCEPTHOOK
    _SERVICE = str(service or "grape")
    with _LOCK:
        if _HOOKS_INSTALLED:
            return False
        _HOOKS_INSTALLED = True
    atexit.register(lambda: emit_exit("atexit"))
    _PREV_EXCEPTHOOK = sys.excepthook
    sys.excepthook = _excepthook
    try:
        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is None:
                continue
            try:
                _PREV_HANDLERS[sig] = signal.getsignal(sig)
                signal.signal(sig, _signal_handler)
            except (ValueError, OSError):
                # 非主线程 / 嵌入环境：signal 注册不可用，lifespan/atexit 仍兜底
                continue
    except Exception:  # pragma: no cover
        pass
    record_start("start")
    return True


def _reset_for_tests() -> None:  # pragma: no cover - 仅测试使用
    global _EMITTED_REASONS, _CURRENT_EXIT, _LAST_REQUEST, _HOOKS_INSTALLED, _PREV_EXCEPTHOOK
    with _LOCK:
        _EMITTED_REASONS = set()
        _CURRENT_EXIT = None
        _LAST_REQUEST = None
        _HOOKS_INSTALLED = False
        _PREV_EXCEPTHOOK = None