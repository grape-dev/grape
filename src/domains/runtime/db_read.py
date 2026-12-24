"""纯读游标：三库自有 DSN 下走独立池化连接，不陪跑进程级 db_lock。

合法依据（改前必读）：``src/domains/runtime/engine/service.py`` 的
``_DomainDbProxy.cursor()`` 在 ``db_registry.uses_own_dsn("runtime")`` 为真、
且本进程主库不是 runtime 库时，**每次取独立池化连接**（``new_connection``），
进程级 ``db_lock`` 保护的共享连接在该拓扑下已不存在——纯 SELECT 继续挂锁
只会排队放大（生产实测：一次 Issue 列表请求在锁内扫 7k 行 PR 事件并跑
``cascade.fetch_display_meta``，持锁 2~4.5s，同进程所有路由 p95 被抬到 10s）。

单库 / SQLite 拓扑使用**每线程一条独立连接**：连接不共享进程主连接，同一线程内
多次纯读复用它（避免每句 connect），不同请求线程各用各的连接，WAL 下读写并发，
同样不需要进程级 ``db_lock``。连接经 ``_build_sqlite_db`` 完整初始化并挂
``db_health`` 自愈代理（见 ``_thread_reader_conn``），失效可在线程内自愈。
写路径不要用本模块：UPDATE/INSERT/事务仍需全局串行。
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading

log = logging.getLogger(__name__)

_reader_local = threading.local()


def _close_quietly(cursor_or_conn) -> None:
    """关闭读连接/游标的尽力而为收尾：关闭失败不影响已产出的读结果，只留 trace。"""
    try:
        cursor_or_conn.close()
    except Exception as _e:  # noqa: BLE001 - best-effort close, failure must not mask the read
        log.debug(f"db_read: close failed: {_e}")


def _reader_db_path() -> str:
    """当前应连接的 SQLite 主库路径（建连时按 env 解析）。

    与 ``new_sqlite_connection`` / ``new_readonly_connection`` 同口径：``DEVOPS_DB_PATH``
    优先。不能用 ``session_manager._db_path``——它是备份/迁移用的 import 期快照，
    运行期换库（测试/换数据目录）后会连到旧文件。
    """
    from src.kernel.session_manager import default_db_path
    return os.path.abspath(os.environ.get("DEVOPS_DB_PATH", default_db_path()))


def _thread_reader_conn():
    """当前线程的 SQLite 只读连接（惰性建立、线程内复用；路径变化时重建）。

    连接走 ``_build_sqlite_db``：PRAGMA 与 ``SchemaSQLiteDB`` 包装随连接就位
    （``GRAPE_SCHEMA_MODE=1`` 下裸表名才可解析），并由 ``db_health`` 代理托管——
    WAL/SHM 被 overlayfs 删旧建新替换后旧连接持续 ``disk I/O error``（Issue #3588），
    代理按失效信号重建，线程内长连接不会一坏到底。
    """
    from src.kernel import session_manager as _sm
    from src.kernel.db_health import SelfHealingSQLiteDB

    path = _reader_db_path()
    cached = getattr(_reader_local, "conn", None)
    if cached is not None and getattr(_reader_local, "path", None) == path:
        return cached
    if cached is not None:
        _close_quietly(cached)
    conn = SelfHealingSQLiteDB(lambda: _sm._build_sqlite_db(path), path)
    conn.execute("SELECT 1").fetchone()
    _reader_local.conn = conn
    _reader_local.path = path
    return conn


def _own_dsn_runtime() -> bool:
    """runtime 表是否走该域自有连接（与 ``_DomainDbProxy.cursor`` 同一 ``route_of`` 判定）。

    ``DomainUnavailable``（三库拓扑缺 ``GRAPE_DSN_RUNTIME``）必须上抛，绝不吞成 ``False``：
    吞掉后调用方会误以为拓扑是 local，把「runtime 域不可用」读成进程主库/本地库的行数
    （Issue #3826 根因）。``route_of`` 之外的异常才按 local 兜底。
    """
    from src.kernel import db_registry as _dbreg
    try:
        return _dbreg.route_of("runtime") == "domain"
    except _dbreg.DomainUnavailable:
        raise
    except Exception as _e:  # noqa: BLE001 - probe failure falls back to local topology
        log.debug(f"route_of('runtime') probe failed: {_e}")
        return False


@contextlib.contextmanager
def runtime_read(proxy):
    """接一个 ``_DomainDbProxy``，产出只读游标。

    自有 DSN：独立连接、零锁（连接用完即关，归还线程本地池）；
    单库 SQLite / MySQL：线程内复用独立只读连接，同样不取进程级 db_lock。
    """
    if _own_dsn_runtime():
        c = proxy.cursor()
        try:
            yield c
        finally:
            _close_quietly(c)
        return
    from src.kernel.session_manager import _is_mysql_backend
    if not _is_mysql_backend():
        # SQLite：每线程独立连接，WAL 读者与写者并发，无需进程级 db_lock。
        c = _thread_reader_conn().cursor()
        try:
            yield c
        finally:
            _close_quietly(c)
        return
    # 单库 MySQL（local 路由）：交给 proxy 取主库连接，判定不在这里重复。
    c = proxy.cursor()
    try:
        yield c
    finally:
        _close_quietly(c)


def runtime_read_cursor():
    """runtime 域只读游标：持锁时回落 cursor_for 以保证看到未提交写。"""
    from src.kernel import db_registry
    if db_registry.db_lock_held():
        return db_registry.cursor_for("runtime")
    return db_registry.read_cursor_for("runtime")
