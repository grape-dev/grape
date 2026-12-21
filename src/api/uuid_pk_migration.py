"""D105 主键 UUID 化通用迁移器（幂等 / 启动期一次性 / SQLite+MySQL 双后端）。

调用方只声明「哪张表、哪些引用列、新 DDL/拷贝列」，执行与幂等判定都在本模块内复用，
不在调用点手写双后端分支。

可选能力（默认关闭，仅显式声明时启用）：
- sentinel_rewrite_cols：哨兵列改写 0/'0'/NULL → ''（''=全局/未归属；双后端
  同口径。MySQL 侧禁用 =0 数值比较——TEXT/VARCHAR 列与 0 比较会把非数字串
  强转 0 误匹配，'abc'=0 为 TRUE）；
- sqlite_text_affinity_cols：SQLite 引用列亲和归一为 TEXT——纯 CAST 会被
  INTEGER 亲和在落盘时翻回 integer（202611091000 实锤口径），必须整表重建
  （DDL 原文改写保约束/默认值/UNIQUE）+ CAST 保值；清单含 pk_table 自身列
  （覆盖「主键已迁移但引用列半迁移」的滚动升级中间态）；
- mysql_col_types：MySQL 按列目标型放宽（显式 (table, col, target) 清单；
  主键/唯一键成员用 VARCHAR(36)——TEXT 不能进主键/索引（1170），核心表
  org_id 用 TEXT 与全新库 ADD COLUMN 一致；已是字符串族且长度足够即达标，
  不强转 TEXT→VARCHAR，全新库零改动）；
- destructive_ddl_hook：危险 DDL 统一入口——MySQL 的 MODIFY 与 SQLite 引用表的
  RENAME/DROP 都经它下发。缺省（None）取 `db_setup._destructive_ddl`，即框架的
  cleanup 门槛：门槛未过返回 False → 本模块 raise 不盖章（下次启动重试）；执行
  异常（含 MDL 超时）向上抛出；仅「已达目标态」的错误码（重复删列/建列、列
  不存在等）记日志后返回 True。该 True 由错误码推定、不代表列型已变，故 MODIFY
  后必须复检列型与长度，未变即 raise，不误报成功。

幂等判据（三态，二次跑零写入）：
- fresh 库（表不存在）→ 各步骤逐项跳过，走新 DDL
- 已是目标形态（SQLite 主键列已字符串族 / MySQL id 与引用列已是字符串族且长度足够）
  → 直接返回
- 存量形态 → 执行重建/放宽

耗时说明（MySQL）：MODIFY int→varchar 走 ALGORITHM=COPY 整表重建+重建索引，
阻塞写；grape 各表行数在万级以下，单表亚秒级，批内串行合计秒级~几十秒，
建议低峰执行；单表到百万行级再考虑 pt-online-schema-change。
注意：本模块禁止模块级 `from src.kernel.session_manager import db`——那会把连接对象在
首次 import 时固化，测试 reload/多库切换场景下会写到错误文件（实锤踩过）。
一律在方法内调用期取当前 sm.db（run(conn) 显式传连接除外——供迁移器单测直驱）。
"""
from src.kernel.config import log

# MySQL「已是字符串族」幂等达标口径（TEXT 也算——全新库 DDL 翻译后主键/核心表
# org_id 为 TEXT，强转 VARCHAR 会破坏「全新库零改动」）
_MYSQL_STRING_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext", "longtext")
_MYSQL_TEXT_TYPES = ("tinytext", "text", "mediumtext", "longtext")


