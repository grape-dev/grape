from __future__ import annotations

import os
import re
from typing import Callable, List, Optional

from src.kernel.config import log


class NonOwnerObject(Exception):
    pass


class MdlWaitTimeout(Exception):
    pass


DDL_MANUAL_REVIEW: List[str] = []

LEGACY_BLOCKED_DDL: List[str] = []


def ddl_mdl_wait_timeout() -> int:
    """迁移 DDL 会话的 MDL 等待上限（秒）：SET SESSION lock_wait_timeout 档位。

    env `GRAPE_DDL_MDL_WAIT_TIMEOUT` 覆盖，默认 30s（Spec 建议 30-60s 档位取下沿），
    夹取 [1, 3600]——超时杀的是迁移语句本身，业务会话不受影响（MDL 等待是插队阻塞，
    上限越长，后续所有共享 MDL 请求排队越久）。
    """
    try:
        val = int(float(os.environ.get("GRAPE_DDL_MDL_WAIT_TIMEOUT", "30")))
    except (TypeError, ValueError):
        val = 30
    return max(1, min(3600, val))


def ddl_long_trx_warn_seconds() -> int:
    """长事务前置探测阈值（秒）：ALTER 前发现超过该时长的活跃事务即告警留证。"""
    try:
        val = int(float(os.environ.get("GRAPE_DDL_LONG_TRX_WARN_SECONDS", "5")))
    except (TypeError, ValueError):
        val = 5
    return max(1, min(3600, val))


def _session_lock_wait_timeout(c, seconds: int) -> int | None:
    """在 ALTER 所在会话压低 lock_wait_timeout；返回旧值（finally 恢复用）。

    必须与 ALTER 同游标/同会话：迁移游标借的是 MySQLCompatDB 连接池的连接，
    `SET SESSION` 只对借出的那条连接生效；旧值必须归还前恢复——池连接会被
    其它业务会话复用，残留的超时值会反向误伤业务（如 30s 即断）。
    读旧值失败 → 整个 SET 跳过（降级为无上限）：prev=None 时 finally 恢复
    必然跳过，仍下发 SET 就等于把收紧档位残留在池连接上——「无法恢复的收紧」
    比降级更糟。SET 失败仅告警降级（迁移可用性优先，不因 SET 失败阻断 ALTER）。
    """
    prev: int | None = None
    try:
        row = c.execute("SELECT @@SESSION.lock_wait_timeout").fetchone()
        prev = int(row[0]) if row and row[0] is not None else None
    except Exception as e:
        log.warning(f"[DDL_MDL] read @@SESSION.lock_wait_timeout failed "
                    f"(skip SET, degrade to unbounded): {e}")
        return None
    if prev is None:
        log.warning("[DDL_MDL] @@SESSION.lock_wait_timeout returned no value "
                    "(skip SET, degrade to unbounded)")
        return None
    if prev <= seconds:
        return None
    try:
        c.execute(f"SET SESSION lock_wait_timeout = {int(seconds)}")
    except Exception as e:
        log.warning(f"[DDL_MDL] SET SESSION lock_wait_timeout={seconds} failed "
                    f"(degrade to unbounded): {e}")
    return prev


def _restore_session_lock_wait_timeout(c, prev: int | None) -> None:
    """把借出的池连接会话变量恢复为原值（best-effort）。"""
    if prev is None:
        return
    try:
        c.execute(f"SET SESSION lock_wait_timeout = {int(prev)}")
    except Exception as e:
        log.debug(f"[DDL_MDL] restore lock_wait_timeout={prev} failed: {e}")


