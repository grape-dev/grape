"""Issue #7715：events.pr_number 影子列 + (repo_key, pr_number, seq) 索引。

QA/PR 账本查询此前在 payload JSON 上做 ``payload LIKE '%<pr>%'`` 全 payload 串扫。
本迁移为存量库补 ``events.pr_number`` 影子列（应用写入时由同一提取函数填充，旧行
按 payload 回填）并建 ``(repo_key, pr_number, seq)`` 索引，让结构化查询命中索引；
``payload LIKE`` 仅在列缺失或影子列尚未回填时作为回退，Python 侧仍做精确复核。

新装库由 ``src/domains/runtime/schema_ddl.py::_EVENTS_TABLE_DDL`` 直接带列；存量库
（已盖 legacy-stamp）靠本登记式迁移补列/回填/建索引。归属 runtime，非 owner 库
（表/视图）抛 ``_NonOwnerObject``，由 runtime owner 库执行。

不在迁移函数内获取进程级 ``db_lock``：DDL/回填写操作走传入连接（测试可注入临时
连接），独立运维脚本 ``scripts/migrations/012_events_pr_number_ledger.py`` 同样
以独立连接直接执行，不持有应用进程锁。迁移幂等：补列/建索引判存在，回填只更新
``pr_number`` 为空的行。回滚函数 ``rollback_events_pr_number`` 删除索引与列。
"""
from __future__ import annotations

import json

from src.kernel.config import log

VERSION = "202612220001"
NAME = "issue7715-events-pr-number-ledger"
TABLE = "events"
COLUMN = "pr_number"
COLUMN_DDL = "VARCHAR(32) DEFAULT ''"
INDEX_NAME = "idx_events_repo_pr_seq"
INDEX_SQLITE = (
    "CREATE INDEX IF NOT EXISTS idx_events_repo_pr_seq "
    "ON events(repo_key, pr_number, seq)")
INDEX_MYSQL = (
    "CREATE INDEX idx_events_repo_pr_seq "
    "ON events(repo_key(191), pr_number, seq)")
_BACKFILL_FILTER = (
    "COALESCE(pr_number,'')='' AND ("
    "payload LIKE '%pr_number%' OR payload LIKE '%pull_request%' "
    "OR payload LIKE '%merge_request%' OR payload LIKE '%object_attributes%')"
)


def event_pr_number_from_payload(payload) -> str:
    """事件 payload 的 PR 号（与 QA 账本读取口径同一实现）。

    顶层 ``pr_number`` 优先；兼容 PR/MR webhook 的嵌套对象
    (``pull_request.number/iid`` / ``merge_request.number/iid`` /
    ``object_attributes.iid/number``)。返回去除空白与前导 ``#`` 后的字符串。
    """
    if not isinstance(payload, dict):
        return ""
    direct = str(payload.get("pr_number") or "").strip().lstrip("#")
    if direct:
        return direct
    for _key in ("pull_request", "merge_request"):
        pr_obj = payload.get(_key)
        if isinstance(pr_obj, dict):
            for _f in ("number", "iid"):
                _v = str(pr_obj.get(_f) or "").strip().lstrip("#")
                if _v:
                    return _v
    obj_attrs = payload.get("object_attributes")
    if isinstance(obj_attrs, dict):
        for _f in ("iid", "number"):
            _v = str(obj_attrs.get(_f) or "").strip().lstrip("#")
            if _v:
                return _v
    return ""


def _db_setup():
    from src.api import db_setup
    return db_setup


def _is_mysql() -> bool:
    from src.api.db_setup import _mysql_backend
    return bool(_mysql_backend())


def _index_present(c, table: str = TABLE, index_name: str = INDEX_NAME) -> bool:
    try:
        if _is_mysql():
            row = c.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
                (table, index_name)).fetchone()
            return bool(row)
        return any(r[1] == index_name
                   for r in c.execute(f"PRAGMA index_list('{table}')").fetchall())
    except Exception:
        return False


def _assert_owner_base_table(c) -> None:
    ds = _db_setup()
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），pr_number 影子列由 runtime 库补齐")


