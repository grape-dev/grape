"""跨域 owner 连接代理：让「域 A 的代码在域 B 的进程里跑」时仍写/读 owner 库。

背景（三库独立 A1/A3）：拆库后同一段代码可能被非 owner 进程调用——
例如 insight 的可观测性模块被 mgmt 进程的定时器/路由调用。它若继续用
`src.kernel.session_manager.db`（进程本域连接），SQL 就会打到 mgmt 库，
得到 `1146 Table 'grape_stage_mgmt.obs_*' doesn't exist`（被 except 吞成空结果）。

用法（替换函数内的局部 import，语义不变）：

    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")

    c = db.cursor()
    c.execute("SELECT ... FROM <本域表> WHERE ...")

解析规则（与 db_registry.domain_db 一致，线程安全）：
  1) GRAPE_DOMAIN_LIB=1 且设了 GRAPE_DSN_<DOMAIN> → 该域的（线程本地）自有连接，
     方言翻译由 db_registry 的 _CompatConn 负责（? → %s 等）；
  2) 当前进程域 == 目标域（或单库拓扑无 DSN）→ 回落 session_manager.db（零回归）；
  3) 其它 → 同样回落进程库（宁可保持旧行为，也不抛错阻断调用方）。

锁：用于保护「多语句 + commit」这类需要串行化的段落；单条读写不需要它。
连接落到进程主库时（单库/共库、跨域缺 DSN、连接失败回落）与全仓直持
`session_manager.db_lock` 的调用方共用同一对象；只有走该域自有连接时才是
该域独立的进程级 RLock。

锁序契约（全仓权威说明见 `docs/lock-ordering.md`）：唯一顺序是
`session_manager.db_lock → event_lock → 域级 owner_lock`。域连接回落进程库时
返回的锁就是 `db_lock`，与 `owner_lock` 互为替代；已持 `event_lock` / `owner_lock`
不得反向再取 `db_lock`，否则形成 ABBA（2026-11-19 两次全站卡死）。
"""
from __future__ import annotations

import threading
from typing import Any

from src.kernel.db_health import is_sqlite_conn
from src.kernel.db_lock_metrics import TrackedRLock

_VALID = ("mgmt", "runtime", "insight")

_locks: dict[str, "TrackedRLock"] = {}
_locks_guard = threading.Lock()


def _resolve_conn(domain: str) -> Any:
    """该域最终使用的连接（``_OwnerDB`` 与锁选择共用的唯一回落判定）。

    ``db_registry.domain_db`` 在单库/共库拓扑、跨域缺 DSN、DSN 配置但连接失败、
    以及目标域就是当前进程域时都可能返回 None；此时一律回落
    ``session_manager.db``（与旧行为一致，不抛错阻断调用方）。
    """
    from src.kernel import db_registry
    try:
        conn = db_registry.domain_db(domain)
    except Exception:  # noqa: BLE001 - 解析失败一律回落进程库
        conn = None
    if conn is not None:
        return conn
    from src.kernel.session_manager import db as _process_db
    return _process_db


class _OwnerDB:
    """db 兼容壳：cursor()/execute()/commit()/rollback() 转发到 owner 域连接。"""

    __slots__ = ("domain",)

    def __init__(self, domain: str):
        self.domain = domain

    # ---- 连接解析 ----
    def _conn(self) -> Any:
        return _resolve_conn(self.domain)

    def connection_identity(self) -> tuple[int, bool]:
        """该域连接的进程级身份：池代次 + 是否回落进程库。

        按连接失效的缓存（如场景列集合）用它做键。连接是线程本地的（``db_registry``
        每线程各建一条），用连接对象 id 作键会让进程级单槽缓存被不同工作线程交替
        覆盖、每次都判失效重探。这里只取进程级取值：``reset_domain``（断线重连、
        换库/DSN 切换）递增池代次，回落进程库与走自有 DSN 用模式位区分，二者都不
        随线程变化。代理对象本身是 ``_proxies`` 单例，身份始终不变，不能用作键。
        """
        from src.kernel import db_registry
        from src.kernel.session_manager import db as _process_db
        return db_registry.pool_generation(self.domain), self._conn() is _process_db

    # ---- db 接口 ----
    def cursor(self, *args, **kwargs):
        return _RetryCursor(self)

    def execute(self, sql: str, params=None):
        """与 MySQLCompatDB.execute 同语义：返回 cursor（调用方常用 cur.rowcount）。"""
        c = _RetryCursor(self)
        c.execute(sql, params)
        return c

    def commit(self):
        return self._conn().commit()

    def rollback(self):
        try:
            return self._conn().rollback()
        except Exception:  # noqa: BLE001 - 与 session_manager 一样对回滚失败宽容
            return None

    def __getattr__(self, item):  # pragma: no cover - 兜底转发（如 executescript）
        return getattr(self._conn(), item)

    def __repr__(self) -> str:
        return f"<owner_db {self.domain}>"


@is_sqlite_conn.register(_OwnerDB)
def _is_owner_sqlite(conn: _OwnerDB) -> bool:
    return is_sqlite_conn(conn._conn())


def _is_disconnect(exc: BaseException) -> bool:
    """pymysql 断线类异常：InterfaceError(0, '')、OperationalError 2006/2013、ConnectionError。"""
    try:
        import pymysql
    except Exception:  # pragma: no cover - 无 pymysql 时按类型名兜底
        pymysql = None  # type: ignore[assignment]
    if pymysql is not None:
        if isinstance(exc, (pymysql.err.InterfaceError, pymysql.err.OperationalError)):
            code = exc.args[0] if exc.args else None
            if code in (0, 2006, 2013, 2014):
                return True
        if isinstance(exc, pymysql.err.InterfaceError):
            return True
    name = type(exc).__name__
    return name in ("InterfaceError", "ConnectionError", "ConnectionRefusedError",
                    "ConnectionResetError", "BrokenPipeError")


