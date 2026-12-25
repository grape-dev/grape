
from __future__ import annotations

import os
import sqlite3
import threading
from typing import Any
from src.domains.authz.dsn import mysql_connect_kwargs
from src.domains.authz.schema import (
    DDL_STATEMENTS,
    INDEX_STATEMENTS,
    MYSQL_DROP_DENIED_ERRNO,
    MYSQL_DROP_UNKNOWN_TABLE_ERRNO,
    MYSQL_DUPLICATE_COLUMN_ERRNO,
    MYSQL_INDEX_DUPLICATE_ERRNO,
)

_lock = threading.RLock()
_conn: Any = None
_dialect = "sqlite"

SCHEMA_VERSION = "202612080001"
LEGACY_DENY_RULE_TABLE = "grape_t_auth_deny_rule"

def _connect_timeout_seconds() -> int | None:
    raw = os.environ.get("GRAPE_AUTHZ_DB_CONNECT_TIMEOUT_SECONDS",
                         os.environ.get("GRAPE_AUTHZ_DB_CONNECT_TIMEOUT", "")).strip()
    if not raw:
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return None


AUTHZ_DB_CONNECT_TIMEOUT_SECONDS = _connect_timeout_seconds()


def target() -> str:
    explicit = (os.environ.get("GRAPE_AUTHZ_DSN", "").strip()
                or os.environ.get("GRAPE_AUTHZ_DB", "").strip())
    if explicit:
        return explicit
    from src.kernel import db_registry

    if db_registry.lib_enabled():
        mgmt_dsn = db_registry.dsn_of("mgmt")
        if mgmt_dsn:
            return mgmt_dsn
        from src.kernel.config import log

        message = ("authz db target unresolved: lib 三库拓扑已启用但 GRAPE_DSN_MGMT 未配置，"
                   "禁止回落本地 sqlite 写影子库")
        log.error(message)
        raise RuntimeError(message)
    return "grape_authz.sqlite"


def _split_sql(script: str) -> list[str]:
    out: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        buf.append(line)
        if s.endswith(";"):
            out.append("\n".join(buf).rstrip(";").strip())
            buf = []
    if buf:
        out.append("\n".join(buf).strip())
    return [s for s in out if s]


class _Cursor:

    def __init__(self, raw: Any, dialect: str):
        self._raw = raw
        self._dialect = dialect

    def execute(self, sql: str, params: tuple = ()):
        if self._dialect == "mysql":
            
            self._raw.execute(sql.replace("%", "%%").replace("?", "%s"), params or ())
        else:
            self._raw.execute(sql, params or ())
        return self

    def fetchone(self) -> Any:
        return self._raw.fetchone()

    def fetchall(self) -> list:
        return self._raw.fetchall()

    @property
    def rowcount(self) -> int:
        return int(getattr(self._raw, "rowcount", 0) or 0)


class _Conn:

    def __init__(self, target: str):
        self.target = target
        self.dialect = "mysql" if str(target).startswith("mysql://") else "sqlite"
        self._lock = threading.RLock()
        self._raw = None
        self._connect()

    def _connect(self) -> None:
        if self.dialect == "mysql":
            import pymysql

            kwargs = mysql_connect_kwargs(
                self.target, autocommit=False, cursorclass=pymysql.cursors.DictCursor)
            if AUTHZ_DB_CONNECT_TIMEOUT_SECONDS is not None:
                kwargs["connect_timeout"] = AUTHZ_DB_CONNECT_TIMEOUT_SECONDS
            self._raw = pymysql.connect(**kwargs)
        else:
            self._raw = sqlite3.connect(self.target, check_same_thread=False)
            self._raw.row_factory = sqlite3.Row

    def _ensure(self) -> None:
        if self.dialect != "mysql":
            return
        try:
            self._raw.ping(reconnect=True)
        except Exception:  
            self._connect()

    def execute(self, sql: str, params: tuple = ()):
        with self._lock:
            self._ensure()
            return _Cursor(self._raw.cursor(), self.dialect).execute(sql, params)

    def executescript(self, script: str) -> None:
        with self._lock:
            self._ensure()
            for stmt in _split_sql(script):
                self.execute(stmt, ())

    def commit(self) -> None:
        with self._lock:
            self._raw.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._raw.close()
            except Exception:  
                pass
            self._raw = None

    def table_names(self) -> list[str]:
        if self.dialect == "mysql":
            rows = self.execute("SHOW TABLES").fetchall()
            return [list(r.values())[0] for r in rows]
        rows = self.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        return [r["name"] for r in rows]


