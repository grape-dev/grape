from src.kernel.config import log

_MYSQL_STRING_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext", "longtext")
_MYSQL_TEXT_TYPES = ("tinytext", "text", "mediumtext", "longtext")


def _mysql_string_adequate(dtype, max_len, target=None) -> bool:
    dtype = (dtype or "").lower()
    if dtype not in _MYSQL_STRING_TYPES:
        return False
    if target is None or not str(target).lower().startswith("varchar"):
        return True
    if dtype in _MYSQL_TEXT_TYPES:
        return True
    try:
        need = int(str(target).split("(", 1)[1].split(")", 1)[0])
    except (IndexError, ValueError):
        need = 36
    return int(max_len or 0) >= need


def _is_string_decl(decl: str) -> bool:
    d = (decl or "").strip().upper()
    return d == "TEXT" or "CHAR" in d or "CLOB" in d


def _mysql_table_type(c, table: str):
    c.execute(
        "SELECT TABLE_TYPE FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
    row = c.fetchone()
    if not row:
        return None
    return str(row[0] or "").upper() or None


def _mysql_column_meta(c, table: str, col: str, base_table_only: bool = False):
    if base_table_only:
        c.execute(
            "SELECT c.IS_NULLABLE, c.DATA_TYPE, c.CHARACTER_MAXIMUM_LENGTH, c.COLUMN_DEFAULT "
            "FROM information_schema.columns c "
            "JOIN information_schema.tables t "
            "  ON t.TABLE_SCHEMA=c.TABLE_SCHEMA AND t.TABLE_NAME=c.TABLE_NAME "
            "WHERE c.TABLE_SCHEMA=DATABASE() AND c.TABLE_NAME=%s "
            "  AND c.COLUMN_NAME=%s AND t.TABLE_TYPE='BASE TABLE'",
            (table, col))
    else:
        c.execute(
            "SELECT IS_NULLABLE, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, COLUMN_DEFAULT "
            "FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
            (table, col))
    return c.fetchone()


class UuidPkMigration:

    def __init__(self, pk_table: str, sqlite_create_sql: str = None,
                 sqlite_copy_sql: str = None,
                 uid_widen_cols: tuple = (), all_uid_cols: tuple = (),
                 sqlite_uid_pk_cols: tuple = (),
                 sentinel_rewrite_cols: tuple = (),
                 sqlite_text_affinity_cols: tuple = (),
                 mysql_col_types: tuple = (),
                 destructive_ddl_hook=None):
        self.pk_table = pk_table
        self.sqlite_create_sql = sqlite_create_sql
        self.sqlite_copy_sql = sqlite_copy_sql
        self.uid_widen_cols = tuple(uid_widen_cols)
        self.all_uid_cols = tuple(all_uid_cols)
        self.sqlite_uid_pk_cols = tuple(sqlite_uid_pk_cols)
        self.sentinel_rewrite_cols = tuple(sentinel_rewrite_cols)
        self.sqlite_text_affinity_cols = tuple(sqlite_text_affinity_cols)
        self.mysql_col_types = tuple(mysql_col_types)
        self.destructive_ddl_hook = destructive_ddl_hook
        if self.sqlite_uid_pk_cols and (self.sentinel_rewrite_cols
                                        or self.sqlite_text_affinity_cols
                                        or self.mysql_col_types):
            raise ValueError(
                f"{self.pk_table}: sqlite_uid_pk_cols（纯引用表 rowid 别名模式）与"
                " 哨兵改写/引用列亲和/MySQL 按列放宽互斥，勿混用")

    @staticmethod
    def _is_mysql() -> bool:
        try:
            from src.kernel.session_manager import _is_mysql_backend
            return _is_mysql_backend()
        except Exception:
            return False

    def run(self, conn=None) -> None:
        from src.kernel.session_manager import db_lock
        with db_lock:
            if conn is None:
                from src.kernel.session_manager import db as conn
            if self._is_mysql():
                self._run_mysql(conn)
            else:
                self._run_sqlite(conn)

    def _dangerous_ddl(self, c, ddl: str) -> None:
        hook = self.destructive_ddl_hook
        if hook is None:
            from src.api.db_setup import _destructive_ddl
            hook = _destructive_ddl
        if not hook(c, ddl, kind_hint="cleanup"):
            raise RuntimeError(
                f"uuid-pk migration: 危险 DDL 被 cleanup 门槛拦下"
                f"（本次不盖章，下次启动重试）: {ddl}")

    def _run_mysql(self, conn) -> None:
        c = conn.cursor()
        explicit = self.mysql_col_types
        id_override = next((tgt for (t, col, tgt) in explicit
                            if t == self.pk_table and col == "id"), None)
        if self.sqlite_uid_pk_cols:
            if _mysql_column_meta(c, self.pk_table, "id") is None:
                return
        if id_override is None:
            c.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='%s'"
                " AND COLUMN_NAME='id' AND DATA_TYPE='varchar'"
                " AND CHARACTER_MAXIMUM_LENGTH>=36" % self.pk_table)
            if not c.fetchone()[0]:
                self._dangerous_ddl(
                    c, f"ALTER TABLE {self.pk_table} MODIFY id VARCHAR(36) NOT NULL")
                log.info(f"uuid-pk migration: {self.pk_table}.id -> VARCHAR(36) (MySQL)")
        if self.uid_widen_cols:
            in_list = ",".join("'%s'" % col for col in self.uid_widen_cols)
            c.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, IS_NULLABLE FROM information_schema.columns "
                f"WHERE TABLE_SCHEMA=DATABASE() AND COLUMN_NAME IN ({in_list})"
                " AND DATA_TYPE IN ('int','bigint','smallint','tinyint','mediumint')")
            targets = c.fetchall()
            if targets:
                try:
                    from src.kernel.session_manager import _db_path, _backup_db
                    bak = _backup_db(_db_path, tag="pre-uuid-uid-widen")
                    log.info(f"uuid-pk migration: pre-widen backup -> {bak}")
                except Exception as e:
                    log.warning(f"uuid-pk migration: pre-widen backup failed (继续迁移): {e}")
            for tbl, col, nullable in targets:
                try:
                    c.execute(f"SELECT COUNT(*) FROM {tbl}")
                    log.info(f"uuid-pk migration pre-check: {tbl}.{col} rows={c.fetchone()[0]}"
                             " (COPY 将阻塞该表写入)")
                except Exception as _e:
                    log.warning(f"uuid-pk migration pre-check: {tbl} count failed: {_e}")
                suffix = " NOT NULL" if nullable == "NO" else ""
                self._dangerous_ddl(
                    c, f"ALTER TABLE {tbl} MODIFY {col} VARCHAR(36){suffix}")
            if targets:
                conn.commit()
                log.info(f"uuid-pk migration: widened {len(targets)} user-id cols -> VARCHAR(36) (MySQL)")
        if explicit:
            self._mysql_widen_explicit(c, conn)
        if self.sentinel_rewrite_cols:
            self._mysql_rewrite_sentinels(c, conn)

    def _mysql_widen_explicit(self, c, conn) -> None:
        altered = 0
        for table, col, target in self.mysql_col_types:
            ttype = _mysql_table_type(c, table)
            if ttype is None:
                continue
            if ttype != "BASE TABLE":
                log.info(f"uuid-pk migration (MySQL): {table} 非基表（跨域视图），"
                         f"跳过 {col} 转换（由 owner 域进程执行）")
                continue
            row = _mysql_column_meta(c, table, col)
            if row is None:
                continue
            nullable, dtype, max_len, default = row
            dtype = (dtype or "").lower()
            if _mysql_string_adequate(dtype, max_len, target):
                continue
            suffix = " NOT NULL" if nullable == "NO" else ""
            if default not in (None, "") and target.lower().startswith("varchar"):
                suffix += f" DEFAULT '{default}'"
            self._dangerous_ddl(c, f"ALTER TABLE {table} MODIFY {col} {target}{suffix}")
            c.execute(
                "SELECT DATA_TYPE, CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (table, col))
            got_row = c.fetchone() or ("", None)
            got = str(got_row[0] or "").lower()
            got_len = got_row[1]
            if not _mysql_string_adequate(got, got_len, target):
                shown = f"{got or '?'}({got_len})" if got_len is not None else (got or "?")
                raise RuntimeError(
                    f"uuid-pk migration: {table}.{col} MODIFY 未生效（仍为 {shown}）"
                    "→ 本次不盖章，下次启动重试（COPY 锁写，需低峰/维护窗口）")
            altered += 1
            log.info(f"uuid-pk migration (MySQL): {table}.{col} {dtype} -> {target}{suffix}")
        if altered:
            conn.commit()
            log.info(f"uuid-pk migration: {altered} explicit column(s) widened (MySQL)")

    def _mysql_rewrite_sentinels(self, c, conn) -> None:
        rewritten = 0
        for table, col in self.sentinel_rewrite_cols:
            if _mysql_table_type(c, table) != "BASE TABLE":
                continue
            if _mysql_column_meta(c, table, col) is None:
                continue
            c.execute(f"SELECT 1 FROM {table} WHERE {col}='0' OR {col} IS NULL LIMIT 1")
            if c.fetchone():
                c.execute(f"UPDATE {table} SET {col}='' WHERE {col}='0' OR {col} IS NULL")
                rewritten += getattr(c, "rowcount", 0) or 0
        if rewritten:
            conn.commit()
            log.info(f"uuid-pk migration: {rewritten} sentinel row(s) rewritten to '' (MySQL)")

    def _run_sqlite(self, conn) -> None:
        c = conn.cursor()
        c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (self.pk_table,))
        row = c.fetchone()
        create_sql = (row[0] or "") if row else ""
        if self.pk_table in create_sql:
            if self.sqlite_uid_pk_cols:
                info = {r[1]: (r[2] or "").lower()
                        for r in c.execute(f"PRAGMA table_info({self.pk_table})").fetchall()}
                if not all(info.get(col) == "text" for col in self.sqlite_uid_pk_cols):
                    if self.sqlite_create_sql is not None or self.sqlite_copy_sql is not None:
                        raise ValueError(f"{self.pk_table}: sqlite_uid_pk_cols 模式仅支持自省，"
                                         "勿声明 DDL/拷贝 SQL（uid pk 列与 id 主键改造互斥）")
                    self._sqlite_rebuild_pk(c, create_sql)
            else:
                if (self.sqlite_text_affinity_cols or self.sentinel_rewrite_cols
                        or self.mysql_col_types):
                    decl = next((r[2] or "" for r in c.execute(
                        f"PRAGMA table_info({self.pk_table})").fetchall() if r[1] == "id"), None)
                    needs_rebuild = decl is not None and not _is_string_decl(decl)
                else:
                    needs_rebuild = "AUTOINCREMENT" in create_sql
                if needs_rebuild:
                    self._sqlite_rebuild_pk(c, create_sql)
        if self.sqlite_text_affinity_cols:
            self._sqlite_normalize_ref_text(c)
        if self.sentinel_rewrite_cols:
            self._sqlite_rewrite_sentinels(c)
        conn.commit()

    def _sqlite_rebuild(self, c, table: str, create_stmt: str, copy_stmt: str,
                        index_sqls, *, backup_tag: str, log_msg: str,
                        drop_old_first: bool = False) -> None:
        try:
            from src.kernel.session_manager import _db_path, _backup_db
            bak = _backup_db(_db_path, tag=backup_tag)
            log.info(f"uuid-pk migration: pre-rebuild backup -> {bak}")
        except Exception as e:
            log.warning(f"uuid-pk migration: pre-rebuild backup failed (继续迁移): {e}")
        old = f"{table}_uuidmig_old"
        if drop_old_first:
            self._dangerous_ddl(c, f"DROP TABLE IF EXISTS {old}")
        self._dangerous_ddl(c, f"ALTER TABLE {table} RENAME TO {old}")
        c.execute(create_stmt)
        c.execute(copy_stmt)
        self._dangerous_ddl(c, f"DROP TABLE {old}")
        for name, isql in index_sqls:
            isql = isql.replace(f'"{old}"', f'"{table}"').replace(f"'{old}'", f"'{table}'")
            try:
                c.execute(isql)
            except Exception:
                try:
                    c.execute(f'DROP INDEX IF EXISTS "{name}"')
                    c.execute(isql)
                except Exception as e:
                    log.warning(f"uuid-pk migration: index rebuild failed on {table}.{name}: {e}")
        log.info(log_msg)

    def _sqlite_rebuild_pk(self, c, create_sql: str) -> None:
        create_stmt = self.sqlite_create_sql
        copy_stmt = self.sqlite_copy_sql
        index_sqls = []
        if create_stmt is None or copy_stmt is None:
            gen_create, gen_copy, index_sqls = self._auto_sqlite_plan(
                c, create_sql, uid_pk_cols=self.sqlite_uid_pk_cols)
            create_stmt = create_stmt or gen_create
            copy_stmt = copy_stmt or gen_copy
        else:
            old = f"{self.pk_table}_uuidmig_old"
            copy_stmt = copy_stmt.replace("__OLD__", old)
        self._sqlite_rebuild(
            c, self.pk_table, create_stmt, copy_stmt, index_sqls,
            backup_tag=f"pre-uuid-{self.pk_table}",
            log_msg=(f"uuid-pk migration: {self.pk_table} rebuilt with TEXT PK, "
                     f"legacy ids stringified (SQLite, "
                     f"{'auto' if self.sqlite_create_sql is None else 'declared'})"))

    def _sqlite_normalize_ref_text(self, c) -> None:
        for table, col in self.sqlite_text_affinity_cols:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols:
                continue
            decl = next((r[2] or "" for r in cols if r[1] == col), None)
            if decl is None:
                continue
            decl_u = decl.strip().upper()
            if _is_string_decl(decl_u):
                c.execute(f"SELECT 1 FROM {table} WHERE typeof({col}) != 'text' LIMIT 1")
                if c.fetchone():
                    c.execute(f"UPDATE {table} SET {col} = CAST({col} AS TEXT) "
                              f"WHERE typeof({col}) != 'text'")
                continue
            self._sqlite_rebuild_ref_table(c, table, col, cols)

    def _sqlite_rebuild_ref_table(self, c, table: str, col: str, cols) -> None:
        import re as _re
        row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone()
        ddl = (row[0] or "") if row else ""
        if not ddl:
            return
        _qmarks = chr(96) + chr(34) + chr(92) + "["
        _pat = "([" + _qmarks + "]?" + col + "[" + _qmarks + "]?\\s+)INTEGER\\b"
        new_create, _n = _re.subn(_pat, lambda m: m.group(1) + "TEXT", ddl, count=1)
        if _n != 1:
            raise ValueError(f"{table}: DDL 中未找到 {col} INTEGER 列声明，重建中止")
        _names = ", ".join(r[1] for r in cols)
        _sel = ", ".join(f"CAST({col} AS TEXT)" if r[1] == col else r[1] for r in cols)
        old = f"{table}_uuidmig_old"
        copy_stmt = f"INSERT INTO {table} ({_names}) SELECT {_sel} FROM {old}"
        _idx = c.execute("SELECT name, sql FROM sqlite_master "
                         "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                         (table,)).fetchall()
        self._sqlite_rebuild(
            c, table, new_create, copy_stmt, _idx,
            backup_tag=f"pre-uuid-{table}", drop_old_first=True,
            log_msg=(f"uuid-pk migration: {table}.{col} affinity -> TEXT "
                     "(rebuilt, CAST preserved, SQLite)"))

    def _sqlite_rewrite_sentinels(self, c) -> None:
        for table, col in self.sentinel_rewrite_cols:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols or not any(r[1] == col for r in cols):
                continue
            c.execute(f"SELECT 1 FROM {table} "
                      f"WHERE {col}='0' OR {col}=0 OR {col} IS NULL LIMIT 1")
            if c.fetchone():
                c.execute(f"UPDATE {table} SET {col}='' "
                          f"WHERE {col}='0' OR {col}=0 OR {col} IS NULL")

    def _auto_sqlite_plan(self, c, create_sql: str, uid_pk_cols: tuple = ()) -> tuple[str, str, list[str]]:
        import re as _re
        new_create = create_sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT",
                                        "TEXT PRIMARY KEY", 1)
        if new_create == create_sql:
            new_create = _re.sub(r"(\bid\s+)INTEGER(\s+PRIMARY\s+KEY)", r"\1TEXT\2",
                                 create_sql, count=1)
        for col in uid_pk_cols:
            new_create = new_create.replace(f"{col} INTEGER PRIMARY KEY",
                                            f"{col} TEXT PRIMARY KEY", 1)
        if new_create == create_sql:
            raise ValueError(f"{self.pk_table}: DDL 无 INTEGER PRIMARY KEY（AUTOINCREMENT 或 "
                             f"uid pk 列 {uid_pk_cols}），自省改造失败（形态与幂等判定不一致）")
        cast_cols = {"id", *uid_pk_cols}
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({self.pk_table})").fetchall()]
        if not cols:
            raise ValueError(f"{self.pk_table}: PRAGMA table_info 空列清单")
        sel = ", ".join(f"CAST({col} AS TEXT)" if col in cast_cols else col for col in cols)
        copy_sql = (f"INSERT INTO {self.pk_table} ({', '.join(cols)}) "
                    f"SELECT {sel} FROM {self.pk_table}_uuidmig_old")
        index_sqls = c.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=? "
            "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_autoindex%'",
            (self.pk_table,)).fetchall()
        return new_create, copy_sql, index_sqls
