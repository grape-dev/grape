"""纯读游标：三库自有 DSN 下走独立池化连接，不陪跑进程级 db_lock。

合法依据（改前必读）：``src/domains/runtime/engine/service.py`` 的
``_DomainDbProxy.cursor()`` 在 ``db_registry.uses_own_dsn("runtime")`` 为真、
且本进程主库不是 runtime 库时，**每次取独立池化连接**（``new_connection``），
进程级 ``db_lock`` 保护的共享连接在该拓扑下已不存在——纯 SELECT 继续挂锁
只会排队放大（生产实测：一次 Issue 列表请求在锁内扫 7k 行 PR 事件并跑
``cascade.fetch_display_meta``，持锁 2~4.5s，同进程所有路由 p95 被抬到 10s）。

单库 / 测试（SQLite 单连接必须串行）拓扑回落 ``db_lock``，语义完全不变。
写路径不要用本模块：UPDATE/INSERT/事务仍需全局串行。
"""
from __future__ import annotations

import contextlib


def _own_dsn_runtime() -> bool:
    try:
        from src.kernel import db_registry as _dbreg
        return bool(_dbreg.uses_own_dsn("runtime") and _dbreg.current_domain() != "runtime")
    except Exception:
        return False


@contextlib.contextmanager
def runtime_read(proxy):
    """接一个 ``_DomainDbProxy``，产出只读游标。

    自有 DSN：独立连接、零锁（连接用完即关，归还线程本地池）；
    其它拓扑：保持原来的 ``with db_lock`` 串行语义。
    """
    if _own_dsn_runtime():
        c = proxy.cursor()
        try:
            yield c
        finally:
            try:
                c.close()
            except Exception:
                pass
        return
    from src.kernel.session_manager import db_lock
    with db_lock:
        yield proxy.cursor()