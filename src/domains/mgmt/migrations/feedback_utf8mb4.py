"""user_feedback 表字符集收敛到 utf8mb4（迁移 202612180001，Issue #7518）。

反馈 → Issue 转换链路的中文 title/body 落库为 `?`（0x3F）：Python 侧全链路是
UTF-8（写入参数、中性载荷、JSON 出网均不转码），唯一能把 CJK 逐字符换成 `?`
的边界是 MySQL 服端转码——连接是 utf8mb4，而表/列仍是 latin1 时，服端把不可
表示的字符替换为 0x3F。非文本列（状态、编号等）不含非 ASCII，所以表现为
「只有 title/body 坏、结构字段正常」，不是整库乱码。

表的字符集从**建库默认值**继承，本仓建表不显式声明字符集（见
`src/kernel/mysql_compat.py`，本次已钉住 utf8mb4 于新建表）。历史库若建于
非 utf8mb4 默认之下，`user_feedback` 会一直停在 latin1，新反馈继续被服端替换。
本迁移把存量表转成 utf8mb4，与新建表口径统一。

历史已写成 `?` 的行无法从本表恢复（替换后原文已丢），原文恢复走反馈台账侧
人工处理，不在本单范围。

失败语义：抛错 = 不盖章，下次启动重试；`post_check` 断言表字符集已是 utf8mb4。
SQLite 恒以 UTF-8 存储文本，本迁移在其上是空操作（只做表存在性守卫）。
归属：`user_feedback` 归 mgmt，SQL 住本域 migrations。
"""
from __future__ import annotations

TABLE = "user_feedback"
TARGET_CHARSET = "utf8mb4"
TARGET_COLLATION = "utf8mb4_unicode_ci"


def _columns_charset(c, schema: str, table: str) -> set:
    """表内字符列的字符集集合（MySQL information_schema）。"""
    c.execute(
        "SELECT DISTINCT CHARACTER_SET_NAME FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND CHARACTER_SET_NAME IS NOT NULL",
        (schema, table))
    return {str(r[0]).lower() for r in (c.fetchall() or []) if r and r[0]}


def _current_schema(c) -> str:
    c.execute("SELECT DATABASE()")
    row = c.fetchone()
    return str(row[0] or "") if row else ""


def convert_user_feedback_utf8mb4(conn=None) -> None:
    """幂等把 `user_feedback` 转成 utf8mb4（MySQL；SQLite 空操作）。"""
    from src.api import db_setup as ds
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    if get_db_backend() != "mysql":
        with db_lock:
            if not ds._table_present(conn.cursor(), TABLE):
                raise ds._NonOwnerObject(f"{TABLE} 不在本库，字符集收敛由 mgmt 库执行")
        return
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），字符集收敛由 mgmt 库执行")
        schema = _current_schema(c)
        if _columns_charset(c, schema, TABLE) <= {TARGET_CHARSET}:
            return
        c.execute(
            f"ALTER TABLE `{TABLE}` CONVERT TO CHARACTER SET {TARGET_CHARSET} "
            f"COLLATE {TARGET_COLLATION}")
        conn.commit()


def verify_user_feedback_utf8mb4(conn=None) -> None:
    """后置校验：字符列已全为 utf8mb4 才盖章；否则抛错。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    if get_db_backend() != "mysql":
        return
    if not ds._table_present(conn.cursor(), TABLE):
        raise RuntimeError(f"202612180001 post_check 未收敛：{TABLE} 不存在（不盖章）")
    c = conn.cursor()
    charsets = _columns_charset(c, _current_schema(c), TABLE)
    if not charsets <= {TARGET_CHARSET}:
        raise RuntimeError(
            f"202612180001 post_check 未收敛：{TABLE} 字符列仍为 {sorted(charsets)}")
    log.info(f"202612180001 post_check 通过：{TABLE} 字符集为 {TARGET_CHARSET}")


MIGRATION = {
    "version": "202612180001",
    "name": "issue7518-user-feedback-utf8mb4",
    "kind": "safe",
    "fn": convert_user_feedback_utf8mb4,
    "domains": ("mgmt",),
    "post_check": verify_user_feedback_utf8mb4,
}