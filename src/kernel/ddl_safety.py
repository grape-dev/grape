from __future__ import annotations

import re
from typing import Callable, List, Optional

from src.kernel.config import log


class NonOwnerObject(Exception):
    pass


class MdlWaitTimeout(Exception):
    pass


DDL_MANUAL_REVIEW: List[str] = []

LEGACY_BLOCKED_DDL: List[str] = []


def strip_null_default(ddl: str) -> str:
    return re.sub(r"\s+DEFAULT\s+NULL\s*$", "", (ddl or "").strip(), flags=re.IGNORECASE)


def strip_text_default(ddl: str) -> str:
    d = (ddl or "").strip()
    if not re.search(r"\b(?:TINY|MEDIUM|LONG)?TEXT\b", d, re.IGNORECASE):
        return ddl
    return re.sub(r"\s+DEFAULT\s+.*$", "", d, flags=re.IGNORECASE)


def is_duplicate_column_error(err: Exception) -> bool:
    s = str(err).lower()
    return "1060" in s or "duplicate column" in s


def is_existing_index_error(err: Exception) -> bool:
    s = str(err).lower()
    if "1050" in s or "1061" in s or "duplicate key name" in s:
        return True
    return "already exists" in s and "index" in s


def is_mdl_timeout(err: Exception) -> bool:
    s = str(err).lower()
    if ("lock wait timeout" in s or "1205" in s
            or "metadata lock" in s or "metadata_locks" in s):
        return True
    return "2013" in s and "lost connection" in s and ("timed out" in s or "timeout" in s)


def default_mysql_backend() -> bool:
    try:
        from src.kernel.mysql_compat import get_db_backend
        return get_db_backend() == "mysql"
    except Exception:
        return False


def default_guard(table: str, what: str = "") -> bool:
    try:
        from src.kernel import table_ownership as _own
        owner = _own.foreign_owner(table)
        if owner:
            log.info(f"[DDL_SKIP] {what} `{table}`: owner={owner} current={_own.current_domain()}")
            return True
    except Exception as exc:
        log.warning(f"[DDL_SKIP] ownership guard error on `{table}`: {exc}")
    return False


def default_is_base_table(c, tbl: str) -> bool:
    if not default_mysql_backend():
        return True
    try:
        row = c.execute(
            "SELECT table_type FROM information_schema.tables "
            "WHERE table_schema=DATABASE() AND table_name=?",
            (tbl,),
        ).fetchone()
        if not row:
            return True
        return str(row[0]).upper() == "BASE TABLE"
    except Exception:
        return True


def _fetch_all(cursor, stmt: str, params=None) -> list:
    """执行并取全部行。

    sqlite3 / mysql_compat 的 ``execute`` 返回游标本身，pymysql 返回受影响行数——
    两者都要支持，否则裸 MySQL 游标上 ``execute(...).fetchall()`` 抛 AttributeError
    被上层吞掉，表被误判为「不存在」。
    """
    ret = cursor.execute(stmt) if params is None else cursor.execute(stmt, params)
    owner = ret if hasattr(ret, "fetchall") else cursor
    return list(owner.fetchall() or [])


def table_info_rows(c, table: str) -> list:
    try:
        rows = _fetch_all(c, f"PRAGMA table_info({table})")
        if rows:
            return list(rows)
    except Exception:
        pass
    try:
        return _fetch_all(
            c,
            "SELECT ORDINAL_POSITION-1, COLUMN_NAME, COLUMN_TYPE, "
            "IF(IS_NULLABLE='NO',1,0), COLUMN_DEFAULT, IF(COLUMN_KEY='PRI',1,0) "
            "FROM information_schema.columns WHERE TABLE_SCHEMA=DATABASE() "
            "AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
            (table,),
        ).fetchall() or []
        return list(rows)
    except Exception:
        return []


def table_columns(c, table: str) -> list:
    return [str(r[1]) for r in table_info_rows(c, table)]


_TABLE_IDENT_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def table_columns_probe(c, table: str) -> "tuple[set[str], str]":
    """表的列集合探测（双方言；``(columns, error)``）。

    与 ``table_columns`` 的区别：探测自身失败（驱动/权限/方言异常）返回
    ``error != ""``——调用方必须与「真无列」区分，不得把探不到伪装成缺列
    （Issue #6605 口径：域读路径守卫与 db_setup 的探列先例同语义）。
    ``columns`` 为空集且 ``error == ""`` = 表/列确实不存在（1146 类漂移）。
    """
    if not _TABLE_IDENT_RE.match(str(table or "")):
        return set(), f"illegal table identifier: {table!r}"
    try:
        rows = None
        try:
            rows = c.execute(f"PRAGMA table_info({table})").fetchall()
        except Exception:
            rows = None
        if rows is not None:
            return {str(r[1]) for r in (rows or [])}, ""
        rows = c.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            f"WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='{table}'").fetchall() or []
        return {str(r[0]) for r in rows}, ""
    except Exception as e:
        return set(), str(e)


