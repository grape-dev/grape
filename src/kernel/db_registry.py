from __future__ import annotations
from src.kernel.config import log

import os
import threading
import time
from contextlib import contextmanager
from typing import Any
from urllib.parse import unquote, urlparse

_VALID = ("mgmt", "runtime", "insight")
_lock = threading.RLock()
_local = threading.local()
_conns: dict[str, Any] = {}
_forbidden: set[str] = set()
_retry_after: dict[str, float] = {}
_warned_cross_domains: set[str] = set()
_RETRY_BACKOFF_S = 5.0
_PING_IDLE_SECONDS = float(os.environ.get("DB_PING_IDLE_SECONDS", "30"))
_PING_TIMEOUT_SECONDS = float(os.environ.get("DB_PING_TIMEOUT_SECONDS", "3"))
_PERMANENT_ERRNOS = {
    1044,
    1045,
    1049,
    1142,
    1143,
    1698,
    2005,
}


def _is_permanent_connect_error(exc: BaseException) -> bool:
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and args[0] in _PERMANENT_ERRNOS:
        return True
    msg = str(exc).lower()
    return any(s in msg for s in ("access denied", "unknown database",
                                 "unknown mysql server host", "no such file or directory"))


def _thread_conns() -> dict[str, Any]:
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = {}
        _local.conns = conns
    return conns


def _domain_of(name: str) -> str | None:
    low = (name or "").strip().lower()
    if not low:
        return None
    if low.startswith("grape_dev_"):
        low = low[len("grape_dev_"):]
    if low.startswith("grape_") and low.endswith("_db"):
        low = low[len("grape_"):-len("_db")]
    for d in _VALID:
        if low == d or low.startswith(d + "_") or low.endswith("_" + d):
            return d
    return None


