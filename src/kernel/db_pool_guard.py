import faulthandler
import os
import sys
import threading
import time
import traceback

from src.kernel.config import log

_POOL_MAX_ENV = "DB_POOL_MAX_CONNECTIONS"
_THREAD_ENV = "DB_THREAD_LIMIT"
_DEFAULT_POOL_MAX = 32
_DEFAULT_THREAD_LIMIT = 24
_WATCHDOG_STARTED = False


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _apply_anyio_limiter(limit: int) -> bool:
    try:
        import anyio.to_thread as _anyio_thread
        _anyio_thread.current_default_thread_limiter().total_tokens = limit
        return True
    except Exception:
        return False


def align_threads_and_pool() -> dict:
    pool_max = max(4, _env_int(_POOL_MAX_ENV, _DEFAULT_POOL_MAX))
    want_threads = max(4, _env_int(_THREAD_ENV, _DEFAULT_THREAD_LIMIT))
    effective = min(want_threads, pool_max)
    ok = _apply_anyio_limiter(effective)
    msg = (f"db-pool-guard: anyio 线程上限={effective}"
           f"（期望 {want_threads}{'，已收敛到池上限' if effective != want_threads else ''}）"
           f" 连接池上限={pool_max}"
           f"{'' if ok else '（事件循环未就绪，lifespan 启动时再生效）'}")
    if effective < want_threads:
        log.warning(msg + " —— 线程数超过池上限会饿死事件循环，已按池上限收敛")
    else:
        log.info(msg)
    return {"thread_limit": effective, "pool_max": pool_max, "anyio_applied": ok}


def _install_lifespan_align(app) -> None:
    from contextlib import asynccontextmanager

    orig = app.router.lifespan_context
    limit = min(max(4, _env_int(_THREAD_ENV, _DEFAULT_THREAD_LIMIT)),
                max(4, _env_int(_POOL_MAX_ENV, _DEFAULT_POOL_MAX)))

    @asynccontextmanager
    async def _lifespan(app_):
        if _apply_anyio_limiter(limit):
            log.info(f"db-pool-guard: lifespan 应用 anyio 线程上限={limit}")
        async with orig(app_) as state:
            yield state

    app.router.lifespan_context = _lifespan


class _ReleasePooledConnMiddleware:

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        finally:
            if scope.get("type") == "http":
                try:
                    from src.kernel.mysql_compat import release_all_thread_connections
                    released = release_all_thread_connections()
                    if released:
                        log.debug(f"db-pool-guard: 请求收尾归还 {released} 条被粘住的池连接")
                except Exception:
                    pass


def _watch_loop() -> None:
    from src.kernel.mysql_compat import pool_stats_all

    interval = max(5, _env_int("DB_POOL_WATCH_INTERVAL", 30))
    streak = 0
    last_dump = 0.0
    while True:
        time.sleep(interval)
        try:
            stats = pool_stats_all()
        except Exception:
            continue
        worst = 0.0
        worst_db = ""
        for st in stats:
            mx = st.get("max") or 0
            if mx <= 0:
                continue
            ratio = (st.get("in_use") or 0) / mx
            if ratio > worst:
                worst, worst_db = ratio, st.get("database") or "?"
        if worst >= 0.9:
            streak += 1
            log.warning(
                f"db-pool-guard: 连接池饱和 {worst:.0%}（{worst_db}，"
                f"连续 {streak} 次采样）stats={stats}")
            if streak >= 2 and time.time() - last_dump > 300:
                last_dump = time.time()
                log.error(
                    f"db-pool-guard: 连接池持续饱和 {worst:.0%}（{worst_db}），"
                    f"dump 全线程栈用于定位谁占着连接")
                try:
                    threads = {t.ident: t.name for t in threading.enumerate()}
                    log.error(f"db-pool-guard: 线程清单 {threads}")
                    faulthandler.dump_traceback(file=sys.stderr)
                except Exception:
                    log.error("db-pool-guard: " + traceback.format_exc())
        else:
            streak = 0


def start_watchdog() -> bool:
    global _WATCHDOG_STARTED
    if _WATCHDOG_STARTED:
        return False
    if (os.environ.get("DB_POOL_WATCHDOG", "1").lower() not in ("1", "true", "yes")):
        return False
    t = threading.Thread(target=_watch_loop, name="db-pool-watchdog", daemon=True)
    t.start()
    _WATCHDOG_STARTED = True
    return True


def install_guard(app) -> dict:
    align = align_threads_and_pool()
    try:
        app.add_middleware(_ReleasePooledConnMiddleware)
    except Exception as e:
        log.warning(f"db-pool-guard: 中间件装载失败（{e}）")
    try:
        _install_lifespan_align(app)
    except Exception as e:
        log.warning(f"db-pool-guard: lifespan 对齐装载失败（{e}）")
    align["watchdog"] = start_watchdog()
    return align