def table_exists(c, table: str) -> bool:
    return bool(table_info_rows(c, table))


def index_names(c, table: str, *, mysql: Optional[bool] = None) -> set[str]:
    if not _TABLE_IDENT_RE.match(str(table or "")):
        return set()
    _mysql = default_mysql_backend() if mysql is None else mysql
    if _mysql:
        try:
            rows = _fetch_all(
                c,
                "SELECT DISTINCT INDEX_NAME FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                (table,))
            return {str(r[0]) for r in rows if r and r[0]}
        except Exception:
            return set()
    try:
        rows = _fetch_all(c, f"PRAGMA index_list({table})")
        return {str(r[1]) for r in rows if len(r) > 1 and r[1]}
    except Exception:
        return set()


def view_exists(c, view: str, *, mysql: Optional[bool] = None) -> bool:
    if not _TABLE_IDENT_RE.match(str(view or "")):
        return False
    _mysql = default_mysql_backend() if mysql is None else mysql
    if _mysql:
        stmt = ("SELECT 1 FROM information_schema.views "
                "WHERE table_schema=DATABASE() AND table_name=%s")
        params = (view,)
    else:
        stmt = "SELECT 1 FROM sqlite_master WHERE type='view' AND name=?"
        params = (view,)
    try:
        ret = c.execute(stmt, params)
    except Exception:
        return False
    owner = ret if hasattr(ret, "fetchone") else c
    try:
        return owner.fetchone() is not None
    except Exception:
        return False


_DECLARED_DEFAULT_RE = re.compile(r"^\s*([`\"\w]+)\s+\w[\w()]*.*?\bDEFAULT\b", re.I)


def declared_default_columns(ddl: str) -> list:
    """源 DDL 中声明了 DEFAULT 的列名（逐行解析列定义，剥掉行尾 `--` 注释）。"""
    names = []
    for raw in (ddl or "").splitlines():
        line = raw.split("--", 1)[0]
        m = _DECLARED_DEFAULT_RE.match(line)
        if m:
            names.append(m.group(1).strip("`\""))
    return names


def warn_missing_declared_defaults(c, table: str, ddl: str, remediation: str = "",
                                   mysql_backend: Optional[bool] = None) -> list:
    """自检：源 DDL 声明了默认值的 NOT NULL 列，在 MySQL 上 COLUMN_DEFAULT 为 NULL。

    这种漂移让省略该列的 INSERT 在严格模式报 1364，业务侧只看到 500；建表 DDL 是
    `CREATE TABLE IF NOT EXISTS`，表已存在时不会自愈，只有迁移能补。SQLite 默认值随建表
    落库、列上不可能「声明了却丢失」，故只对 MySQL 检查。探测失败（表/列不在本库）不报。

    返回缺失列名（便于调用方/CI 断言）。
    """
    if not (default_mysql_backend() if mysql_backend is None else mysql_backend):
        return []
    rows = table_info_rows(c, table) or []
    if not rows:
        return []
    by_name = {row[1]: row for row in rows}
    missing = [
        col for col in declared_default_columns(ddl)
        if col in by_name and by_name[col][3] and by_name[col][4] is None
    ]
    if missing:
        log.warning(
            "schema self-check: %s 列在 MySQL 上有 NOT NULL 但无默认值（源 DDL 有默认值）：%s"
            " → 省略该列的 INSERT 会 1364；修复：%s",
            table, ",".join(missing), remediation or "执行对应迁移回填默认值")
    return missing


def ensure_column(
    c,
    tbl: str,
    col: str,
    ddl: str,
    *,
    allow_copy: bool = False,
    strict: bool = False,
    force: bool = False,
    raise_on_guard: bool = False,
    guard: Optional[Callable[[str, str], bool]] = None,
    is_base_table: Optional[Callable] = None,
    mysql_backend: Optional[Callable[[], bool]] = None,
    manual_review: Optional[List[str]] = None,
    blocked_ddl: Optional[List[str]] = None,
    non_owner_exc: Optional[type] = None,
    mdl_exc: Optional[type] = None,
    is_mdl_timeout_fn: Optional[Callable] = None,
):
    guard = guard or default_guard
    is_base_table = is_base_table or default_is_base_table
    mysql_backend = mysql_backend or default_mysql_backend
    manual_review = DDL_MANUAL_REVIEW if manual_review is None else manual_review
    blocked_ddl = LEGACY_BLOCKED_DDL if blocked_ddl is None else blocked_ddl
    non_owner_exc = non_owner_exc or NonOwnerObject
    mdl_exc = mdl_exc or MdlWaitTimeout
    is_mdl_timeout_fn = is_mdl_timeout_fn or is_mdl_timeout

    if not force and guard(tbl, "ensure column"):
        if raise_on_guard:
            raise RuntimeError(
                f"_ensure_column({tbl}.{col}) 被域归属守卫跳过（本进程非该表属主），"
                f"raise_on_guard=True 拒绝静默盖章——迁移应在属主域执行或改用 force=True")
        return False
    cols = table_columns(c, tbl)
    if col in cols:
        return
    if not is_base_table(c, tbl):
        raise non_owner_exc(
            f"{tbl}.{col}: 当前库中是视图（非 owner），需 owner 库补列并重建视图后重试")
    base_sql = f"ALTER TABLE {tbl} ADD COLUMN `{col}` {ddl}"
    if not mysql_backend():
        try:
            c.execute(base_sql)
        except Exception as non_mysql_err:
            if is_duplicate_column_error(non_mysql_err):
                return
            raise
        return
    try:
        c.execute(f"{base_sql}, ALGORITHM=INSTANT")
        return
    except Exception as instant_err:
        if is_duplicate_column_error(instant_err):
            return
        if is_mdl_timeout_fn(instant_err):
            blocked_ddl.append(f"{tbl}.{col} ADD COLUMN（MDL 超时）")
            raise mdl_exc(str(instant_err))
        log.warning(f"_ensure_column({tbl}.{col}) ALGORITHM=INSTANT failed: {instant_err}，"
                    f"降级重试 ALGORITHM=INPLACE, LOCK=NONE")
    try:
        c.execute(f"{base_sql}, ALGORITHM=INPLACE, LOCK=NONE")
        return
    except Exception as inplace_err:
        if is_duplicate_column_error(inplace_err):
            return
        if is_mdl_timeout_fn(inplace_err):
            blocked_ddl.append(f"{tbl}.{col} ADD COLUMN（MDL 超时）")
            raise mdl_exc(str(inplace_err))
        ddl_nd = strip_null_default(ddl)
        if ddl_nd != ddl:
            base_nd = f"ALTER TABLE {tbl} ADD COLUMN `{col}` {ddl_nd}"
            for algo_nd in ("ALGORITHM=INSTANT", "ALGORITHM=INPLACE, LOCK=NONE"):
                try:
                    c.execute(f"{base_nd}, {algo_nd}")
                    log.info(f"_ensure_column({tbl}.{col}) 剥离 DEFAULT NULL 后补列成功（{algo_nd}）")
                    return
                except Exception as nd_err:
                    if is_duplicate_column_error(nd_err):
                        return
                    if is_mdl_timeout_fn(nd_err):
                        blocked_ddl.append(f"{tbl}.{col} ADD COLUMN（MDL 超时）")
                        raise mdl_exc(str(nd_err))
                    inplace_err = nd_err
        ddl_td = strip_text_default(ddl)
        if ddl_td != ddl and ddl_td != ddl_nd:
            base_td = f"ALTER TABLE {tbl} ADD COLUMN `{col}` {ddl_td}"
            for algo_td in ("ALGORITHM=INSTANT", "ALGORITHM=INPLACE, LOCK=NONE"):
                try:
                    c.execute(f"{base_td}, {algo_td}")
                    log.info(f"_ensure_column({tbl}.{col}) 剥离 TEXT 默认值后补列成功（{algo_td}）")
                    return
                except Exception as td_err:
                    if is_duplicate_column_error(td_err):
                        return
                    if is_mdl_timeout_fn(td_err):
                        blocked_ddl.append(f"{tbl}.{col} ADD COLUMN（MDL 超时）")
                        raise mdl_exc(str(td_err))
                    inplace_err = td_err
        if allow_copy:
            copy_sql = base_sql.replace(ddl, ddl_td) if ddl_td != ddl else base_sql
            try:
                c.execute(copy_sql)
                log.info(f"_ensure_column({tbl}.{col}) INPLACE 不支持 → 已按默认算法(COPY)补列")
                return
            except Exception as copy_err:
                if is_duplicate_column_error(copy_err):
                    return
                entry = (f"{tbl}.{col}: INSTANT/INPLACE/默认算法(COPY) 均失败 "
                         f"({copy_err})——需人工处理")
                manual_review.append(entry)
                log.error(f"_ensure_column MANUAL REVIEW: {entry}")
                if strict:
                    raise RuntimeError(f"_ensure_column 补列失败（strict）: {entry}")
                return
        entry = (f"{tbl}.{col}: INSTANT 与 INPLACE,LOCK=NONE 均失败 "
                 f"(INPLACE err={inplace_err})——需人工处理，未静默 COPY")
        manual_review.append(entry)
        log.error(f"_ensure_column MANUAL REVIEW: {entry}")
        if strict:
            raise RuntimeError(f"_ensure_column 补列失败（strict）: {entry}")