def _probe_long_trx(c, tbl: str) -> None:
    """ALTER 前探测活跃长事务（information_schema.innodb_trx），命中仅告警不阻断。

    为什么只告警：误判（无关长事务/统计延迟）不应自动跳过 DDL（Spec 风险表）；
    留证让人工窗口能对上「谁先持锁」。探测语句失败（无表/无权限/SQLite 方言）
    留 debug 线索后跳过——探测本身不得反向阻塞迁移，但「探测没跑到」必须
    与「无长事务」在日志上可区分。
    """
    try:
        rows = c.execute(
            "SELECT trx_mysql_thread_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) "
            "AS age_s, trx_state, LEFT(COALESCE(trx_query,''), 160) "
            "FROM information_schema.innodb_trx "
            "WHERE TIMESTAMPDIFF(SECOND, trx_started, NOW()) >= %s "
            "ORDER BY age_s DESC LIMIT 5",
            (ddl_long_trx_warn_seconds(),),
        ).fetchall() or []
    except Exception as e:
        log.debug(f"[DDL_MDL] innodb_trx probe skipped before ALTER `{tbl}`: {e}")
        return
    if not rows:
        return
    digest = "; ".join(f"thread={r[0]} age={r[1]}s state={r[2]} query={r[3]}" for r in rows)
    log.warning(f"[DDL_MDL] innodb_trx long transactions active before ALTER `{tbl}` "
                f"(>= {ddl_long_trx_warn_seconds()}s, probe-only): {digest}")


def _note_mdl_skip(tbl: str, col: str, err: Exception, blocked_ddl: list[str]) -> None:
    """MDL 超时统一留痕：blocked_ddl 清单（不盖章，下次启动重试）+ 可检索 ERROR。

    日志串 `skipped: mdl wait timeout` 是 Issue #4501 验收第 1 条的可检索锚点
    （journalctl / grep 用），超时识别仍走既有 is_mdl_timeout（本单不重写）。
    """
    entry = f"{tbl}.{col} ADD COLUMN（MDL 超时）"
    blocked_ddl.append(entry)
    log.error(f"ALTER `{tbl}` ... `{col}` skipped: mdl wait timeout ({err}) — "
              f"不盖章，下次启动重试；请核对人工窗口（DDL_MANUAL_REVIEW/LEGACY_BLOCKED_DDL 汇总）")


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
    """幂等补列：列不存在则 ALTER（INSTANT → INPLACE → 人工清单/COPY）。

    参数语义与 `src.api.db_setup._ensure_column` 完全一致；可注入参数让 db_setup
    保留自己的守卫/清单/异常类，同时域模块可直接用默认实现（无 domains→api 依赖）。

    MySQL 分支在 ALTER 前先做长事务前置探测（仅告警留证），并在同一游标下发会话级
    lock_wait_timeout 上限（finally 恢复池连接原值，只收紧不放宽）；MDL 超时统一走
    `_note_mdl_skip` 留 `skipped: mdl wait timeout` 可检索日志并跳过不盖章。
    """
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
    _probe_long_trx(c, tbl)
    _prev_lwt = _session_lock_wait_timeout(c, ddl_mdl_wait_timeout())
    try:
        _ensure_column_mysql(c, tbl, col, ddl, base_sql, allow_copy, strict,
                             blocked_ddl, manual_review, mdl_exc, is_mdl_timeout_fn)
    finally:
        _restore_session_lock_wait_timeout(c, _prev_lwt)


def _ensure_column_mysql(c, tbl: str, col: str, ddl: str, base_sql: str,
                         allow_copy: bool, strict: bool, blocked_ddl: list[str],
                         manual_review: list[str], mdl_exc: type,
                         is_mdl_timeout_fn: Callable) -> None:
    """MySQL ALTER 阶梯（INSTANT → INPLACE → 剥默认重试 → 人工清单/COPY）。

    由 `ensure_column` 在会话级 lock_wait_timeout 上限与前置探测就位后调用；
    MDL 超时（1205）统一 `_note_mdl_skip` 留痕后上抛 mdl_exc（跳过不盖章）。
    """
    try:
        c.execute(f"{base_sql}, ALGORITHM=INSTANT")
        return
    except Exception as instant_err:
        if is_duplicate_column_error(instant_err):
            return
        if is_mdl_timeout_fn(instant_err):
            _note_mdl_skip(tbl, col, instant_err, blocked_ddl)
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
            _note_mdl_skip(tbl, col, inplace_err, blocked_ddl)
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
                        _note_mdl_skip(tbl, col, nd_err, blocked_ddl)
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
                        _note_mdl_skip(tbl, col, td_err, blocked_ddl)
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
