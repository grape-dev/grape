"""authz 域 · 独立库连接与迁移（grape_auth）。

为什么不在 `src/api/db_setup.py` 里登记迁移：
- `db_setup` 管理的是既有共享库（mgmt/runtime/insight）的迁移台账；
- authz 是**第 4 个独立库**，DSN 与台账都与前者不同，塞进共享执行器会跑到错库上。
因此本域自带一份极小的版本化迁移（幂等 + 台账），口径对齐 AGENTS §7：
版本号 12 位、Name 可读、fn 幂等、失败抛出（不盖章、下次重试）。

配置：
- `GRAPE_AUTHZ_DSN=mysql://user:pass@host:3306/grape_auth`（部署）
- `GRAPE_AUTHZ_DB=<path.sqlite>`（本地/测试，默认 `grape_authz.sqlite`）
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from src.domains.authz.schema import (
    DDL_STATEMENTS,
    INDEX_STATEMENTS,
    MIGRATIONS_TABLE,
    MYSQL_INDEX_DUPLICATE_ERRNO,
)

_lock = threading.RLock()
_conn: Any = None
_dialect = "sqlite"

SCHEMA_VERSION = "202612080001"


def target() -> str:
    """连接目标：优先 DSN，其次 sqlite 路径，最后本地默认文件。"""
    return (
        os.environ.get("GRAPE_AUTHZ_DSN", "").strip()
        or os.environ.get("GRAPE_AUTHZ_DB", "").strip()
        or "grape_authz.sqlite"
    )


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
    """sqlite3 / pymysql 的统一子集：execute / fetchone / fetchall。"""

    def __init__(self, raw: Any, dialect: str):
        self._raw = raw
        self._dialect = dialect

    def execute(self, sql: str, params: tuple = ()):
        if self._dialect == "mysql":
            # 业务 SQL 统一 qmark；MySQL 侧换 pyformat，字面 % 需转义
            self._raw.execute(sql.replace("%", "%%").replace("?", "%s"), params or ())
        else:
            self._raw.execute(sql, params or ())
        return self

    def fetchone(self) -> Any:
        return self._raw.fetchone()

    def fetchall(self) -> list:
        return self._raw.fetchall()


class _Conn:
    """单进程单连接 + 锁（与既有域同款取舍；后续接连接池时只换本类）。"""

    def __init__(self, target: str):
        self.target = target
        self.dialect = "mysql" if str(target).startswith("mysql://") else "sqlite"
        self._lock = threading.RLock()
        self._raw = None
        self._connect()

    def _connect(self) -> None:
        if self.dialect == "mysql":
            import pymysql

            u = urlparse(self.target)
            self._raw = pymysql.connect(
                host=u.hostname,
                port=u.port or 3306,
                user=unquote(u.username or ""),
                password=unquote(u.password or ""),
                database=(u.path or "").lstrip("/"),
                charset="utf8mb4",
                autocommit=False,
                connect_timeout=10,
                cursorclass=pymysql.cursors.DictCursor,
            )
        else:
            self._raw = sqlite3.connect(self.target, check_same_thread=False)
            self._raw.row_factory = sqlite3.Row

    def _ensure(self) -> None:
        if self.dialect != "mysql":
            return
        try:
            self._raw.ping(reconnect=True)
        except Exception:  # noqa: BLE001 —— 连接失效就重建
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
            except Exception:  # noqa: BLE001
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


def _mysql_ddl(stmt: str) -> str:
    return f"{stmt.strip()}\nENGINE=InnoDB DEFAULT CHARSET=utf8mb4"


def _init_schema(conn: _Conn) -> None:
    """幂等建表 + 建索引；MySQL 侧重复索引（1061）忽略。"""
    for stmt in DDL_STATEMENTS:
        conn.execute(_mysql_ddl(stmt) if conn.dialect == "mysql" else stmt, ())
    for stmt in INDEX_STATEMENTS:
        if conn.dialect == "mysql":
            # MySQL 不支持 CREATE INDEX IF NOT EXISTS；重复索引按 1061 忽略
            sql = stmt.replace("IF NOT EXISTS ", "")
        else:
            sql = stmt
        try:
            conn.execute(sql, ())
        except Exception as exc:  # noqa: BLE001
            code = (getattr(exc, "args", ()) or [None])[0]
            if conn.dialect == "mysql" and code == MYSQL_INDEX_DUPLICATE_ERRNO:
                continue
            if conn.dialect == "sqlite" and "already exists" in str(exc).lower():
                continue
            raise
    conn.commit()


def _drop_deny_rule(conn: _Conn) -> None:
    """2026-12-07 决策：删除 deny 模型；紧急止损改用主体禁用。"""
    conn.execute("DROP TABLE IF EXISTS grape_t_auth_deny_rule")
    conn.commit()


def _add_binding_layer(conn: _Conn) -> None:
    """给 binding 补 layer（就近覆盖的依据）；MySQL 重复列按 1060 忽略。"""
    if conn.dialect == "mysql":
        try:
            conn.execute("ALTER TABLE grape_t_auth_binding ADD COLUMN layer VARCHAR(16) NULL")
        except Exception as exc:  # noqa: BLE001
            if (getattr(exc, "args", ()) or [None])[0] != 1060:
                raise
    else:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(grape_t_auth_binding)").fetchall()]
        if "layer" not in cols:
            conn.execute("ALTER TABLE grape_t_auth_binding ADD COLUMN layer TEXT NULL")
    conn.commit()

def _migrations() -> list[tuple[str, str, Callable[[_Conn], None]]]:
    return [
        ("202612070001", "authz-init-9-tables", _init_schema),
        ("202612070002", "authz-drop-deny-rule", _drop_deny_rule),
        (SCHEMA_VERSION, "authz-binding-layer", _add_binding_layer),
    ]


def migrate(conn: _Conn) -> list[str]:
    """执行未盖章迁移，返回本次执行的版本号。"""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} ("
        " version VARCHAR(16) NOT NULL, name VARCHAR(128) NOT NULL,"
        " applied_at DOUBLE NOT NULL, PRIMARY KEY (version))"
    )
    applied = {r["version"] for r in conn.execute(f"SELECT version FROM {MIGRATIONS_TABLE}").fetchall()}
    done: list[str] = []
    for version, name, fn in _migrations():
        if version in applied:
            continue
        fn(conn)
        conn.execute(
            f"INSERT INTO {MIGRATIONS_TABLE}(version, name, applied_at) VALUES(?,?,?)",
            (version, name, time.time()),
        )
        conn.commit()
        done.append(version)
    return done


def init(target_override: str | None = None) -> _Conn:
    """幂等初始化；重复调用返回同一连接。"""
    global _conn, _dialect
    with _lock:
        if _conn is not None:
            return _conn
        _conn = _Conn(target_override or target())
        _dialect = _conn.dialect
        migrate(_conn)
        return _conn


def conn() -> _Conn:
    if _conn is None:
        return init()
    return _conn


def reset() -> None:
    """仅测试用：关闭并丢弃当前连接。"""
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