def _mysql_string_adequate(dtype, max_len, target=None) -> bool:
    """MySQL 列是否已达目标形态。

    VARCHAR(N) 目标（主键/唯一键成员）要求字符串族且可容纳 N 字符；TEXT 族无长度
    上限，存量 varchar/char 必须 CHARACTER_MAXIMUM_LENGTH>=N——否则 UUID 会被静默
    截断。TEXT（或未指定目标）时任意字符串族即达标，不强转 TEXT→VARCHAR。
    """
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
    """SQLite 列声明的字符串族口径（TEXT / VARCHAR(36) / CLOB）。

    非字符串族时纯 CAST 会被 INTEGER 亲和在落盘时翻回 integer，必须整表重建
    （202611091000 实锤）。
    """
    d = (decl or "").strip().upper()
    return d == "TEXT" or "CHAR" in d or "CLOB" in d


def _mysql_table_type(c, table: str):
    """MySQL 表类型（BASE TABLE / VIEW）；表不在本库返回 None。"""
    c.execute(
        "SELECT TABLE_TYPE FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
    row = c.fetchone()
    if not row:
        return None
    return str(row[0] or "").upper() or None


def _mysql_column_meta(c, table: str, col: str, base_table_only: bool = False):
    """MySQL 列形态 (IS_NULLABLE, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, COLUMN_DEFAULT)。

    列不在本库返回 None。base_table_only 时跨域视图的同名列视同不存在——视图列型
    是建视图时的快照，按它判「未转换」会让该域永不收敛。
    """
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
    """声明式 UUID 主键迁移：一张主键表 + 可选的 user_id 族引用列放宽，
    + 可选能力（哨兵改写 / SQLite 引用列 TEXT 亲和 / MySQL 按列目标型 /
    危险 DDL 钩子），全部默认关闭。"""

    def __init__(self, pk_table: str, sqlite_create_sql: str = None,
                 sqlite_copy_sql: str = None,
                 uid_widen_cols: tuple = (), all_uid_cols: tuple = (),
                 sqlite_uid_pk_cols: tuple = (),
                 sentinel_rewrite_cols: tuple = (),
                 sqlite_text_affinity_cols: tuple = (),
                 mysql_col_types: tuple = (),
                 destructive_ddl_hook=None):
        """
        pk_table:          主键表名（如 grape_accounts / organization）
        sqlite_create_sql: SQLite 重建表用的目标形态 CREATE TABLE（TEXT PRIMARY KEY）；
                           **可省略**——缺省时自省生成（sqlite_master DDL 原文改造 +
                           PRAGMA 列清单，见 _auto_sqlite_plan）
        sqlite_copy_sql:   SQLite 拷贝 INSERT...SELECT（id 用 CAST(id AS TEXT) 保值）；
                           同样可省略，与 create 一起自省生成
        uid_widen_cols:    本批要放宽的 user_id 族列名（MySQL 侧 information_schema 扫描目标；
                           MySQL 侧本就全自省，此参数仅圈定扫描范围）
        all_uid_cols:      引用列全族（仅用于注释/日志，不参与判定）
        sqlite_uid_pk_cols: SQLite 侧「引用列即 INTEGER PRIMARY KEY（rowid 别名）」的列名
                           （如 unified_user_mapping.user_id）。rowid 别名列强类型，插 UUID
                           字符串报 datatype mismatch，普通 INTEGER 列的亲和规则不适用——
                           必须整表重建为 TEXT PRIMARY KEY。此类表是纯引用表（无独立 id 主键），
                           与 pk_table 的主键改造互斥；仅支持自省模式（勿与声明式 DDL 混用），
                           与可选能力互斥（形态互斥，混用即 raise）
        sentinel_rewrite_cols:      哨兵改写列清单 ((table, col), ...)——0/'0'/NULL → ''
                           （双后端、幂等；表/列不存在逐项跳过；写前先 LIMIT 1 探测，
                           已收敛的库不在每次启动全表 UPDATE 大表）
        sqlite_text_affinity_cols:  SQLite 引用列 TEXT 亲和归一清单 ((table, col), ...)——
                           亲和非 TEXT/CHAR/CLOB 时整表重建 + CAST 保值；已是字符串族时
                           仅 typeof 混型归一
        mysql_col_types:  MySQL 按列目标型放宽 ((table, col, target_type), ...)——
                           information_schema 逐列判定，非字符串族才 MODIFY；含
                           (pk_table, 'id', ...) 覆盖时主键列型以本清单为准
        destructive_ddl_hook: 危险 DDL 钩子（callable(c, ddl, kind_hint='cleanup') -> bool，
                           传 db_setup._destructive_ddl）——MySQL MODIFY 与 SQLite
                           RENAME/DROP 统一过 cleanup 门槛；缺省（None）回落
                           `db_setup._destructive_ddl`；被拦下（False）raise 不盖章
        """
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

    # ---- 后端探测 -------------------------------------------------------
    @staticmethod
    def _is_mysql() -> bool:
        try:
            from src.kernel.session_manager import _is_mysql_backend
            return _is_mysql_backend()
        except Exception:
            return False

    # ---- 入口 -----------------------------------------------------------
    def run(self, conn=None) -> None:
        """执行迁移（幂等）。conn 缺省取调用期 session_manager.db；
        可显式传连接供迁移器单测直驱（生产迁移一律走全局连接）。"""
        from src.kernel.session_manager import db_lock        # 调用期取用（勿模块级固化）
        with db_lock:
            if conn is None:
                from src.kernel.session_manager import db as conn
            if self._is_mysql():
                self._run_mysql(conn)
            else:
                self._run_sqlite(conn)

    # ---- 危险 DDL 统一入口 ----------------------------------------------
    def _dangerous_ddl(self, c, ddl: str) -> None:
        """危险 DDL（MODIFY / RENAME / DROP）下发：过钩子（缺省回落
        `db_setup._destructive_ddl`，即框架 cleanup 门槛）；钩子自己执行语句并返回
        是否放行，被拦下 raise 不盖章，钩子异常向上传播。"""
        hook = self.destructive_ddl_hook
        if hook is None:
            from src.api.db_setup import _destructive_ddl  # 调用期取用（db_setup 反向调用本模块，勿模块级固化）
            hook = _destructive_ddl
        if not hook(c, ddl, kind_hint="cleanup"):
            raise RuntimeError(
                f"uuid-pk migration: 危险 DDL 被 cleanup 门槛拦下"
                f"（本次不盖章，下次启动重试）: {ddl}")

    # ---- MySQL：ALTER MODIFY（COPY 重建，逐列幂等）----------------------
    def _run_mysql(self, conn) -> None:
        c = conn.cursor()
        explicit = self.mysql_col_types
        # 主键列在 mysql_col_types 里声明了目标型 → 交由显式清单分支按目标型与长度判定
        #（全新库 TEXT 主键不强转，保「全新库零改动」）；未声明时按 VARCHAR(36) 判据
        id_override = next((tgt for (t, col, tgt) in explicit
                            if t == self.pk_table and col == "id"), None)
        # ① 主键列型——判定"字符串且长度>=36"：varchar 但长度不足会静默截断 UUID
        #（非严格模式截 0/截断比报错更危险），必须视为未迁移形态重跑 MODIFY。
        # 纯引用表（sqlite_uid_pk_cols 模式，如 unified_user_mapping）无独立 id 列，跳过；
        # 其 user_id 族列由 uid_widen_cols 的 information_schema 扫描覆盖（INTEGER→VARCHAR(36)）
        if self.sqlite_uid_pk_cols:
            if _mysql_column_meta(c, self.pk_table, "id") is None:
                return                  # 纯引用表：MySQL 侧无需动作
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
        # ② 引用列放宽（逐列判定，跳过已 varchar>=36——滚动升级期半迁移状态幂等；
        # COPY 阻塞该表写入，预检打行数日志，行数异常大的表提前暴露、低峰分批）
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
        # ③ 显式按列目标型放宽（mysql_col_types 清单）
        if explicit:
            self._mysql_widen_explicit(c, conn)
        # ④ 哨兵改写（MySQL 侧）
        if self.sentinel_rewrite_cols:
            self._mysql_rewrite_sentinels(c, conn)

    def _mysql_widen_explicit(self, c, conn) -> None:
        """显式 (table, col, target) 清单放宽：逐列 information_schema 判定，
        非字符串族或字符串族但长度不足目标 VARCHAR(N) 才 MODIFY；达标跳过——全新库零改动。
        跨域视图（非 owner 域）跳过：视图列是建视图时的快照，ALTER 必 1347，
        由 owner 域进程跑同一条登记迁移并盖章。"""
        altered = 0
        for table, col, target in self.mysql_col_types:
            ttype = _mysql_table_type(c, table)
            if ttype is None:
                continue                  # 表不在本库（三库分域的另一半），跳过
            if ttype != "BASE TABLE":
                log.info(f"uuid-pk migration (MySQL): {table} 非基表（跨域视图），"
                         f"跳过 {col} 转换（由 owner 域进程执行）")
                continue
            row = _mysql_column_meta(c, table, col)
            if row is None:
                continue                  # 列不在本库（_ensure_column 兜底前），跳过
            nullable, dtype, max_len, default = row
            dtype = (dtype or "").lower()
            if _mysql_string_adequate(dtype, max_len, target):
                continue                  # 已达标（幂等；全新库 TEXT 目标列原样保留）
            suffix = " NOT NULL" if nullable == "NO" else ""
            # 存量列的数值默认值（invited_by DEFAULT 0 一类）跟着列一起保留，否则
            # 未显式赋值的 INSERT 从 0 变 NULL，哨兵口径不一致。TEXT 系列在 MySQL
            # 上只接受表达式默认值（字面量 DEFAULT '0' 报 1101）——只对 VARCHAR 目标保留
            if default not in (None, "") and target.lower().startswith("varchar"):
                suffix += f" DEFAULT '{default}'"
            self._dangerous_ddl(c, f"ALTER TABLE {table} MODIFY {col} {target}{suffix}")
            # _destructive_ddl 对「已达目标态」错误码返回 True：该判定只看错误码、
            # 不看列型，故 MODIFY 后必须复检列型（含长度），列型未变即 raise 不盖章。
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
        """哨兵改写 0/'0'/NULL → ''（MySQL 侧）：先 LIMIT 1 探测再写，已收敛的库
        不在每次启动全表 UPDATE 大表（events/agent_tasks）。
        ⚠️ 禁用 =0 数值比较：TEXT/VARCHAR 列与 0 比较会把非数字串强转 0 误匹配。"""
        rewritten = 0
        for table, col in self.sentinel_rewrite_cols:
            if _mysql_table_type(c, table) != "BASE TABLE":
                continue                  # 表不在本库 / 跨域视图（UPDATE 会穿透改写别域基表）
            if _mysql_column_meta(c, table, col) is None:
                continue                  # 列不在本库（_ensure_column 兜底前），跳过
            c.execute(f"SELECT 1 FROM {table} WHERE {col}='0' OR {col} IS NULL LIMIT 1")
            if c.fetchone():
                c.execute(f"UPDATE {table} SET {col}='' WHERE {col}='0' OR {col} IS NULL")
                rewritten += getattr(c, "rowcount", 0) or 0
        if rewritten:
            conn.commit()
            log.info(f"uuid-pk migration: {rewritten} sentinel row(s) rewritten to '' (MySQL)")

    # ---- SQLite：重建表（CAST 保值；引用列亲和归一为 TEXT；哨兵改写）----
    def _run_sqlite(self, conn) -> None:
        c = conn.cursor()
        c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (self.pk_table,))
        row = c.fetchone()
        create_sql = (row[0] or "") if row else ""
        if self.pk_table in create_sql:
            if self.sqlite_uid_pk_cols:
                # 纯引用表模式：幂等判定不看 AUTOINCREMENT（此表本就没有），
                # 看 PRAGMA 里 uid pk 列是否已全部 TEXT 化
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
                    # 声明可选能力的迁移按 PRAGMA 主键列声明判定（兼容
                    # AUTOINCREMENT 与裸 INTEGER PRIMARY KEY 两种存量写法）
                    decl = next((r[2] or "" for r in c.execute(
                        f"PRAGMA table_info({self.pk_table})").fetchall() if r[1] == "id"), None)
                    needs_rebuild = decl is not None and not _is_string_decl(decl)
                else:
                    # 未声明可选能力的调用保持既有判据：DDL 含 AUTOINCREMENT 才重建
                    needs_rebuild = "AUTOINCREMENT" in create_sql
                if needs_rebuild:
                    self._sqlite_rebuild_pk(c, create_sql)
        # 引用列 TEXT 亲和归一（含 pk_table 自身列——覆盖主键已迁移但引用列
        # 半迁移的滚动升级中间态；表/列不存在逐项跳过）
        if self.sqlite_text_affinity_cols:
            self._sqlite_normalize_ref_text(c)
        # 哨兵改写 0/'0'/NULL → ''（TEXT 亲和无强转误匹配问题）
        if self.sentinel_rewrite_cols:
            self._sqlite_rewrite_sentinels(c)
        conn.commit()

    def _sqlite_rebuild(self, c, table: str, create_stmt: str, copy_stmt: str,
                        index_sqls, *, backup_tag: str, log_msg: str,
                        drop_old_first: bool = False) -> None:
        """SQLite 整表重建公共骨架：备份 → RENAME 旧表 → CREATE 新表 → COPY 数据 →
        DROP 旧表 → 重建显式索引。RENAME/DROP 过危险 DDL 钩子；备份失败不阻断迁移。"""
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
            # RENAME 会把索引 SQL 里的表名改写为旧表名，重建前替换回新表名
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
        """主键表整表重建（自省/声明式三件套），RENAME/DROP 过危险 DDL 钩子。"""
        # 自省模式：未显式声明 DDL 时从 sqlite_master 原文 + PRAGMA 自动生成——
        # DDL 原文改造保证约束/默认值/UNIQUE 零丢失；显式索引（CREATE INDEX）
        # 挂在被 RENAME 的旧表上，DROP 前必须捞出原文、拷贝完成后重建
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
            copy_stmt = copy_stmt.replace("__OLD__", old)   # 声明式：占位符替换
        self._sqlite_rebuild(
            c, self.pk_table, create_stmt, copy_stmt, index_sqls,
            backup_tag=f"pre-uuid-{self.pk_table}",
            log_msg=(f"uuid-pk migration: {self.pk_table} rebuilt with TEXT PK, "
                     f"legacy ids stringified (SQLite, "
                     f"{'auto' if self.sqlite_create_sql is None else 'declared'})"))

    def _sqlite_normalize_ref_text(self, c) -> None:
        """SQLite 引用列 TEXT 亲和归一：亲和非字符串族时整表重建 + CAST 保值；
        已是字符串族时仅 typeof 混型归一（先 LIMIT 1 探测，无混型行不发 UPDATE）。
        纯 CAST 会被 INTEGER 亲和在落盘时翻回 integer，重建是唯一根治口径
        （202611091000 实锤）。"""
        for table, col in self.sqlite_text_affinity_cols:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols:
                continue                  # 表不存在（未建/已 DROP），跳过
            decl = next((r[2] or "" for r in cols if r[1] == col), None)
            if decl is None:
                continue                  # 列不存在（_ensure_column 兜底前），跳过
            decl_u = decl.strip().upper()
            if _is_string_decl(decl_u):
                # 已是字符串族（TEXT / VARCHAR(36) 等）——typeof 混型归一即可，
                # 不能走重建（DDL 改写只认 INTEGER 声明，遇 VARCHAR 会 raise 中止）
                c.execute(f"SELECT 1 FROM {table} WHERE typeof({col}) != 'text' LIMIT 1")
                if c.fetchone():
                    c.execute(f"UPDATE {table} SET {col} = CAST({col} AS TEXT) "
                              f"WHERE typeof({col}) != 'text'")
                continue
            self._sqlite_rebuild_ref_table(c, table, col, cols)

    def _sqlite_rebuild_ref_table(self, c, table: str, col: str, cols) -> None:
        """引用表整表重建：目标列 INTEGER → TEXT（DDL 原文改写；列名可能带
        反引号/双引号/方括号，改写按三种引用形态匹配），CAST 保值拷贝，
        显式索引跨重建不丢；RENAME/DROP 过危险 DDL 钩子。"""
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
        """哨兵改写 0/'0'/NULL → ''（SQLite 侧）：列已归一为 TEXT 亲和，
        `col=0` 经亲和转换只命中 '0'，无误匹配问题。先 LIMIT 1 探测，无匹配行不发
        UPDATE（二次启动零写入）。"""
        for table, col in self.sentinel_rewrite_cols:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols or not any(r[1] == col for r in cols):
                continue                  # 表/列不存在，跳过
            c.execute(f"SELECT 1 FROM {table} "
                      f"WHERE {col}='0' OR {col}=0 OR {col} IS NULL LIMIT 1")
            if c.fetchone():
                c.execute(f"UPDATE {table} SET {col}='' "
                          f"WHERE {col}='0' OR {col}=0 OR {col} IS NULL")

    def _auto_sqlite_plan(self, c, create_sql: str, uid_pk_cols: tuple = ()) -> tuple[str, str, list[str]]:
        """自省生成重建三件套：CREATE（DDL 原文改主键形态）/ 拷贝 SELECT（PRAGMA 列清单，
        仅 id 套 CAST 保值）/ 显式索引原文列表。

        uid_pk_cols 非空时为「纯引用表」模式：DDL 中「<col> INTEGER PRIMARY KEY」形态的
        rowid 别名列改为 TEXT PRIMARY KEY（一个表只能有一个 PK，此类表无独立 id 主键，
        AUTOINCREMENT 改造不适用）；拷贝 SELECT 对这些列同样套 CAST 保字符串化。
        """
        import re as _re
        # ① DDL 原文改造（保留全部约束/默认值/UNIQUE——比手抄/PRAGMA 还原精度高）
        new_create = create_sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT",
                                        "TEXT PRIMARY KEY", 1)
        if new_create == create_sql:
            # 裸 INTEGER PRIMARY KEY（rowid 别名，无 AUTOINCREMENT）存量写法
            new_create = _re.sub(r"(\bid\s+)INTEGER(\s+PRIMARY\s+KEY)", r"\1TEXT\2",
                                 create_sql, count=1)
        for col in uid_pk_cols:
            new_create = new_create.replace(f"{col} INTEGER PRIMARY KEY",
                                            f"{col} TEXT PRIMARY KEY", 1)
        if new_create == create_sql:
            raise ValueError(f"{self.pk_table}: DDL 无 INTEGER PRIMARY KEY（AUTOINCREMENT 或 "
                             f"uid pk 列 {uid_pk_cols}），自省改造失败（形态与幂等判定不一致）")
        # ② 列清单（PRAGMA 顺序即物理列序）——id 与 uid pk 列 CAST 保字符串化
        cast_cols = {"id", *uid_pk_cols}
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({self.pk_table})").fetchall()]
        if not cols:
            raise ValueError(f"{self.pk_table}: PRAGMA table_info 空列清单")
        sel = ", ".join(f"CAST({col} AS TEXT)" if col in cast_cols else col for col in cols)
        copy_sql = (f"INSERT INTO {self.pk_table} ({', '.join(cols)}) "
                    f"SELECT {sel} FROM {self.pk_table}_uuidmig_old")
        # ③ 显式索引原文（sqlite_autoindex 开头的是 UNIQUE 约束自带索引，DDL 已含，跳过）
        index_sqls = c.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=? "
            "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_autoindex%'",
            (self.pk_table,)).fetchall()
        return new_create, copy_sql, index_sqls