class _RetryCursor:
    """游标包装：遇到「连接已断」类错误时重建该域连接并重试一次。

    为什么需要：域连接是线程本地缓存 + 长连接，MySQL 按 wait_timeout 断开空闲连接后，
    下一次执行必然抛 InterfaceError(0, '')（线上表现：/api/chat/submit 500，
    日志里先出现 "get_meta_value failed: (0, '')"）。domain_db 的空闲 ping 能覆盖大多数
    情况，但「ping 之后、执行之前」断线仍可能发生，这一层保证业务调用不会直接 500。
    """

    __slots__ = ("_proxy", "_cur")

    def __init__(self, proxy: "_OwnerDB"):
        self._proxy = proxy
        self._cur = None

    def _cursor(self):
        if self._cur is None:
            self._cur = self._proxy._conn().cursor()
        return self._cur

    def _reopen(self):
        from src.kernel import db_registry
        db_registry.reset_domain(self._proxy.domain)
        self._cur = None

    def execute(self, sql: str, params=None):
        try:
            c = self._cursor()
            return c.execute(sql) if params is None else c.execute(sql, params)
        except Exception as exc:  # noqa: BLE001 - 仅在断线类错误上重试
            if not _is_disconnect(exc):
                raise
            self._reopen()
            c = self._cursor()
            return c.execute(sql) if params is None else c.execute(sql, params)

    def executemany(self, sql: str, seq):
        try:
            return self._cursor().executemany(sql, seq)
        except Exception as exc:  # noqa: BLE001
            if not _is_disconnect(exc):
                raise
            self._reopen()
            return self._cursor().executemany(sql, seq)

    def __getattr__(self, item):
        return getattr(self._cursor(), item)


class OwnerDomainUnavailable(RuntimeError):
    """目标域没有可用的 owner 连接，且回落进程库会读到错误的库（Issue #4336）。

    调用方必须显式降级（如回退 live 查询 / 标记 available=false），
    不能把静默回落进程库得到的空结果当成真实数据。
    """


def owner_available(domain: str) -> bool:
    """目标域是否可安全读取（owner 连接或同库进程连接）。"""
    from src.kernel import db_registry
    route = db_registry.domain_route(domain)
    if route == "unavailable":
        return False
    if route == "owner":
        try:
            return db_registry.domain_db(domain) is not None
        except Exception:  # noqa: BLE001 - 连接判定失败按不可用处理
            return False
    return True


def require_owner(domain: str) -> _OwnerDB:
    """取域代理，但目标域不可解析时抛 ``OwnerDomainUnavailable``（禁止静默串库）。

    与 ``owner_db`` 的区别：后者保持旧行为（回落进程库，兼容存量调用）；
    本函数给「读侧数据真实性敏感」的路径使用（如 obs_metric_rollup 读）。
    """
    if not owner_available(domain):
        raise OwnerDomainUnavailable(
            f"domain '{domain}' owner DB unavailable: missing GRAPE_DSN_{domain.upper()} "
            f"(or GRAPE_{domain.upper()}_DB_NAME != DEVOPS_DB_NAME / connection failed); "
            f"refusing silent fallback to the process DB")
    return owner_db(domain)


def db_pair_strict(domain: str) -> tuple[_OwnerDB, "TrackedRLock"]:
    """``db_pair`` 的严格版本：目标域不可解析时抛 ``OwnerDomainUnavailable``。"""
    return require_owner(domain), owner_lock(domain)


_proxies: dict[str, _OwnerDB] = {}


def owner_db(domain: str) -> _OwnerDB:
    """取该域的 db 兼容代理（进程内单例）。"""
    dom = (domain or "").strip().lower()
    if dom not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    if dom not in _proxies:
        _proxies[dom] = _OwnerDB(dom)
    return _proxies[dom]


def owner_lock(domain: str) -> "TrackedRLock":
    """该域配套的进程级可重入锁（TrackedRLock：与 RLock 接口一致，额外记录等待/持有）。

    ``name="domain:<dom>"`` 声明域锁族身份（Issue #6711 锁序护栏）：全局 session
    锁与本锁互相嵌套即 ABBA 前置形态，acquire 侧会检测并上报。
    """
    dom = (domain or "").strip().lower()
    if dom not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    with _locks_guard:
        if dom not in _locks:
            _locks[dom] = TrackedRLock(name=f"domain:{dom}")
        return _locks[dom]


def _resolves_to_process_db(domain: str) -> bool:
    """该域的连接是否最终落到进程主库（与 ``_OwnerDB._conn`` 同一解析结果）。

    连接回落进程库的情形都必须与全仓直接持 ``session_manager.db_lock`` 的调用方
    共用同一把锁，否则同一连接上仍有了一对互不互斥的影子锁。
    """
    from src.kernel.session_manager import db as _process_db
    return _resolve_conn(domain) is _process_db


def db_pair(domain: str) -> tuple[_OwnerDB, "TrackedRLock"]:
    """便捷组合：`db, db_lock = db_pair("insight")`。

    锁选择与连接解析同源：连接回落进程库时返回 ``session_manager.db_lock``
    （与直持该锁的调用方互斥），走该域自有连接时返回域级 ``owner_lock``。
    """
    db = owner_db(domain)
    if _resolves_to_process_db(domain):
        from src.kernel.session_manager import db_lock
        return db, db_lock
    return db, owner_lock(domain)


__all__ = ["owner_db", "owner_lock", "db_pair", "require_owner", "db_pair_strict",
           "owner_available", "OwnerDomainUnavailable"]