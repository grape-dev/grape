from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

# 包装函数标记：install() 幂等判定依据（重复 install 不会叠包装）
_GUARD_MARKER = "__grape_ws_connection_lost_guard__"

_installed = False
_original: Callable[..., Any] | None = None


def _safe_connection_lost(self, exc: Exception | None) -> None:
    if getattr(self, "recv_messages", None) is not None:
        assert _original is not None
        return _original(self, exc)

    # ---- 未 connection_made 的降级清理（逐项 best-effort，单点失败不扩散） ----
    try:
        self.protocol.receive_eof()
    except Exception:  # pragma: no cover - 协议对象残缺时仅记录
        log.debug("ws guard: receive_eof skipped", exc_info=True)
    try:
        self.set_recv_exc(exc)
    except Exception:  # pragma: no cover
        log.debug("ws guard: set_recv_exc skipped", exc_info=True)
    try:
        self.abort_pings()
    except Exception:  # pragma: no cover
        log.debug("ws guard: abort_pings skipped", exc_info=True)
    try:
        if getattr(self, "keepalive_task", None) is not None:
            self.keepalive_task.cancel()
    except Exception:  # pragma: no cover
        log.debug("ws guard: keepalive cancel skipped", exc_info=True)

    waiter = getattr(self, "connection_lost_waiter", None)
    if waiter is not None and not waiter.done():
        waiter.set_result(None)

    if getattr(self, "paused", False):
        self.paused = False
        try:
            for drained in self.drain_waiters:
                if drained.done():
                    continue
                if exc is None:
                    drained.set_result(None)
                else:
                    drained.set_exception(exc)
        except Exception:  # pragma: no cover
            log.debug("ws guard: drain waiters skipped", exc_info=True)


def install() -> bool:
    global _installed, _original
    if _installed:
        return _original is not None
    try:
        from websockets.asyncio.client import ClientConnection
    except Exception:
        _installed = True
        return False

    current = ClientConnection.connection_lost
    if getattr(current, _GUARD_MARKER, False):
        _installed = True
        return True

    _original = current
    guarded = functools.wraps(current)(_safe_connection_lost)
    setattr(guarded, _GUARD_MARKER, True)
    ClientConnection.connection_lost = guarded  # type: ignore[method-assign]
    _installed = True
    return True


def uninstall() -> bool:
    global _installed, _original
    try:
        from websockets.asyncio.client import ClientConnection
    except Exception:
        return False
    if _original is None:
        _installed = False
        return False
    ClientConnection.connection_lost = _original  # type: ignore[method-assign]
    _original = None
    _installed = False
    return True