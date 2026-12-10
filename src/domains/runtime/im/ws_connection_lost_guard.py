"""websockets asyncio 连接关闭回调守卫（Issue #6203）。

背景：websockets 15.x 的 ``ClientConnection.connection_lost`` 无条件访问
``self.recv_messages``，而该属性只在 ``connection_made`` 中初始化。代理已连上、
但 TLS/HTTP 升级握手被对端提前断开时，asyncio 会对**尚未 connection_made** 的对象
调用 ``connection_lost``，于是事件循环里冒出一行
``AttributeError: 'ClientConnection' object has no attribute 'recv_messages'``，
连接释放路径被打断（生产 1 小时 12 次）。

本模块提供幂等的 ``install()``：把 ``ClientConnection.connection_lost`` 换成
安全包装——``recv_messages`` 已初始化时原样委托原实现（行为不变），未初始化时
只做最小清理（``set_recv_exc`` + 结算 ``connection_lost_waiter`` + 尽力 abort pings），
不再访问缺失属性。导入失败（如 websockets 12.x 无 ``asyncio.client``）时静默跳过。

依赖声明侧另有配套：``websockets`` 锁定 ``>=12.0,<15``（自动代理是 15.x 才引入的
触发面，见 requirements / pyproject）。
"""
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
    """``ClientConnection.connection_lost`` 的安全实现。

    ``recv_messages`` 存在 → 完全委托原实现；缺失（未走 ``connection_made``）→
    最小清理，保证 ``connection_lost_waiter`` 结算、等待方不悬挂。
    """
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
    """给 ``websockets.asyncio.client.ClientConnection`` 装上关闭回调守卫。

    幂等：重复调用返回 ``True`` 且不叠包装。websockets 版本无该类（12.x）
    或导入失败时返回 ``False`` 且不改动任何东西。
    """
    global _installed, _original
    if _installed:
        return _original is not None
    try:
        from websockets.asyncio.client import ClientConnection
    except Exception:  # 12.x 无 asyncio 实现 / 依赖缺失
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
    """还原原实现（仅供回归用例证明「移除守卫即失败」，生产路径不调用）。"""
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