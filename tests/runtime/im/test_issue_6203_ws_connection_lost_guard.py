"""Issue #6203 回归用例：websockets asyncio 连接关闭回调守卫。

覆盖两条路径：
  ① 对象未走 ``connection_made``（无 ``recv_messages``）就被 ``connection_lost``
     ——守卫下不抛异常且 ``connection_lost_waiter`` 结算；移除守卫则必现
     ``AttributeError: 'ClientConnection' object has no attribute 'recv_messages'``。
  ② 代理握手早断（HTTPS_PROXY 指向可达代理，代理回 ``200 Connection established``
     后立即断开）——``websockets.connect`` 只抛连接类异常，事件循环不再记录
     ``connection_lost`` 的 AttributeError。

版本说明：②依赖 websockets 15.x 的「connect() 默认读代理环境变量」行为；
锁 <15 后该路径不存在，用例按 ``skip`` 处理（守卫与锁双保险，①在 13/14/15 均有效）。
12.x 无 ``websockets.asyncio.client`` → 整模块 skip。
"""
from __future__ import annotations

import asyncio
import logging
import socket
import threading
import traceback
import uuid

import pytest

pytest.importorskip("websockets.asyncio.client")

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.protocol import State

from src.domains.runtime.im import ws_connection_lost_guard as guard

_MARKER = "__grape_ws_connection_lost_guard__"


class _FakeProtocol:
    """``ClientConnection.__init__`` 需要的最小协议替身（不会真的走网络）。"""

    def __init__(self) -> None:
        self.logger = logging.getLogger("test.issue6203.fake_protocol")
        self.id = uuid.uuid4()
        self.debug = False
        self.state = State.CONNECTING

    def receive_eof(self) -> None:
        self.state = State.CLOSED


@pytest.fixture(autouse=True)
def _guarded():
    """每条用例前装守卫，结束后保持安装状态（幂等，生产语义一致）。"""
    guard.install()
    yield
    guard.install()


def _new_unconnected() -> ClientConnection:
    conn = ClientConnection(_FakeProtocol(), ping_interval=None)
    assert not hasattr(conn, "recv_messages")  # 仅 connection_made 才初始化
    return conn


@pytest.mark.asyncio
async def test_connection_lost_before_connection_made_is_safe():
    conn = _new_unconnected()

    conn.connection_lost(ConnectionResetError("handshake aborted"))

    assert conn.connection_lost_waiter.done()
    assert isinstance(conn.recv_exc, ConnectionResetError)


@pytest.mark.asyncio
async def test_guard_is_required_for_the_regression():
    """移除守卫后同场景必失败——证明守卫真的拦住了回归，而非用例空跑。"""
    conn = _new_unconnected()
    try:
        guard.uninstall()
        with pytest.raises(AttributeError, match="recv_messages"):
            conn.connection_lost(ConnectionResetError("handshake aborted"))
    finally:
        assert guard.install() is True


@pytest.mark.asyncio
async def test_install_is_idempotent():
    guard.install()
    first = ClientConnection.connection_lost
    assert getattr(first, _MARKER, False)
    assert guard.install() is True
    assert ClientConnection.connection_lost is first


def test_adapter_modules_install_guard_on_import():
    """feishu / dingtalk / slack / wecom / feishu_async 导入即装（覆盖全部入口）。"""
    import src.domains.runtime.im.adapters.dingtalk.channel
    import src.domains.runtime.im.adapters.feishu.channel
    import src.domains.runtime.im.adapters.slack.channel
    import src.domains.runtime.im.adapters.wecom.channel
    import src.domains.runtime.im.feishu_async  # noqa: F401

    assert getattr(ClientConnection.connection_lost, _MARKER, False)


def _proxy_stub(port_holder: list[int], handled: list[int]) -> None:
    """单次代理替身：收 CONNECT → 回 200 established → 立刻断开。"""
    server = socket.socket()
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(10)
        port_holder.append(server.getsockname()[1])
        conn, _ = server.accept()
        try:
            conn.settimeout(5)
            conn.recv(4096)
            handled.append(1)   # 只有真的走了代理才有这行
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        finally:
            conn.close()
    finally:
        server.close()


@pytest.mark.asyncio
async def test_proxy_handshake_abort_leaves_no_asyncio_callback_error(monkeypatch):
    if tuple(int(p) for p in websockets.version.version.split(".")[:2]) < (15, 0):
        pytest.skip("websockets <15 的 connect() 不自动解析代理环境变量")

    ports: list[int] = []
    handled: list[int] = []
    stub = threading.Thread(target=_proxy_stub, args=(ports, handled), daemon=True)
    stub.start()
    while not ports:  # 代理已 bind（线程内 append）
        await asyncio.sleep(0.01)
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{ports[0]}")
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{ports[0]}")

    loop = asyncio.get_running_loop()
    callback_errors: list[dict] = []
    loop.set_exception_handler(lambda _loop, ctx: callback_errors.append(ctx))
    try:
        with pytest.raises(Exception) as excinfo:  # 连接类异常，不限定具体子类
            async with websockets.connect("wss://127.0.0.1:9/im", open_timeout=5):
                pytest.fail("proxy abort should never yield a live connection")
        if not handled:  # NO_PROXY 命中本机 → 本环境无法构造代理路径
            pytest.skip("local proxy bypassed (NO_PROXY), proxy path not exercised")
        assert not isinstance(excinfo.value, AttributeError)
        await asyncio.sleep(0.2)  # 让 connection_lost 回调在事件循环里跑完
        assert not [
            ctx for ctx in callback_errors if _mentions_recv_messages(ctx)
        ], f"asyncio callback error leaked: {callback_errors}"
    finally:
        loop.set_exception_handler(None)


def _mentions_recv_messages(ctx: dict) -> bool:
    exc = ctx.get("exception")
    if exc is None:
        return "recv_messages" in str(ctx.get("message", ""))
    rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return "recv_messages" in rendered