def _backfill_pr_numbers(conn, c, batch: int = 500) -> int:
    """按 payload 回填 pr_number 为空的存量行（分批提交，幂等）。"""
    updated = 0
    last_seq = 0
    while True:
        rows = c.execute(
            f"SELECT seq, payload FROM {TABLE} WHERE seq>? AND {_BACKFILL_FILTER} "
            "ORDER BY seq ASC LIMIT ?",
            (last_seq, batch)).fetchall() or []
        if not rows:
            break
        for row in rows:
            last_seq = int(row[0] or 0)
            try:
                payload = json.loads(row[1] or "{}")
            except Exception:
                payload = {}
            pr = event_pr_number_from_payload(payload)
            if not pr:
                continue
            c.execute(
                f"UPDATE {TABLE} SET {COLUMN}=? WHERE seq=? "
                f"AND COALESCE({COLUMN},'')=''", (pr, last_seq))
            updated += int(c.rowcount or 0)
        conn.commit()
    return updated


def ensure_events_pr_number_column(conn=None) -> dict:
    """幂等补列、建索引并按 payload 回填存量 PR 号。失败即抛错不盖章。"""
    from src.domains.runtime.schema_probe import invalidate_schema_cache

    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    cs = ds._uc_has_column(c, TABLE, COLUMN) if hasattr(ds, "_uc_has_column") else False
    if not cs:
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True,
                          raise_on_guard=True)
        conn.commit()
        invalidate_schema_cache(f"{VERSION} add {TABLE}.{COLUMN}")
    if not _index_present(c):
        try:
            c.execute(INDEX_MYSQL if _is_mysql() else INDEX_SQLITE)
            conn.commit()
        except Exception as e:  # noqa: BLE001 - 并发建索引 1061/已存在视为建成
            msg = str(e)
            if not ("1061" in msg or "already exists" in msg.lower()):
                conn.rollback()
                raise
    invalidate_schema_cache(f"{VERSION} index {INDEX_NAME}")
    c = conn.cursor()
    updated = _backfill_pr_numbers(conn, c)
    log.info(
        f"{VERSION} events.pr_number 影子列/索引就位，回填 {updated} 行")
    return {"updated": updated, "index": INDEX_NAME}


def verify_events_pr_number_column(conn=None) -> None:
    """后置校验：列与 (repo_key, pr_number, seq) 索引都在位才盖章。"""
    from src.domains.runtime.schema_probe import invalidate_schema_cache

    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    cols = {r[1] for r in (c.execute(f"PRAGMA table_info({TABLE})").fetchall() or [])}
    if COLUMN not in cols:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE}.{COLUMN} 缺失（不盖章，下次启动重试）")
    if not _index_present(c):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：索引 {INDEX_NAME} 缺失（不盖章，下次启动重试）")
    invalidate_schema_cache(f"{VERSION} post_check")
    log.info(f"{VERSION} post_check 通过：{TABLE}.{COLUMN} + {INDEX_NAME} 在位")


def rollback_events_pr_number(conn=None) -> dict:
    """回滚：删除 (repo_key, pr_number, seq) 索引与 pr_number 影子列（幂等）。"""
    from src.domains.runtime.schema_probe import invalidate_schema_cache

    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    dropped_index = False
    if _index_present(c):
        c.execute(f"DROP INDEX {INDEX_NAME}" if not _is_mysql()
                  else f"ALTER TABLE {TABLE} DROP INDEX {INDEX_NAME}")
        conn.commit()
        dropped_index = True
    cols = {r[1] for r in (c.execute(f"PRAGMA table_info({TABLE})").fetchall() or [])}
    dropped_column = False
    if COLUMN in cols:
        c.execute(f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}")
        conn.commit()
        dropped_column = True
    invalidate_schema_cache(f"{VERSION} rollback")
    return {"dropped_index": dropped_index, "dropped_column": dropped_column}


MIGRATION = {
    "version": VERSION,
    "name": NAME,
    "kind": "safe",
    "fn": ensure_events_pr_number_column,
    "domains": ("runtime",),
    "post_check": verify_events_pr_number_column,
}
