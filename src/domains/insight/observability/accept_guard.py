"""accept 侧 EMFILE/ENFILE 的计数与日志限流（Issue #6868）。

fd 打满时 asyncio 对每个 accept 失败各打一次异常：master-004 事故期间 2 秒内刷出 1788 条
`socket.accept() out of system resource`，日志量本身压垮排查，且没有计数器让告警有信号可触发。

install_accept_guard(loop) 在安装前的处理器外面包一层：
- 命中 EMFILE/ENFILE（errno 24/23）或消息含 `out of system resource` / `Too many open files`
  → `grape_accept_emfile_total{process}` 计数（每次失败都计，不因限流丢计数），ERROR 日志按
  `GRAPE_ACCEPT_EMFILE_LOG_INTERVAL`（默认 60s）限流一行并携带窗口内 `suppressed` 计数；
- 其余异常原样交回安装前的处理器；安装前没有处理器时交回 `loop.default_exception_handler`，
  否则被替换掉的默认处理器会让所有非 accept 异常静默消失。

分类是纯函数（``is_accept_resource_failure``），handler 可由测试注入时钟。

数值来源（Issue #4921 B2 台账）：DEFAULT_LOG_INTERVAL_SECS 默认 60s 来自 #6868 事故实测（2 秒 1788 条日志），env GRAPE_ACCEPT_EMFILE_LOG_INTERVAL 可覆盖。
"""
import errno
import os
import threading

_LOGGED_ERRNOS = (getattr(errno, "EMFILE", 24), getattr(errno, "ENFILE", 23))
_LOGGED_MESSAGES = ("out of system resource", "too many open files")
DEFAULT_LOG_INTERVAL_SECS = 60

_install_lock = threading.Lock()
_installs = []

_state_lock = threading.Lock()
_last_log_at = 0.0
_suppressed = 0


def install(registry) -> bool:
    """注册 `grape_accept_emfile_total{process}` 计数器（按 registry 幂等）。"""
    with _install_lock:
        if any(item["registry"] is registry for item in _installs):
            return False
        try:
            from prometheus_client import Counter
        except Exception:
            return False
        try:
            counter = Counter(
                "grape_accept_emfile_total",
                "asyncio accept failures caused by fd exhaustion (EMFILE/ENFILE).",
                ["process"], registry=registry)
        except Exception:
            return False
        _installs.append({"registry": registry, "counter": counter})
        return True


def record_accept_emfile() -> None:
    """每个已注册计数器 +1；未安装（无 prometheus_client）时 no-op，绝不抛。"""
    from src.domains.insight.observability.process_memory import process_role
    role = process_role()
    with _install_lock:
        installs = list(_installs)
    for item in installs:
        try:
            item["counter"].labels(process=role).inc()
        except Exception:
            continue


def is_accept_resource_failure(context) -> bool:
    """上下文是否由 fd 耗尽导致的 accept 失败（errno 优先，其次消息文本）。"""
    try:
        exc = (context or {}).get("exception")
    except AttributeError:
        return False
    code = getattr(exc, "errno", None) if exc is not None else None
    if code in _LOGGED_ERRNOS:
        return True
    text = ""
    if exc is not None:
        text = str(exc)
    if not text:
        try:
            text = str((context or {}).get("message") or "")
        except AttributeError:
            text = ""
    lowered = text.lower()
    return any(marker in lowered for marker in _LOGGED_MESSAGES)


def log_interval_secs() -> float:
    """限流窗口（秒）：`GRAPE_ACCEPT_EMFILE_LOG_INTERVAL`，默认 60；0 = 不限流。"""
    raw = (os.environ.get("GRAPE_ACCEPT_EMFILE_LOG_INTERVAL") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_LOG_INTERVAL_SECS
    except ValueError:
        return DEFAULT_LOG_INTERVAL_SECS
    return value if value >= 0 else DEFAULT_LOG_INTERVAL_SECS


def reset_state() -> None:
    """清空限流窗口状态（测试与进程内重新安装时用）。"""
    global _last_log_at, _suppressed
    with _state_lock:
        _last_log_at = 0.0
        _suppressed = 0


def _format_exception_detail(context) -> str:
    exc = (context or {}).get("exception")
    message = str((context or {}).get("message") or "")
    if exc is None:
        return message
    trace = getattr(exc, "__traceback__", None)
    if trace is not None:
        import traceback
        detail = "".join(traceback.format_exception(type(exc), exc, trace)).rstrip()
    else:
        detail = repr(exc)
    if message and message not in detail:
        detail = f"{detail} [context] {message}"
    return detail


def _log_throttled(context) -> None:
    """窗口内只输出一行 ERROR，行内带窗口内被抑制的条数与首条异常。"""
    global _last_log_at, _suppressed
    now = _clock_monotonic()
    with _state_lock:
        window = log_interval_secs()
        if window > 0 and _last_log_at and (now - _last_log_at) < window:
            _suppressed += 1
            return
        suppressed, _suppressed = _suppressed, 0
        _last_log_at = now
    try:
        from src.kernel.config import log
    except Exception:
        return
    detail = _format_exception_detail(context)
    log.error(
        f"[accept-guard] accept() out of fd resource: {detail} "
        f"(suppressed={suppressed} in last {log_interval_secs():.0f}s window; "
        f"raise RLIMIT_NOFILE / drain connections, See Issue #6868)"
    )


def _clock_monotonic() -> float:
    import time
    return time.monotonic()


def make_handler(previous=None):
    """构造 loop 异常处理器：EMFILE 计数 + 限流，其余交回 ``previous``/默认处理器。"""
    def _handler(_loop, context):
        if is_accept_resource_failure(context):
            record_accept_emfile()
            _log_throttled(context)
            return
        if previous is not None:
            previous(_loop, context)
        else:
            _loop.default_exception_handler(context)

    return _handler


def install_accept_guard(loop, previous=None):
    """把限流处理器装到 ``loop``，返回处理器（幂等由调用方按进程一次性负责）。"""
    if previous is None:
        previous = loop.get_exception_handler()
    handler = make_handler(previous)
    loop.set_exception_handler(handler)
    return handler
