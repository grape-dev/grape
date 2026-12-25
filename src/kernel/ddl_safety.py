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


def table_info_rows(c, table: str) -> list:
    try:
        rows = c.execute(f"PRAGMA table_info({table})").fetchall() or []
        if rows:
            return list(rows)
    except Exception:
        pass
    try:
        rows = c.execute(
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


def table_exists(c, table: str) -> bool:
    return bool(table_info_rows(c, table))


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