def current_domain() -> str | None:
    for key in ("DEVOPS_DB_NAME", "GRAPE_PROCESS_ROLE"):
        d = _domain_of(os.environ.get(key, ""))
        if d:
            return d
    role = (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower()
    if role in ("server", "single"):
        return "mgmt"
    return None


def lib_enabled() -> bool:
    explicit = os.environ.get("GRAPE_DOMAIN_LIB", "").strip().lower()
    if explicit in ("0", "false", "no", "off"):
        return False
    if explicit in ("1", "true", "yes", "on"):
        return True
    return any(dsn_of(d) for d in ("mgmt", "runtime", "insight"))


ROLE_DOMAIN = {
    "mgmt": "mgmt",
    "event": "runtime",
    "worker": "runtime",
    "insight": "insight",
}


def database_of(domain: str) -> str:
    dsn = dsn_of((domain or "").lower())
    if not dsn:
        return ""
    try:
        return (parse_dsn(dsn).get("database") or "").strip()
    except Exception:
        return ""


def expected_db_name(role: str) -> str:
    domain = ROLE_DOMAIN.get((role or "").strip().lower())
    if not domain:
        return ""
    return database_of(domain)


def describe_connection() -> dict:
    return {
        "host": os.environ.get("DEVOPS_DB_HOST", ""),
        "port": os.environ.get("DEVOPS_DB_PORT", ""),
        "name": os.environ.get("DEVOPS_DB_NAME", ""),
        "domain": current_domain() or "",
        "domain_lib": lib_enabled(),
        "own_dsn": sorted(d for d in ("mgmt", "runtime", "insight")
                          if dsn_of(d) and uses_own_dsn(d)),
    }


def assert_role_database(role: str) -> None:
    expect = expected_db_name(role)
    if not expect:
        return
    actual = os.environ.get("DEVOPS_DB_NAME", "").strip()
    if not actual:
        log.error(f"[db-guard] role={role} 未设置 DEVOPS_DB_NAME，无法确认连的是哪个库 —— 拒绝启动")
        raise SystemExit(5)
    if actual != expect:
        log.error(
            f"[db-guard] role={role} 连错库：DEVOPS_DB_NAME={actual}，应为 {expect}。"
            f" 常见原因：unit 缺少 GRAPE_3DB_ENV drop-in（于是 grape-systemd-run.sh 走了单库分支，"
            f"连回旧的 grape_<domain>_db）。拒绝启动，避免带着错库对外服务。"
        )
        raise SystemExit(5)
    log.info(f"[db-guard] role={role} database={describe_connection()}")

    missing = audit_required_domains()
    if missing:
        log.error(
            f"[db-guard] role={role} 三库拓扑缺少 {', '.join(missing.values())}"
            f"（受影响域：{', '.join(sorted(missing))}）—— 跨域访问会显式失败；"
            f"仓库凭据等数据不会写到非 owner 库"
        )
        if os.environ.get("GRAPE_3DB_STRICT_DSN", "").strip().lower() in ("1", "true", "yes", "on"):
            log.error(f"[db-guard] role={role} 拒绝启动：GRAPE_3DB_STRICT_DSN=1 且 DSNS 不全")
            raise SystemExit(6)


def warn_if_cross_domain_fallback(domain: str) -> None:
    domain = (domain or "").lower()
    if domain not in _VALID or domain == current_domain():
        return
    if dsn_of(domain):
        return
    expected = os.environ.get(f"GRAPE_{domain.upper()}_DB_NAME", "").strip()
    actual = os.environ.get("DEVOPS_DB_NAME", "").strip()
    if not (expected and actual and expected != actual):
        return
    with _lock:
        if domain in _warned_cross_domains:
            return
        _warned_cross_domains.add(domain)
    log.error(
        f"[db-guard] 跨域读 {domain} 缺 GRAPE_DSN_{domain.upper()}，回落到进程库 "
        f"{actual}（owner 库应为 {expected}）：同名 VIEW 列漂移会变成 1054/1146 的 500"
    )


_CRITICAL_SAMPLE_TABLES = ("external_identities",)
_SAMPLE_TABLES_PER_DOMAIN = 3
_warned_residency: set[tuple[str, str]] = set()


def reset_residency_warnings() -> None:
    """清空自检告警去重集合（测试与显式重新自检用）。"""
    with _lock:
        _warned_residency.clear()


def _warn_residency_once(domain: str, subject: str, msg: str) -> None:
    key = (domain, subject)
    with _lock:
        if key in _warned_residency:
            return
        _warned_residency.add(key)
    log.warning(msg)


def _residency_hint(table: str, excluded: set[str]) -> str:
    """缺席表的处置提示：豁免名单内/外两类缺席的运维处置相反。

    豁免名单（`_residency_sample_exclude`）是「外部写入方表」的唯一显式登记；
    不在名单里的缺席，要么本仓迁移缺失，要么是未登记的外部写入方表——
    两个方向都给出，运维按 provenance 取证后择一收口。
    """
    if table in excluded:
        return ("外部写入方表已登记 _residency_sample_exclude（本次缺席属预期，"
                "确认 _provenance 取证仍然成立即可）")
    return ("本仓应有 DDL 而迁移缺失：补对应域的迁移；"
            "若写入方在本仓之外，则取证登记 _residency_sample_exclude")


def warn_domain_table_residency(role: str = "") -> list[str]:
    problems: list[str] = []
    if not lib_enabled():
        return problems
    try:
        from src.kernel import table_ownership
        owners = table_ownership.owner_map()
    except Exception as e:
        msg = f"[db-guard] 域表归属自检失败：无法加载 table_ownership 清单：{e}"
        log.warning(msg)
        problems.append(msg)
        return problems
    for dom in _VALID:
        dsn = dsn_of(dom)
        if not dsn:
            continue
        try:
            db_name = str(parse_dsn(dsn).get("database") or "")
        except Exception as e:
            msg = f"[db-guard] {dom} 域 DSN 解析失败（GRAPE_DSN_{dom.upper()} 配置错误？）：{e}"
            _warn_residency_once(dom, "dsn-parse-error", msg)
            problems.append(msg)
            continue
        tables = sorted(t for t, o in owners.items() if o == dom)
        excluded = table_ownership.residency_sample_excluded()
        sample = [t for t in _CRITICAL_SAMPLE_TABLES if t in tables]
        sample += [t for t in tables if t not in sample and t not in excluded][:_SAMPLE_TABLES_PER_DOMAIN]
        if not sample:
            continue
        try:
            conn = new_connection(dom)
            try:
                cur = conn.cursor()
                for t in sample:
                    cur.execute(
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema=%s AND table_name=%s", (db_name, t))
                    if not cur.fetchone():
                        msg = (f"[db-guard] 域表归属错配：{dom} 域关键表 {t} 不在 "
                               f"DSN 库 {db_name}（GRAPE_DSN_{dom.upper()} 指向的库缺表，"
                               f"按域路由的读写必然 1146）——"
                               f"{_residency_hint(t, excluded)}")
                        _warn_residency_once(dom, t, msg)
                        problems.append(msg)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception as e:
            msg = f"[db-guard] {dom} 域表归属自检连接失败（domain={dom}）：{e}"
            _warn_residency_once(dom, "connect-error", msg)
            problems.append(msg)
    role_dom = ROLE_DOMAIN.get((role or "").strip().lower())
    if role_dom and role_dom != "mgmt" and not dsn_of("mgmt"):
        msg = (f"[db-guard] role={role} 检测到域 DSN（三库拓扑）但缺少 GRAPE_DSN_MGMT："
               f"mgmt 域表（external_identities 等）跨域读将回落本进程库并触发 1146"
               f"——请补 GRAPE_DSN_MGMT（参考 grape-systemd-run.sh 的 GRAPE_3DB_ENV）")
        _warn_residency_once(role_dom, "role-mgmt-dsn", msg)
        problems.append(msg)
    return problems


def dsn_of(domain: str) -> str:
    return os.environ.get(f"GRAPE_DSN_{domain.upper()}", "").strip()


def domain_route(domain: str) -> str:
    domain = (domain or "").strip().lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    has_dsn = bool(dsn_of(domain))
    if has_dsn and lib_enabled():
        return "owner"
    if current_domain() == domain:
        return "process"
    expected = os.environ.get(f"GRAPE_{domain.upper()}_DB_NAME", "").strip()
    actual = os.environ.get("DEVOPS_DB_NAME", "").strip()
    if expected and actual:
        return "process" if expected == actual else "unavailable"
    if not expected:
        return "process"
    return "unavailable"


def parse_dsn(dsn: str) -> dict:
    u = urlparse(dsn)
    if u.scheme not in ("mysql", ""):
        raise ValueError(f"unsupported DSN scheme: {u.scheme}")
    return {
        "host": u.hostname or "127.0.0.1",
        "port": int(u.port or 3306),
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": (u.path or "/").lstrip("/").split("?")[0],
        "charset": "utf8mb4",
    }


_CONN_LEVEL_ERRNOS = frozenset({2002, 2003, 2006, 2013, 2014, 2045, 2055, 4031})


def _is_connection_level_error(exc) -> bool:
    try:
        from pymysql import err as _err
        if isinstance(exc, _err.InterfaceError):
            return True
        if isinstance(exc, _err.OperationalError):
            args = getattr(exc, "args", ())
            code = args[0] if args else None
            if isinstance(code, int) and code in _CONN_LEVEL_ERRNOS:
                return True
    except Exception as _e:
        log.debug(f"classify db error failed: {_e}")
    msg = str(exc).lower()
    return any(m in msg for m in (
        "gone away", "lost connection", "connection lost", "broken pipe", "connection reset",
        "connection aborted", "commands out of sync", "can't connect",
    ))
def _mysql_errno(exc: BaseException) -> int:
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return int(args[0])
    return 0


class _CompatCursor:

    def __init__(self, raw, owner=None):
        self._raw = raw
        self._pycur = None
        if owner is None:
            owner = getattr(getattr(raw, "connection", None), "_compat_owner", None)
        self._owner = owner

    def execute(self, sql: str, params=None):
        from src.kernel.mysql_compat import run_virtual_sql, translate_sql

        if params is not None and not isinstance(params, (tuple, list, dict)):
            params = (params,)
        try:
            if run_virtual_sql(self._raw, sql, params):
                return self
        except Exception as e:
            code = _mysql_errno(e)
            if 1000 <= code <= 2999:
                raise
            log.warning(f"db_registry: virtual sql failed, fallback raw: {sql[:80]!r} ({e})")
        sql2 = translate_sql(sql) or sql
        try:
            if params is None:
                self._raw.execute(sql2)
            else:
                self._raw.execute(sql2, params)
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise
        return self

    def executemany(self, sql: str, seq):
        from src.kernel.mysql_compat import translate_sql

        try:
            self._raw.executemany(translate_sql(sql) or sql, seq)
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise
        return self

    def _mark_owner_dirty(self, exc=None):
        if exc is not None and not _is_connection_level_error(exc):
            return
        owner = self._owner
        if owner is None:
            return
        try:
            owner._pool_dirty = True
        except Exception as _e:
            log.debug(f"mark pooled conn dirty failed: {_e}")

    def fetchall(self):
        try:
            return self._raw.fetchall()
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise

    def fetchone(self):
        try:
            return self._raw.fetchone()
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise

    def fetchmany(self, n=1):
        try:
            return self._raw.fetchmany(n)
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise

    def close(self):
        return self._raw.close()

    def __getattr__(self, item):
        return getattr(self._raw, item)


class _CompatConn:

    def __init__(self, raw):
        self._raw = raw
        try:
            raw._compat_owner = self
        except Exception as _e:
            log.debug(f"tag compat owner failed: {_e}")

    def cursor(self, *a, **kw):
        return _CompatCursor(self._raw.cursor(*a, **kw), owner=self)

    def commit(self):
        try:
            return self._raw.commit()
        except Exception as _e:
            if _is_connection_level_error(_e):
                self._pool_dirty = True
            raise

    def rollback(self):
        try:
            return self._raw.rollback()
        except Exception as _e:
            if _is_connection_level_error(_e):
                self._pool_dirty = True
            raise

    def close(self):
        if _pool_put(self):
            return None
        return self._raw.close()

    def ping(self, *a, **kw):
        return self._raw.ping(*a, **kw)

    def __getattr__(self, item):
        return getattr(self._raw, item)


def _new_conn(domain: str, autocommit: bool = True):
    import pymysql

    from src.kernel.mysql_compat import (_DB_READ_TIMEOUT, _DB_WRITE_TIMEOUT,
                                         _enable_tcp_keepalive)

    cfg = parse_dsn(dsn_of(domain))
    conn = pymysql.connect(autocommit=autocommit, connect_timeout=8,
                           read_timeout=_DB_READ_TIMEOUT,
                           write_timeout=_DB_WRITE_TIMEOUT, **cfg)
    _enable_tcp_keepalive(conn)
    return _CompatConn(conn)


def _bounded_ping(conn, timeout: float) -> None:
    sock = getattr(conn, "_sock", None)
    prev = None
    try:
        if sock is not None:
            prev = sock.gettimeout()
            sock.settimeout(timeout)
        conn.ping(reconnect=True)
    finally:
        if sock is not None and prev is not None:
            try:
                sock.settimeout(prev)
            except Exception as e:
                log.debug(f"db_registry: restore socket timeout failed: {e}")


def _needs_liveness_check(domain: str) -> bool:
    seen = getattr(_local, "alive_at", None)
    if not seen:
        return True
    return (time.time() - seen.get(domain, 0.0)) >= _PING_IDLE_SECONDS


def _mark_alive(domain: str) -> None:
    seen = getattr(_local, "alive_at", None)
    if seen is None:
        seen = {}
        _local.alive_at = seen
    seen[domain] = time.time()


def domain_db(domain: str):
    domain = (domain or "").lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    warn_if_cross_domain_fallback(domain)
    if domain in _forbidden:
        return None
    if _retry_after.get(domain, 0.0) > time.monotonic():
        return None

    conns = _thread_conns()
    if domain in conns:
        if _needs_liveness_check(domain):
            try:
                _bounded_ping(conns[domain], _PING_TIMEOUT_SECONDS)
                _mark_alive(domain)
            except Exception as _e:
                log.debug(f"domain conn {domain} ping failed, reconnecting: {_e}")
                try:
                    conns[domain].close()
                except Exception as _ce:
                    log.debug(f"close dead domain conn {domain} failed: {_ce}")
                conns.pop(domain, None)

    if domain in conns:
        return conns[domain]

    if lib_enabled() and dsn_of(domain):
        try:
            conn = _new_conn(domain)
        except Exception as exc:
            if _is_permanent_connect_error(exc):
                _forbidden.add(domain)
                log.warning(f"domain '{domain}' 连接不可用（配置/鉴权错误，已停用）：{exc}")
            else:
                _retry_after[domain] = time.monotonic() + _RETRY_BACKOFF_S
                log.warning(
                    f"domain '{domain}' 连接暂时失败，{_RETRY_BACKOFF_S:.0f}s 后重试：{exc}")
            return None
        _retry_after.pop(domain, None)
        _mark_alive(domain)
        conns[domain] = conn
        return conn

    if domain == current_domain():
        from src.kernel import session_manager

        return session_manager.db

    return None


def uses_own_dsn(domain: str) -> bool:
    return bool(lib_enabled() and dsn_of(domain) and domain_db(domain) is not None)


class DomainUnavailable(RuntimeError):

    def __init__(self, domain: str, detail: str = ""):
        self.domain = (domain or "").lower()
        self.detail = detail
        super().__init__(
            f"domain '{self.domain}' unavailable: "
            + (detail or f"GRAPE_DSN_{self.domain.upper()} missing")
        )


def route_of(domain: str) -> str:
    d = (domain or "").lower()
    if d not in _VALID:
        raise ValueError(f"unknown domain: {d}")
    if not lib_enabled():
        return "local"
    if d == current_domain():
        return "local"
    if dsn_of(d):
        return "domain"
    raise DomainUnavailable(d, f"GRAPE_DSN_{d.upper()} missing in a three-database topology")


def host_label() -> str:
    try:
        return os.uname().nodename
    except Exception:
        return ""


def conn_facts(domain: str) -> str:
    route, target_db = "unknown", "-"
    try:
        route = route_of(domain)
    except DomainUnavailable:
        route = "unavailable"
    except Exception as _e:
        log.debug(f"route_of({domain!r}) failed while building conn facts: {_e}")
    else:
        if route == "domain":
            target_db = database_of(domain) or "-"
        else:
            target_db = os.environ.get("DEVOPS_DB_NAME", "").strip() or "(process main)"
    return (f"route={route} target_db={target_db} "
            f"pid={os.getpid()} host={host_label() or '-'}")


@contextmanager
def cursor_for(domain: str, write: bool = False, hold_process_lock: bool = True):
    """按 route_of 取游标：域连接（未提交由连接自身 autocommit）或主库（带进程锁）。

    域侧 public 模块一律用这个原语，禁止各自再写 ``uses_own_dsn ? DSN : 主库`` 的回落。

    Issue #4501 M2a：``hold_process_lock=False``（仅限只读）时 local 分支**不进
    ``with db_lock:``** —— DDL 排队期进程内不得有「锁内读热表」的采样链把 DB 排队
    放大成整进程假死：

    - MySQL 后端：主库是 MySQLCompatDB 连接池，每 cursor 独立借还连接，
      锁外读没有共享连接竞争；
    - SQLite 后端：走 ``new_sqlite_connection()`` 一次性独立连接（#4366 先例），
      WAL + busy_timeout 保证跨连接读写安全；
    - 拿不到独立连接（兜底）→ 回退旧带锁路径（fail-safe，绝不因新参数失败）。

    ``write=True`` 恒走带锁路径：写路径锁语义不变，全部既有调用零回归
    （默认 ``hold_process_lock=True``）。
    """
    route = route_of(domain)
    if route == "domain":
        with cursor(domain) as c:
            yield c
        return
    if not write and not hold_process_lock:
        from src.kernel import session_manager as _sm
        if _sm._is_mysql_backend():
            c = _sm.db.cursor()
            try:
                yield c
            finally:
                try:
                    c.close()
                except Exception as _e:
                    log.debug(f"close lock-free cursor failed: {_e}")
            return
        try:
            conn = _sm.new_sqlite_connection()
        except Exception as _e:
            conn = None
            log.debug(f"lock-free sqlite conn unavailable, fallback to locked path: {_e}")
        if conn is not None:
            c = conn.cursor()
            try:
                yield c
            finally:
                for closer, _what in ((c, "cursor"), (conn, "conn")):
                    try:
                        closer.close()
                    except Exception as _e:
                        log.debug(f"close lock-free sqlite {_what} failed: {_e}")
            return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            if write:
                _pdb.commit()
        finally:
            try:
                c.close()
            except Exception as _e:
                log.debug(f"close local cursor failed: {_e}")


_local_pool = threading.local()

_pool_gen = {}


_local_read = threading.local()

_READ_FALLBACK_WARNED: set[str] = set()


def db_lock_held() -> bool:
    try:
        from src.kernel.session_manager import db_lock as _plock
    except Exception as _e:
        log.debug(f"db_lock import for ownership probe failed: {_e}")
        return False
    _raw = getattr(_plock, "_lock", _plock)
    _chk = getattr(_raw, "_is_owned", None)
    try:
        return bool(_chk()) if _chk is not None else False
    except Exception as _e:
        log.debug(f"db_lock ownership probe failed: {_e}")
        return False


def _single_db_topology() -> bool:
    try:
        from src.kernel.mysql_compat import get_db_backend
        return get_db_backend() != "mysql"
    except Exception as _e:
        log.debug(f"db backend probe failed: {_e}")
        return True


def _warn_read_fallback(domain: str, reason: str, *details) -> None:
    if domain in _READ_FALLBACK_WARNED:
        return
    _READ_FALLBACK_WARNED.add(domain)
    log.warning(f"read path falls back to locked cursor: domain={domain} reason={reason} "
                + " ".join(str(x) for x in details))


def _own_read_matches_primary(domain: str) -> bool:
    try:
        route = route_of(domain)
    except Exception as _e:
        _warn_read_fallback(domain, "route_unavailable", _e)
        return False
    if route == "domain":
        return True
    _primary = (os.environ.get("DEVOPS_DB_NAME") or "").strip()
    _dsn_db = database_of(domain)
    if _primary and _dsn_db and _primary == _dsn_db:
        return True
    _warn_read_fallback(domain, "dsn_primary_mismatch",
                        f"dsn_db={_dsn_db or '-'}", f"primary_db={_primary or '-'}")
    return False


def _read_needs_ping(domain: str) -> bool:
    seen = getattr(_local_read, "alive_at", None)
    if not seen:
        return True
    return (time.time() - float(seen.get(domain, 0.0) or 0.0)) >= _PING_IDLE_SECONDS


def _read_mark_alive(domain: str) -> None:
    seen = getattr(_local_read, "alive_at", None)
    if seen is None:
        seen = {}
        _local_read.alive_at = seen
    seen[domain] = time.time()


def _read_conn(domain: str):
    conns = getattr(_local_read, "conns", None)
    if conns is None:
        conns = {}
        _local_read.conns = conns
    conn = conns.get(domain)
    if conn is not None and _read_needs_ping(domain):
        try:
            _bounded_ping(conn, _PING_TIMEOUT_SECONDS)
        except Exception as _e:
            log.debug(f"read conn {domain} ping failed, reconnecting: {_e}")
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"close dead read conn {domain} failed: {_ce}")
            conns.pop(domain, None)
            conn = None
        else:
            _read_mark_alive(domain)
    if conn is None:
        conn = _new_conn(domain, autocommit=True)
        conns[domain] = conn
        _read_mark_alive(domain)
    return conn


@contextmanager
def read_cursor_for(domain: str):
    d = (domain or "").lower()
    if d not in _VALID:
        raise ValueError(f"unknown domain: {d}")
    if (not lib_enabled()) or _single_db_topology() or not dsn_of(d) \
            or not _own_read_matches_primary(d):
        with cursor_for(d) as c:
            yield c
        return
    conn = _read_conn(d)
    c = conn.cursor()
    try:
        yield c
    finally:
        try:
            c.close()
        except Exception as _e:
            log.debug(f"close read cursor of {d} failed: {_e}")


@contextmanager
def transaction_for(domain: str):
    route = route_of(domain)
    if route == "domain":
        with transaction(domain) as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            _pdb.commit()
        except Exception:
            try:
                _pdb.rollback()
            except Exception as _e:
                log.debug(f"local rollback failed: {_e}")
            raise
        finally:
            try:
                c.close()
            except Exception as _e:
                log.debug(f"close local cursor failed: {_e}")


def audit_required_domains(required: "list[str] | None" = None) -> dict:
    if not lib_enabled():
        return {}
    missing = {}
    for d in (required or sorted(_VALID)):
        d = d.lower()
        if d == current_domain():
            continue
        if not dsn_of(d):
            missing[d] = f"GRAPE_DSN_{d.upper()}"
    if missing:
        log.error(
            "three-database topology: missing %s — cross-domain access to %s will fail loudly "
            "(no silent fallback to the process database)",
            ", ".join(missing.values()), ", ".join(sorted(missing)),
        )
    return missing


def new_connection(domain: str, autocommit: bool = True, pooled: bool = True):
    domain = (domain or "").lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    if not (lib_enabled() and dsn_of(domain)):
        raise RuntimeError(f"domain '{domain}' 无自有 DSN")
    key = (domain, bool(autocommit))
    if pooled:
        conn = _pool_take(key)
        if conn is not None:
            return conn
    conn = _new_conn(domain, autocommit=autocommit)
    if not pooled:
        return conn
    try:
        conn._pool_key = key
        conn._pool_tid = threading.get_ident()
        conn._pool_gen = _pool_generation(domain)
    except Exception as _e:
        log.debug(f"tag pooled conn failed (won't be reused): {_e}")
    return conn


def _pool_take(key):
    pool = getattr(_local_pool, "conns", None)
    if pool is None:
        pool = {}
        _local_pool.conns = pool
    conn = pool.pop(key, None)
    if conn is None:
        return None
    if getattr(conn, "_pool_gen", None) != _pool_generation(key[0]):
        log.debug(f"pooled conn {key} predates the last reset, reconnecting")
        _pool_close_raw(conn)
        return None
    idle = time.time() - getattr(conn, "_released_at", 0.0)
    if idle >= _PING_IDLE_SECONDS:
        try:
            _bounded_ping(conn, _PING_TIMEOUT_SECONDS)
        except Exception as _e:
            log.debug(f"pooled conn {key} ping failed, reconnecting: {_e}")
            try:
                conn._raw.close()
            except Exception as _ce:
                log.debug(f"close dead pooled conn failed: {_ce}")
            return None
    return conn


def _pool_put(conn) -> bool:
    key = getattr(conn, "_pool_key", None)
    if key is None:
        return False
    if getattr(conn, "_pool_tid", None) != threading.get_ident():
        log.debug(f"pooled conn {key} released from another thread, closing instead of pooling")
        return False
    if getattr(conn, "_pool_dirty", False):
        log.debug(f"pooled conn {key} failed during use, closing instead of pooling")
        return False
    if not getattr(conn._raw, "open", True):
        log.debug(f"pooled conn {key} already closed underneath, not pooling")
        return False
    pool = getattr(_local_pool, "conns", None)
    if pool is None:
        pool = {}
        _local_pool.conns = pool
    try:
        if not conn._raw.get_autocommit():
            conn._raw.rollback()
    except Exception as _e:
        log.debug(f"rollback before pool release failed: {_e}")
        return False
    try:
        conn._released_at = time.time()
    except Exception as _e:
        log.debug(f"mark pooled conn release time failed: {_e}")
    if getattr(conn, "_pool_gen", None) != _pool_generation(key[0]):
        log.debug(f"pooled conn {key} predates a reset while borrowed, closing instead of pooling")
        return False
    displaced = pool.get(key)
    if displaced is not None and displaced is not conn:
        log.debug(f"displacing live pooled conn {key}, closing it to avoid a leak")
        _pool_close_raw(displaced)
    pool[key] = conn
    return True


def _pool_generation(domain: str) -> int:
    with _lock:
        return _pool_gen.get(domain, 0)


def pool_generation(domain: str) -> int:
    return _pool_generation(domain)


def _pool_bump_generation(domains) -> None:
    with _lock:
        for d in domains:
            _pool_gen[d] = _pool_gen.get(d, 0) + 1


def _pool_drop_domain(domain: str, close: bool = True) -> int:
    pool = getattr(_local_pool, "conns", None)
    if not pool:
        return 0
    dropped = [(k, pool.pop(k)) for k in [k for k in list(pool) if k[0] == domain]]
    if close:
        for _k, _conn in dropped:
            _pool_close_raw(_conn)
    return len(dropped)


def _pool_drop_all(close: bool = True) -> int:
    pool = getattr(_local_pool, "conns", None)
    if not pool:
        return 0
    dropped = list(pool.items())
    pool.clear()
    if close:
        for _k, _conn in dropped:
            _pool_close_raw(_conn)
    return len(dropped)


def _pool_close_raw(conn) -> None:
    try:
        conn._raw.close()
    except Exception as _e:
        log.debug(f"close pooled conn failed: {_e}")


def connection_for(domain: str):
    conn = domain_db(domain)
    if conn is None:
        raise RuntimeError(
            f"domain '{domain}' 连接不可用：需要 GRAPE_DSN_{domain.upper()} + GRAPE_DOMAIN_LIB=1"
        )
    if uses_own_dsn(domain):
        return conn, (lambda name: name)
    from src.kernel import db as _dbmod

    qual = getattr(_dbmod, f"t_{domain}", None)
    if qual is None:
        return conn, (lambda name: name)
    return conn, qual


def domain_lock(domain: str) -> Any:
    with _lock:
        key = f"lock:{domain}"
        if key not in _conns:
            _conns[key] = threading.RLock()
        return _conns[key]


@contextmanager
def transaction(domain: str):
    domain = (domain or "").lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")

    if lib_enabled() and dsn_of(domain):
        conn = _new_conn(domain, autocommit=False)
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
            raise
        finally:
            for _x in (c, conn):
                try:
                    _x.close()
                except Exception as _e:
                    log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
        return

    if domain == current_domain():
        from src.kernel import session_manager

        conn = session_manager.db
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
            raise
        finally:
            try:
                c.close()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
        return

    raise RuntimeError(
        f"domain '{domain}' 事务不可用：需要设置 GRAPE_DSN_{domain.upper()} 且 GRAPE_DOMAIN_LIB=1"
    )


@contextmanager
def cursor(domain: str):
    conn = domain_db(domain)
    if conn is None:
        raise RuntimeError(
            f"domain '{domain}' 连接不可用：需要设置 GRAPE_DSN_{domain.upper()} 且 GRAPE_DOMAIN_LIB=1"
        )
    c = conn.cursor()
    try:
        yield c
    finally:
        try:
            c.close()
        except Exception as _e:
            log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")


def health() -> dict:
    out = {}
    for d in _VALID:
        conn = domain_db(d)
        if conn is None:
            out[d] = {"configured": bool(dsn_of(d)), "ok": False}
            continue
        try:
            c = conn.cursor()
            c.execute("SELECT 1")
            c.fetchone()
            c.close()
            out[d] = {"configured": bool(dsn_of(d)), "ok": True}
        except Exception as exc:
            out[d] = {"configured": bool(dsn_of(d)), "ok": False, "error": str(exc)[:120]}
    missing = audit_required_domains()
    if missing:
        out["_missing_dsns"] = missing
    return out


def reset_domain(domain: str, close: bool = True) -> None:
    dom = (domain or "").lower()
    conns = _thread_conns()
    conn = conns.pop(dom, None)
    if conn is not None and close:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"close domain conn {dom} failed: {_e}")
    _pool_drop_domain(dom, close=close)
    _pool_bump_generation([dom])
    _forbidden.discard(dom)
    _retry_after.pop(dom, None)
    seen = getattr(_local, "alive_at", None)
    if seen is not None:
        seen.pop(dom, None)


def reset(close: bool = True) -> None:
    conns = _thread_conns()
    for _k, _v in list(conns.items()):
        if close:
            try:
                _v.close()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
    conns.clear()
    _pool_drop_all(close=close)
    _pool_bump_generation(list(_VALID))
    seen = getattr(_local, "alive_at", None)
    if seen is not None:
        seen.clear()
    with _lock:
        _conns.clear()
        _forbidden.clear()
        _retry_after.clear()
