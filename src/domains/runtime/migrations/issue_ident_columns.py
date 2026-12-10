from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import List, Tuple

from src.kernel.config import log

MIGRATION_VERSION = "202611172020"
MIGRATION_NAME = "issue3055-issue-ident-schema"

ISSUE_TABLE = "issue"
CHAT_TABLE = "chat_conversations"
ISSUE_COLS: Tuple[str, ...] = ("issue_number", "parent_issue_number")
CHAT_COLS: Tuple[str, ...] = ("issue_number",)
UNIQUE_INDEX = "idx_tasks_repo_issue"
UNIQUE_COLS: Tuple[str, ...] = ("repo_key", "issue_number")
#: 选 VARCHAR(191) 而非 TEXT：两列都在索引内，TEXT 无前缀长度不能直接做索引键
#: （MODIFY 报 1170），191 也是 utf8mb4 下不带前缀长度的安全上限。
VARCHAR_LEN = 191
MYSQL_INT_TYPES = ("int", "bigint", "smallint", "tinyint", "mediumint")
MYSQL_TEXT_TYPES = ("text", "tinytext", "mediumtext", "longtext")


@dataclass
class IdentSchemaReport:

    backend: str = ""
    rewritten: int = 0
    widened: List[str] = field(default_factory=list)
    index: str = "skipped"

    def as_dict(self) -> dict:
        return {
            "backend": self.backend,
            "rewritten": self.rewritten,
            "widened": list(self.widened),
            "index": self.index,
        }


def _db_setup():
    from src.api import db_setup

    return db_setup