def _mysql_errno(exc: Exception) -> Any:
    args = getattr(exc, "args", ())
    return args[0] if args else None


def _mysql_ddl(stmt: str) -> str:
    return f"{stmt.strip()}\nENGINE=InnoDB DEFAULT CHARSET=utf8mb4"


def _init_schema(conn: _Conn) -> None:
    for stmt in DDL_STATEMENTS:
        conn.execute(_mysql_ddl(stmt) if conn.dialect == "mysql" else stmt, ())
    for stmt in INDEX_STATEMENTS:
        if conn.dialect == "mysql":
            
            sql = stmt.replace("IF NOT EXISTS ", "")
        else:
            sql = stmt
        try:
            conn.execute(sql, ())
        except Exception as exc:  
            code = _mysql_errno(exc)
            if conn.dialect == "mysql" and code == MYSQL_INDEX_DUPLICATE_ERRNO:
                continue
            if conn.dialect == "sqlite" and "already exists" in str(exc).lower():
                continue
            raise
    conn.commit()


def _drop_deny_rule(conn: _Conn) -> None:
    if LEGACY_DENY_RULE_TABLE not in conn.table_names():
        return
    try:
        conn.execute(f"DROP TABLE IF EXISTS {LEGACY_DENY_RULE_TABLE}")
        conn.commit()
    except Exception as exc:  
        code = _mysql_errno(exc)
        if conn.dialect == "mysql" and code in (
            MYSQL_DROP_UNKNOWN_TABLE_ERRNO,
            MYSQL_DROP_DENIED_ERRNO,
        ):
            from src.kernel.config import log
            log.warning("authz: skip dropping legacy %s: %s", LEGACY_DENY_RULE_TABLE, exc)
            return
        raise


def _add_binding_layer(conn: _Conn) -> None:
    if conn.dialect == "mysql":
        try:
            conn.execute("ALTER TABLE grape_t_auth_binding ADD COLUMN layer VARCHAR(16) NULL")
        except Exception as exc:  
            if _mysql_errno(exc) != MYSQL_DUPLICATE_COLUMN_ERRNO:
                raise
    else:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(grape_t_auth_binding)").fetchall()]
        if "layer" not in cols:
            conn.execute("ALTER TABLE grape_t_auth_binding ADD COLUMN layer TEXT NULL")
    conn.commit()

def _ensure_schema(conn: _Conn) -> None:
    _init_schema(conn)
    _drop_deny_rule(conn)
    _add_binding_layer(conn)


def init(target_override: str | None = None) -> _Conn:
    global _conn, _dialect
    with _lock:
        if _conn is not None:
            return _conn
        _conn = _Conn(target_override or target())
        _dialect = _conn.dialect
        _ensure_schema(_conn)
        return _conn


def conn() -> _Conn:
    if _conn is None:
        return init()
    return _conn


def reset() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def health() -> dict:
    c = conn()
    tables = [t for t in c.table_names() if t.startswith("grape_t_auth_")]
    return {
        "ok": True,
        "service": "authz",
        "dialect": c.dialect,
        "tables": len(tables),
        "schema_version": SCHEMA_VERSION,
        "required_tables": len(DDL_STATEMENTS),
    }