class IssueIdentColumnsMigration:

    def __init__(self, conn=None):
        self._conn = conn

    def run(self) -> dict:
        ds = _db_setup()
        conn = self._conn if self._conn is not None else ds.db
        if conn is None:
            raise RuntimeError(
                "[Issue #3055] db 未初始化，无法收敛 issue ident 键空间"
                "（不盖章，下次启动重试）")
        backend = self._backend()
        report = IdentSchemaReport(backend=backend)
        with (ds.db_lock if conn is ds.db else nullcontext()):
            cursor = conn.cursor()
            self._assert_runtime_owner(cursor)
            if backend == "sqlite":
                self._log_sqlite_affinity_contract()
                report.rewritten = self._rewrite_zero_rows(conn)
                report.index = self._ensure_unique_index(conn, backend)
                conn.commit()
                self._postcheck(conn, report)
            else:
                report.widened = self._widen_columns(cursor)
                conn.commit()
                report.rewritten = self._rewrite_zero_rows(conn)
                report.index = self._ensure_unique_index(conn, backend)
                conn.commit()
                self._postcheck(conn, report)
        log.info(
            f"[Issue #3055 {MIGRATION_VERSION}] backend={report.backend} "
            f"widened={report.widened} zero_rows→pr:<id>={report.rewritten} "
            f"{UNIQUE_INDEX}={report.index} 后验通过")
        return report.as_dict()

    @staticmethod
    def _backend() -> str:
        from src.kernel.mysql_compat import get_db_backend

        return get_db_backend()

    def _assert_runtime_owner(self, cursor) -> None:
        ds = _db_setup()
        for tbl in (ISSUE_TABLE, CHAT_TABLE):
            present = ds._table_present(cursor, tbl)
            if not present:
                raise ds._NonOwnerObject(
                    f"[Issue #3055] {tbl} 不在本库（非 owner 域），"
                    f"ident 列宽度/键空间收敛由 runtime 库执行")
            if not ds._is_base_table(cursor, tbl):
                raise ds._NonOwnerObject(
                    f"[Issue #3055] {tbl} 在本库是视图（非 owner 域），"
                    f"ident 列宽度/键空间收敛由 runtime 库执行")

    @staticmethod
    def _log_sqlite_affinity_contract() -> None:
        log.info(
            "[Issue #3055] SQLite: 列类型保持 INTEGER 亲和（有意契约：#995/#2072 "
            "数字编号读侧恒 int，非数字 ident 由动态类型原样存 text → 无截断），"
            "本迁移只收敛 0 号占位行与 (repo_key, issue_number) 唯一索引")

    @staticmethod
    def pr_ident(row_id) -> str:
        return f"pr_{row_id}"

    def _normalize_pr_prefix(self, conn) -> int:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT id, issue_number FROM {ISSUE_TABLE} WHERE issue_number LIKE 'pr:%'")
        rows = cursor.fetchall()
        fixed = 0
        for row_id, value in rows:
            if str(value or "") == self.pr_ident(row_id):
                continue
            cursor.execute(
                f"UPDATE {ISSUE_TABLE} SET issue_number = ? WHERE id = ?",
                (self.pr_ident(row_id), row_id))
            fixed += 1
        if fixed:
            conn.commit()
            log.info(f"[Issue #3055] issue 表 {fixed} 行 pr:<id> 归一为 pr_<id>")
        return fixed

    def _rewrite_zero_rows(self, conn) -> int:
        self._normalize_pr_prefix(conn)
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT id, issue_number FROM {ISSUE_TABLE} WHERE issue_number = '0'")
        rows = cursor.fetchall()
        # 审计：0 号行在迁移前可能是「INT 列把真实 ident 截断成 0」的根因数据。
        # 唯一索引 (repo_key, issue_number) 要求同仓 0 号行互不相同，**不改名建不起
        # 索引**（1062 被历史 log.warning 吞掉 → 索引静默缺失），所以保留改写，
        # 但把受影响的 id 全量留痕 + 给出回溯 SQL，供人工确认根因后还原。
        if rows:
            ids = [str(r[0]) for r in rows]
            log.warning(json.dumps({
                "event": "issue_zero_rows_rewritten",
                "count": len(ids),
                "ids": ids[:200],
                "ids_truncated": len(ids) > 200,
                "restore_sql": "UPDATE issue SET issue_number=0 WHERE id IN (<上面的 id>)",
                "reason": "unique index (repo_key, issue_number) requires distinct 0-rows",
            }, ensure_ascii=False))
        rewritten = 0
        for row in rows:
            row_id, value = row[0], row[1]
            if value is not None and str(value).startswith(("pr_", "pr:")):
                continue
            cursor.execute(
                f"UPDATE {ISSUE_TABLE} SET issue_number = ? WHERE id = ?",
                (self.pr_ident(row_id), row_id))
            rewritten += 1
        if rewritten:
            conn.commit()
            log.info(f"[Issue #3055] issue 表 {rewritten} 行 issue_number=0 → pr_<主键 id>")
        return rewritten

    def _widen_columns(self, cursor) -> List[str]:
        widened: List[str] = []
        for tbl, cols in ((ISSUE_TABLE, ISSUE_COLS), (CHAT_TABLE, CHAT_COLS)):
            resolved = self._resolve_mysql_table(cursor, tbl)
            schema, table, qual = resolved
            for col in cols:
                try:
                    if self._widen_column(cursor, schema, table, qual, col):
                        widened.append(f"{table}.{col}")
                except Exception as e:  # noqa: BLE001
                    # 1071 = 单索引字节上限：只有当该列所在唯一索引真的装不下时才腾字节。
                    # 单库拓扑里 SHA 参与的是 (191) 前缀键、合计仍在 3072B 内，不必重建表。
                    if "1071" not in str(e) or table != ISSUE_TABLE:
                        raise
                    if not self._narrow_sha_member_to_make_room(cursor, schema, table, qual):
                        raise
                    if self._widen_column(cursor, schema, table, qual, col):
                        widened.append(f"{table}.{col}（收窄 release_candidate_sha 后）")
        return widened

    def _narrow_sha_member_to_make_room(self, cursor, schema, table, qual) -> bool:
        cursor.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME='release_candidate_sha'",
            (schema, table))
        row = cursor.fetchone()
        if not row or not row[0] or int(row[0]) <= 64:
            return False
        cursor.execute(
            f"SELECT COUNT(*) FROM {qual} WHERE CHAR_LENGTH(release_candidate_sha) > 64")
        too_long = (cursor.fetchone() or [0])[0]
        if too_long:
            log.warning(
                f"[Issue #3055] {table}.release_candidate_sha 有 {too_long} 行超过 64 字符，"
                f"不收窄（保持 {row[0]}）；parent_issue_number 会因索引容量无法放宽")
            return False
        cursor.execute(
            f"ALTER TABLE {qual} MODIFY `release_candidate_sha` VARCHAR(64) "
            f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT '', "
            f"ALGORITHM=COPY, LOCK=SHARED")
        log.info(
            f"[Issue #3055] MySQL: {table}.release_candidate_sha VARCHAR({row[0]}) → 64 "
            f"（为 uq_issue_release_bind 腾出索引字节，存量数据均已 ≤64）")
        return True

    @staticmethod
    def _current_db(cursor) -> str:
        cursor.execute("SELECT DATABASE()")
        row = cursor.fetchone()
        return (row[0] if row else "") or ""

    @classmethod
    def _resolve_mysql_table(cls, cursor, table: str) -> Tuple[str, str, str]:
        ds = _db_setup()
        base = ds._mysql_view_base_table(cursor, table)
        if base:
            base_schema, base_table = base
            schema = base_schema or cls._current_db(cursor)
            qual = f"`{base_schema}`.`{base_table}`" if base_schema else f"`{base_table}`"
            log.warning(
                f"[Issue #3055] MySQL: '{table}' 是视图 → 落到基表 {qual} 执行 DDL"
                f"（对视图名 ALTER/CREATE INDEX 报 1347）")
            return schema, base_table, qual
        return cls._current_db(cursor), table, f"`{table}`"

    @staticmethod
    def _default_clause(default) -> str:
        value = ("" if default is None else str(default)).strip()
        if not value or value.upper() == "NULL" or "(" in value:
            return ""
        return " DEFAULT '" + value.replace("'", "''") + "'"

    def _widen_column(self, cursor, schema, table, qual, col) -> bool:
        cursor.execute(
            "SELECT IS_NULLABLE, COLUMN_DEFAULT FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s "
            "AND DATA_TYPE IN ('int','bigint','smallint','tinyint','mediumint')",
            (schema, table, col))
        row = cursor.fetchone()
        if not row:
            return False
        suffix = " NOT NULL" if (row[0] or "").upper() == "NO" else ""
        suffix += self._default_clause(row[1] if len(row) > 1 else None)
        # 为什么不能写 ALGORITHM=INPLACE, LOCK=NONE（评审建议过一次，实测不可行）：
        # 期间允许并发读、写要等」这件事摆在字面上，避免运维误以为是瞬时 DDL。
        cursor.execute(
            f"ALTER TABLE {qual} MODIFY `{col}` VARCHAR({VARCHAR_LEN}){suffix}, "
            f"ALGORITHM=COPY, LOCK=SHARED")
        log.info(f"[Issue #3055] MySQL: {table}.{col} INT → VARCHAR({VARCHAR_LEN})")
        return True

    def _ensure_unique_index(self, conn, backend: str) -> str:
        return (self._ensure_unique_index_mysql(conn) if backend != "sqlite"
                else self._ensure_unique_index_sqlite(conn))

    def _ensure_unique_index_sqlite(self, conn) -> str:
        cursor = conn.cursor()
        sql = self._sqlite_index_sql(cursor)
        if sql and "UNIQUE" in sql.upper():
            return "exists"
        cursor.execute(f"DROP INDEX IF EXISTS {UNIQUE_INDEX}")
        try:
            cursor.execute(
                f"CREATE UNIQUE INDEX {UNIQUE_INDEX} ON {ISSUE_TABLE}"
                f"({', '.join(UNIQUE_COLS)})")
        except Exception as e:
            raise RuntimeError(
                f"[Issue #3055] SQLite: 重建 UNIQUE INDEX {UNIQUE_INDEX}"
                f"({', '.join(UNIQUE_COLS)}) 失败（存在重复键，迁移不盖章、"
                f"下次启动重试）: {e}") from e
        return "created"

    def _ensure_unique_index_mysql(self, conn) -> str:
        cursor = conn.cursor()
        schema, table, qual = self._resolve_mysql_table(cursor, ISSUE_TABLE)
        cursor.execute(
            "SELECT NON_UNIQUE FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND INDEX_NAME=%s LIMIT 1",
            (schema, table, UNIQUE_INDEX))
        row = cursor.fetchone()
        if row and int(row[0]) == 0:
            return "exists"
        if row:
            cursor.execute(f"DROP INDEX {UNIQUE_INDEX} ON {qual}")
        specs = []
        for col in UNIQUE_COLS:
            cursor.execute(
                "SELECT DATA_TYPE FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (schema, table, col))
            info = cursor.fetchone()
            data_type = ((info[0] if info else "") or "").lower()
            specs.append(f"`{col}`({VARCHAR_LEN})" if data_type in MYSQL_TEXT_TYPES
                         else f"`{col}`")
        cursor.execute(
            f"CREATE UNIQUE INDEX {UNIQUE_INDEX} ON {qual} ({', '.join(specs)})")
        return "created"

    @staticmethod
    def _sqlite_index_sql(cursor) -> str:
        row = cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (UNIQUE_INDEX,)).fetchone()
        return (row[0] or "") if row else ""

    def _postcheck(self, conn, report: IdentSchemaReport) -> None:
        if report.backend == "sqlite":
            self._postcheck_sqlite(conn)
        else:
            self._postcheck_mysql(conn)

    def _postcheck_sqlite(self, conn) -> None:
        cursor = conn.cursor()
        dups = cursor.execute(
            f"SELECT repo_key, issue_number, COUNT(*) FROM {ISSUE_TABLE} "
            "GROUP BY repo_key, issue_number HAVING COUNT(*) > 1 LIMIT 5").fetchall()
        if dups:
            raise RuntimeError(
                f"[Issue #3055] SQLite 后验失败：issue 表仍有重复键 {dups[:5]}"
                f"（唯一索引语义未生效，不盖章）")
        sql = self._sqlite_index_sql(cursor)
        if not (sql and "UNIQUE" in sql.upper()):
            raise RuntimeError(
                f"[Issue #3055] SQLite 后验失败：{UNIQUE_INDEX} 不是唯一索引或缺失"
                f"（不盖章，下次启动重试）")

    def _postcheck_mysql(self, conn) -> None:
        cursor = conn.cursor()
        for tbl, cols in ((ISSUE_TABLE, ISSUE_COLS), (CHAT_TABLE, CHAT_COLS)):
            schema, table, _ = self._resolve_mysql_table(cursor, tbl)
            for col in cols:
                cursor.execute(
                    "SELECT DATA_TYPE FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                    (schema, table, col))
                row = cursor.fetchone()
                if not row:
                    raise RuntimeError(
                        f"[Issue #3055] MySQL 后验失败：{table}.{col} 不存在（不盖章）")
                data_type = (row[0] or "").lower()
                if data_type in MYSQL_INT_TYPES:
                    raise RuntimeError(
                        f"[Issue #3055] MySQL 后验失败：{table}.{col} 仍为 {data_type}"
                        f"（MODIFY VARCHAR 未生效/无 ALTER 权限，不盖章、下次启动重试）")
        schema, table, _ = self._resolve_mysql_table(cursor, ISSUE_TABLE)
        cursor.execute(
            "SELECT NON_UNIQUE FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND INDEX_NAME=%s LIMIT 1",
            (schema, table, UNIQUE_INDEX))
        row = cursor.fetchone()
        if not row or int(row[0]) != 0:
            raise RuntimeError(
                f"[Issue #3055] MySQL 后验失败：{UNIQUE_INDEX} 在 {table} 上不是唯一"
                f"索引或缺失（不盖章、下次启动重试）")