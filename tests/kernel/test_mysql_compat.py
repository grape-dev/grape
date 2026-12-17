"""MySQL 兼容层单元测试（src/mysql_compat.py）。

覆盖：配置读取（load/get_db_backend/mysql_config）、SQLite→MySQL 方言翻译
（translate_sql / _translate_create_table / _split_create_columns / _replace_qmarks / _backtick_key）、
MySQLCompatCursor / MySQLCompatDB 的最小接口（mock pymysql，不连真库）。
"""
import json
import os
from unittest.mock import MagicMock, patch

import pytest

import src.kernel.mysql_compat as mc


# ====== 配置读取 ======


def _write_cfg(tmp_path, data):
    p = tmp_path / "db-backend.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


class TestConfig:
    def test_load_default_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "nope.json"))
        assert mc.load_db_backend_config() == {"backend": "sqlite", "mysql": {}}

    def test_load_invalid_json_returns_default(self, tmp_path, monkeypatch):
        p = tmp_path / "db-backend.json"
        p.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
        assert mc.load_db_backend_config() == {"backend": "sqlite", "mysql": {}}

    def test_load_normalizes_backend_and_mysql(self, tmp_path, monkeypatch):
        p = _write_cfg(tmp_path, {"backend": "MySQL", "mysql": {"host": "h"}})
        monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
        cfg = mc.load_db_backend_config()
        assert cfg["backend"] == "mysql" and cfg["mysql"] == {"host": "h"}

    def test_load_mysql_none_returns_empty_dict(self, tmp_path, monkeypatch):
        p = _write_cfg(tmp_path, {"backend": "mysql", "mysql": None})
        monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
        assert mc.load_db_backend_config()["mysql"] == {}

    @pytest.mark.parametrize("env,expect", [
        ("mysql", "mysql"), ("rds", "mysql"), ("1", "mysql"), ("true", "mysql"),
        ("sqlite", "sqlite"), ("0", "sqlite"), ("false", "sqlite"), ("", "sqlite"),
    ])
    def test_get_db_backend_env(self, monkeypatch, env, expect, tmp_path):
        # env 未命中时回落到配置文件——隔离真实 configs/db-backend.json（本机可能是 mysql）
        monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "none.json"))
        monkeypatch.setenv("DEVOPS_DB_BACKEND", env)
        assert mc.get_db_backend() == expect

    def test_get_db_backend_falls_back_to_config(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
        p = _write_cfg(tmp_path, {"backend": "mysql"})
        monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
        assert mc.get_db_backend() == "mysql"

    def test_mysql_config_env_overrides_all(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_HOST", "10.1.1.1")
        monkeypatch.setenv("DEVOPS_DB_PORT", "3307")
        monkeypatch.setenv("DEVOPS_DB_USER", "u")
        monkeypatch.setenv("DEVOPS_DB_PASSWORD", "p")
        monkeypatch.setenv("DEVOPS_DB_NAME", "db")
        c = mc.mysql_config()
        assert c == {"host": "10.1.1.1", "port": 3307, "user": "u",
                     "password": "p", "database": "db", "charset": "utf8mb4"}

    def test_mysql_config_url_parse(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_URL", "mysql://u2:p2@10.9.9.9:3308/db2")
        c = mc.mysql_config()
        assert c["host"] == "10.9.9.9" and c["port"] == 3308
        assert c["user"] == "u2" and c["password"] == "p2" and c["database"] == "db2"


# ====== translate_sql 纯逻辑 ======


class TestTranslateSql:
    def test_empty_returns_as_is(self):
        assert mc.translate_sql("") == ""
        assert mc.translate_sql(None) is None
        assert mc.translate_sql("   ") == "   "

    def test_pragma_table_info_marked(self):
        assert mc.translate_sql("PRAGMA table_info(users)") == "PRAGMA table_info(users)"

    def test_pragma_index_marked(self):
        assert mc.translate_sql("PRAGMA index_list(users)") == "PRAGMA index_list(users)"
        assert mc.translate_sql("PRAGMA index_info(idx_x)") == "PRAGMA index_info(idx_x)"

    def test_pragma_ignored_becomes_noop(self):
        assert mc.translate_sql("PRAGMA journal_mode=WAL") == "__NOOP__"
        assert mc.translate_sql("PRAGMA foreign_keys=ON") == "__NOOP__"

    def test_sqlite_master_name_to_show_tables(self):
        assert mc.translate_sql("SELECT name FROM sqlite_master WHERE type='table'") == "SHOW TABLES"

    def test_sqlite_master_sql_marked(self):
        sql = "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
        assert mc.translate_sql(sql) == sql

    def test_create_index_marked(self):
        sql = "CREATE INDEX IF NOT EXISTS idx_x ON users (id)"
        assert mc.translate_sql(sql) == sql
        sql2 = "CREATE UNIQUE INDEX IF NOT EXISTS idx_y ON users (name)"
        assert mc.translate_sql(sql2) == sql2

    def test_insert_or_replace_to_replace(self):
        assert "REPLACE INTO t" in mc.translate_sql("INSERT OR REPLACE INTO t (a) VALUES (1)")
        assert "INSERT OR REPLACE" not in mc.translate_sql("INSERT OR REPLACE INTO t (a) VALUES (1)")

    def test_insert_or_ignore_to_insert_ignore(self):
        assert "INSERT IGNORE INTO t" in mc.translate_sql("INSERT OR IGNORE INTO t (a) VALUES (1)")

    def test_datetime_now_translated(self):
        assert "CAST(NOW() AS CHAR)" in mc.translate_sql("UPDATE t SET x=datetime('now')")

    def test_concat_translated(self):
        assert mc.translate_sql("SELECT 'gitcode:' || repo_key FROM t") == \
            "SELECT CONCAT('gitcode:', repo_key) FROM t"

    def test_cast_as_text_to_char(self):
        """CAST(seq AS TEXT) → CAST(seq AS CHAR)（MySQL 不支持 TEXT 作 CAST 目标）"""
        out = mc.translate_sql("SELECT * FROM events WHERE CAST(seq AS TEXT) LIKE %s")
        assert "CAST(seq AS CHAR)" in out
        assert "AS TEXT" not in out

    def test_cast_as_text_case_insensitive(self):
        """大小写不敏感：CAST(seq AS text) 同样翻译"""
        out = mc.translate_sql("SELECT CAST(seq AS text) FROM t")
        assert "CAST(seq AS CHAR)" in out

    def test_cast_as_text_preserves_expression(self):
        """CAST(复杂表达式 AS TEXT) → CAST(复杂表达式 AS CHAR)"""
        out = mc.translate_sql("SELECT CAST(seq || ':' || title AS TEXT) FROM t")
        assert "AS CHAR)" in out
        assert "AS TEXT" not in out

    def test_cast_as_char_not_double_translated(self):
        """已经是 CAST(x AS CHAR) 的不被修改"""
        sql = "SELECT CAST(seq AS CHAR) FROM t"
        assert mc.translate_sql(sql) == sql

    def test_agent_keyword_search_sql_translated(self):
        """回归测试 #328: agents.py keyword 搜索 SQL 中的 CAST(seq AS TEXT) 被翻译为 CHAR。
        模拟实际 WHERE 子句，确保 MySQL 后端不再 1064 语法错误。"""
        sql = ("SELECT seq, event_type, title FROM events WHERE "
               "repo_key IN (%s) AND agent_type=%s AND "
               "(CAST(seq AS TEXT) LIKE %s OR issue_id LIKE %s OR event_type LIKE %s "
               "OR title LIKE %s OR summary LIKE %s OR actor LIKE %s) "
               "ORDER BY seq DESC LIMIT %s OFFSET %s")
        out = mc.translate_sql(sql)
        assert "CAST(seq AS CHAR)" in out
        assert "CAST(seq AS TEXT)" not in out

    def test_qmark_to_placeholder(self):
        assert mc.translate_sql("SELECT * FROM t WHERE a=? AND b=?") == \
            "SELECT * FROM t WHERE a=%s AND b=%s"

    def test_qmark_skipped_inside_string(self):
        assert mc.translate_sql("SELECT 'a?b' , c=?") == "SELECT 'a?b' , c=%s"

    def test_meta_key_backticked(self):
        sql = "SELECT value FROM meta WHERE key='x'"
        out = mc.translate_sql(sql)
        assert "`key`" in out and "WHERE `key`='x'" in out

    def test_meta_key_protects_primary_key(self):
        sql = "ALTER TABLE meta ADD PRIMARY KEY (key)"
        out = mc.translate_sql(sql)
        assert "PRIMARY KEY" in out

    def test_binary_column_backticked_in_create(self):
        sql = "CREATE TABLE t (binary TEXT, id INT)"
        out = mc.translate_sql(sql)
        assert "`binary`" in out

    def test_alter_add_text_default_wrapped(self):
        sql = "ALTER TABLE t ADD COLUMN col TEXT NOT NULL DEFAULT 'x'"
        out = mc.translate_sql(sql)
        assert "DEFAULT ('x')" in out

    def test_delete_not_in_same_table_wrapped(self):
        sql = "DELETE FROM issue WHERE id NOT IN (SELECT id FROM issue WHERE status='active')"
        out = mc.translate_sql(sql)
        assert "DELETE FROM `issue`" in out
        assert "AS __derived" in out

    # ---- ON CONFLICT DO UPDATE（UPSERT）→ ON DUPLICATE KEY UPDATE（cluster-seq-11130 heartbeat 根因）----

    _HEARTBEAT_SQL = (
        "INSERT INTO grape_im_instance (instance_id, hostname, ip, im_enabled) VALUES (?,?,?,1) "
        "ON CONFLICT(instance_id) DO UPDATE SET "
        "last_heartbeat=datetime('now'), "
        "hostname=COALESCE(excluded.hostname, hostname), "
        "ip=COALESCE(excluded.ip, ip), im_enabled=1"
    )

    def test_conflict_upsert_to_duplicate_key(self):
        out = mc.translate_sql(self._HEARTBEAT_SQL)
        assert "ON DUPLICATE KEY UPDATE" in out
        assert "ON CONFLICT" not in out
        assert "excluded." not in out
        assert "VALUES(hostname)" in out and "VALUES(ip)" in out
        assert "CAST(NOW() AS CHAR)" in out
        assert "%s" in out and "?" not in out.replace("VALUES", "")

    def test_literal_percent_is_escaped_for_pymysql(self):
        """SQL 里的**字面 `%`** 必须逃逸成 `%%`。

        真机事故：pymysql 带参执行时会做一次 Python `%` 格式化（`query % args`），
        SQL 里任何字面 `%`（最常见 `LIKE 'runtime:%'`）都会被当格式符 → 抛
        `unsupported format character` / `not enough arguments for format string`；
        调用方若把它 try 吞掉，就是**静默丢数据**（用户面事件视图曾丢掉全部告警类事件）。
        """
        sql = "SELECT id FROM t WHERE k LIKE 'a:%' AND x=?"
        t = mc.translate_sql(sql)
        assert "'a:%%'" in t, t
        assert t.count("%s") == 1, t          # 占位符恰好一个
        assert t.endswith("x=%s"), t
        # 模拟 pymysql 的格式化：逃逸正确的话这里不抛，且还原出单个 %
        out = t % (5,)
        assert "'a:%'" in out, out
        assert "x=5" in out, out

    def test_native_percent_s_placeholder_untouched(self):
        """少数模块直接写 MySQL 原生 `%s`，逃逸不能把它们变成 `%%s`。"""
        sql = "SELECT item_id FROM cfg WHERE type = %s ORDER BY sort_order ASC"
        assert mc.translate_sql(sql) == sql
        sql2 = "SELECT 1 WHERE d < DATE_SUB(NOW(), INTERVAL %s DAY)"
        assert mc.translate_sql(sql2) == sql2

    def test_literal_percent_without_params_is_equivalent_like(self):
        """无参语句也会被逃逸（兼容层统一处理）；`LIKE 'a:%%'` 与 `'a:%'` 在 SQL 里等价。"""
        t = mc.translate_sql("SELECT id FROM t WHERE k NOT LIKE 'github:%'")
        assert "'github:%%'" in t, t

    def test_conflict_upsert_composite_keys(self):
        """复合 UNIQUE 的 UPSERT 也要翻译（obs_metric_rollup 的真实用法）。"""
        sql = ("INSERT INTO obs_metric_rollup (resolution, bucket_start, metric, dim_key,"
               " value, cnt) VALUES (?,?,?,?,?,?)"
               " ON CONFLICT(resolution, bucket_start, metric, dim_key) DO UPDATE SET"
               " value=excluded.value, cnt=excluded.cnt")
        out = mc.translate_sql(sql)
        assert "ON DUPLICATE KEY UPDATE" in out, out
        assert "ON CONFLICT" not in out
        assert "excluded." not in out
        assert "VALUES(value)" in out and "VALUES(cnt)" in out

    def test_conflict_upsert_backtick_excluded_cols(self):
        sql = ("INSERT INTO t (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET "
               "v=COALESCE(excluded.`v`, v)")
        out = mc.translate_sql(sql)
        assert "ON DUPLICATE KEY UPDATE" in out
        assert "VALUES(`v`)" in out or "VALUES(v)" in out
        assert "excluded." not in out

    def test_conflict_upsert_upper_case_insensitive(self):
        sql = ("insert into t (a) values (1) "
               "on conflict(a) do update set a=excluded.a")
        out = mc.translate_sql(sql)
        assert "ON DUPLICATE KEY UPDATE" in out
        assert "VALUES(a)" in out and "excluded." not in out

    def test_delete_not_in_other_table_not_wrapped(self):
        sql = "DELETE FROM a WHERE id NOT IN (SELECT id FROM b WHERE x=1)"
        out = mc.translate_sql(sql)
        assert "__derived" not in out

    def test_role_backfill_derived_table_alias_preserved(self):
        """QA 复审 Required ③（Issue #3396）：ensure/seed 的 INSERT ... SELECT 里
        `FROM (<UNION ALL 行>)` 派生表必须带别名——translate_sql 不代补，
        无别名在 MySQL/MariaDB 是 1248/1064；此测试锁住别名不被回退掉。
        """
        rows_sql = " UNION ALL ".join(
            "SELECT ? AS runtime_id, ? AS tag, 1 AS max_concurrent, 50 AS priority,"
            " 1 AS enabled, ? AS created_at, ? AS updated_at" for _ in range(2))
        sql = ("INSERT INTO engine_capabilities "
               "(runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
               "SELECT runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at FROM ("
               + rows_sql + ") AS _rows WHERE NOT EXISTS ("
               "  SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND tag IN (?,?))")
        out = mc.translate_sql(sql)
        assert ") AS _rows" in out, out


class TestTranslateCreateTable:
    def test_text_primary_key_to_varchar(self):
        out = mc.translate_sql("CREATE TABLE t (id TEXT PRIMARY KEY, name TEXT)")
        assert "id VARCHAR(191) PRIMARY KEY" in out

    def test_text_not_null_primary_key_to_varchar(self):
        """TEXT NOT NULL PRIMARY KEY 同样必须改写：MySQL 8 对 TEXT 主键无长度报 1170。

        Issue #5231 的 grape_t_org_repo_sync 台账表就是这一形态（org_id TEXT NOT NULL
        PRIMARY KEY），旧正则只认 TEXT PRIMARY KEY，翻译后原样保留 → 建表必败。
        """
        out = mc.translate_sql(
            "CREATE TABLE IF NOT EXISTS t (org_id TEXT NOT NULL PRIMARY KEY, x TEXT)")
        assert "org_id VARCHAR(191) NOT NULL PRIMARY KEY" in out, out
        assert "org_id TEXT" not in out, out

    def test_integer_pk_autoincrement_to_mysql(self):
        out = mc.translate_sql("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, x INT)")
        assert "id INT AUTO_INCREMENT PRIMARY KEY" in out

    def test_text_default_literal_becomes_expression(self):
        # MySQL TEXT 系列列不接受字面量 DEFAULT（1101）→ 转表达式 DEFAULT ('x')。
        # 保留默认值是必须的：剥除后列变「NOT NULL 无默认值」，省略该列的 INSERT 在
        # 严格模式下 1364（Issue #6679 install-pool 500 根因）。
        out = mc.translate_sql("CREATE TABLE t (name TEXT NOT NULL DEFAULT 'default')")
        assert "name TEXT NOT NULL DEFAULT ('default')" in out, out

    def test_text_default_numeric_literal_becomes_expression(self):
        out = mc.translate_sql("CREATE TABLE t (user_id TEXT DEFAULT 0, seq INT)")
        # 数字哨兵按字符串给值：TEXT 列存的是字符串，DEFAULT (0) 的类型不匹配会被拒
        assert "user_id TEXT DEFAULT ('0')" in out.split(",")[0], out
        assert "seq INT" in out, out

    def test_mediumtext_default_json_becomes_expression(self):
        out = mc.translate_sql("CREATE TABLE t (env_extra MEDIUMTEXT DEFAULT '{}')")
        assert "env_extra MEDIUMTEXT DEFAULT ('{}')" in out, out

    def test_install_pool_text_columns_keep_default(self):
        # Issue #6679：安装机池两表的 TEXT NOT NULL DEFAULT 必须翻译出默认值，
        # 否则省略列的 INSERT（create_install_host / _queue_install_record）报 1364。
        from src.domains.mgmt.schema_ddl import _INSTALL_HOSTS_DDL, _INSTALL_RECORDS_DDL

        hosts = mc.translate_sql(_INSTALL_HOSTS_DDL)
        for col, val in (("platform", "devbox"), ("last_install_at", ""),
                         ("last_error", ""), ("last_server_url", "")):
            assert f"{col} TEXT NOT NULL DEFAULT ('" + val + "')" in hosts, (col, hosts)

        records = mc.translate_sql(_INSTALL_RECORDS_DDL)
        for col in ("failure_reason", "log_excerpt", "dispatched_at", "finished_at"):
            assert f"{col} TEXT NOT NULL DEFAULT ('')" in records, (col, records)
        # 防御：翻译后不得残留「TEXT NOT NULL 且无 DEFAULT」的列
        assert "TEXT NOT NULL," not in hosts and "TEXT NOT NULL," not in records

    def test_text_expression_default_kept(self):
        # 带括号的表达式 DEFAULT 保留（datetime('now') 翻译为 CAST(NOW() AS CHAR)）
        out = mc.translate_sql("CREATE TABLE t (created_at TEXT DEFAULT (datetime('now')))")
        assert "created_at TEXT DEFAULT (CAST(NOW() AS CHAR))" in out, out

    def test_int_default_not_stripped(self):
        out = mc.translate_sql("CREATE TABLE t (n INTEGER DEFAULT 0, s VARCHAR(64) DEFAULT '')")
        assert "n INTEGER DEFAULT 0" in out, out
        assert "s VARCHAR(64) DEFAULT ''" in out, out

    def test_composite_primary_key_text_to_varchar(self):
        out = mc.translate_sql("CREATE TABLE t (repo_key TEXT, agent_type TEXT, PRIMARY KEY (repo_key, agent_type))")
        assert "repo_key VARCHAR(191)" in out
        assert "agent_type VARCHAR(191)" in out

    def test_inline_unique_text_to_varchar(self):
        out = mc.translate_sql("CREATE TABLE t (username TEXT UNIQUE NOT NULL)")
        assert "username VARCHAR(191)" in out

    def test_unparseable_returned_as_is(self):
        sql = "CREATE TABLE t "  # 缺列体 → 无法解析，原样
        assert mc.translate_sql(sql) == sql

    def test_nested_paren_default(self):
        out = mc.translate_sql("CREATE TABLE t (payload TEXT DEFAULT '{}', id INT)")
        assert "payload TEXT DEFAULT ('{}')" in out, out  # 字面量 DEFAULT 转表达式
        assert "id INT" in out, out


# ====== TEXT 默认值形态（服务端版本分流） ======


class TestTextDefaultMode:
    """形态判定：MySQL 8.0.13 起表达式默认值；MariaDB 走字面量；更早版本只能剥除。"""

    @pytest.mark.parametrize("server_info", [
        "8.0.46", "8.0.13", "9.1.0",
        # 发行版打包串：后缀 0.22.04.4 不是版本号，不能被当成末段判定
        "8.0.46-0ubuntu0.22.04.4", "8.0.36-0ubuntu0.22.04.1",
    ])
    def test_mysql_supports_expression_defaults(self, server_info):
        assert mc.text_default_mode_for(server_info) == mc._TEXT_DEFAULT_EXPRESSION

    @pytest.mark.parametrize("server_info", ["8.0.12", "5.7.44", "5.7.44-0ubuntu0.18.04.1"])
    def test_mysql_before_8_0_13_strips(self, server_info):
        assert mc.text_default_mode_for(server_info) == mc._TEXT_DEFAULT_STRIP

    @pytest.mark.parametrize("server_info", [
        "10.11.6-MariaDB", "5.5.5-10.5.29-MariaDB",
        "5.5.5-10.11.6-MariaDB-0ubuntu0.22.04.1",
    ])
    def test_mariadb_uses_literal_defaults(self, server_info):
        # MariaDB 握手会带 5.5.5- 兼容伪装前缀，剥掉后取首段
        assert mc.text_default_mode_for(server_info) == mc._TEXT_DEFAULT_LITERAL

    @pytest.mark.parametrize("server_info", ["5.5.5-10.1.48-MariaDB", "10.1.48-MariaDB"])
    def test_mariadb_before_10_2_1_strips(self, server_info):
        assert mc.text_default_mode_for(server_info) == mc._TEXT_DEFAULT_STRIP

    def test_unknown_version_keeps_expression(self):
        # 拿不到版本时按现代默认，不能静默退化成剥除
        assert mc.text_default_mode_for("") == mc._TEXT_DEFAULT_EXPRESSION
        assert mc.text_default_mode_for("unknown") == mc._TEXT_DEFAULT_EXPRESSION


class TestTextDefaultTranslation:
    """同一列定义在三种形态下的产出（translate_sql 按握手登记的形态分流）。"""

    _DDL = ("CREATE TABLE t (a TEXT NOT NULL DEFAULT 'x', b TEXT DEFAULT 0, "
            "c MEDIUMTEXT DEFAULT '{}', created_at TEXT DEFAULT (datetime('now')))")

    @pytest.fixture(autouse=True)
    def _restore_mode(self, monkeypatch):
        monkeypatch.setattr(mc, "_TEXT_DEFAULT_MODE", mc._TEXT_DEFAULT_EXPRESSION)

    def test_expression_mode(self):
        out = mc.translate_sql(self._DDL)
        assert "a TEXT NOT NULL DEFAULT ('x')" in out, out
        assert "b TEXT DEFAULT ('0')" in out, out
        assert "c MEDIUMTEXT DEFAULT ('{}')" in out, out
        assert "created_at TEXT DEFAULT (CAST(NOW() AS CHAR))" in out, out

    def test_literal_mode(self, monkeypatch):
        monkeypatch.setattr(mc, "_TEXT_DEFAULT_MODE", mc._TEXT_DEFAULT_LITERAL)
        out = mc.translate_sql(self._DDL)
        assert "a TEXT NOT NULL DEFAULT 'x'" in out, out
        assert "b TEXT DEFAULT '0'" in out, out          # 数字哨兵按字符串给值
        assert "c MEDIUMTEXT DEFAULT '{}'" in out, out
        assert "DEFAULT (" not in out.split("created_at")[0], out

    def test_strip_mode_keeps_type_and_not_null(self, monkeypatch):
        monkeypatch.setattr(mc, "_TEXT_DEFAULT_MODE", mc._TEXT_DEFAULT_STRIP)
        out = mc.translate_sql(self._DDL)
        assert "a TEXT NOT NULL" in out and "a TEXT NOT NULL DEFAULT" not in out, out
        assert "b TEXT," in out, out
        # 括号表达式默认值不经剥除路径（翻译后是 CAST(NOW() AS CHAR)）
        assert "created_at TEXT DEFAULT (CAST(NOW() AS CHAR))" in out, out

    @pytest.mark.parametrize("mode,expected", [
        (mc._TEXT_DEFAULT_EXPRESSION, "x TEXT NOT NULL DEFAULT ('')"),
        (mc._TEXT_DEFAULT_LITERAL, "x TEXT NOT NULL DEFAULT ''"),
        (mc._TEXT_DEFAULT_STRIP, "x TEXT NOT NULL"),
    ])
    def test_alter_add_column_follows_mode(self, monkeypatch, mode, expected):
        monkeypatch.setattr(mc, "_TEXT_DEFAULT_MODE", mode)
        out = mc.translate_sql("ALTER TABLE t ADD COLUMN x TEXT NOT NULL DEFAULT ''")
        assert expected in out, out
        assert "DEFAULT '' DEFAULT" not in out, out


# ====== 辅助函数 ======


class TestSplitColumns:
    def test_simple(self):
        assert mc._split_create_columns("a INT, b TEXT, c INT") == ["a INT", "b TEXT", "c INT"]

    def test_nested_parens(self):
        cols = mc._split_create_columns("a TEXT DEFAULT ('{}'), b INT, PRIMARY KEY (a, b)")
        assert len(cols) == 3
        assert "DEFAULT ('{}')" in cols[0]

    def test_string_with_comma(self):
        cols = mc._split_create_columns("a TEXT DEFAULT 'x,y', b INT")
        assert cols == ["a TEXT DEFAULT 'x,y'", "b INT"]

    def test_line_comment(self):
        cols = mc._split_create_columns("a INT -- 注释,带逗号\n, b INT")
        assert len(cols) == 2


class TestReplaceQmarks:
    def test_basic(self):
        assert mc._replace_qmarks("a=? AND b=?") == "a=%s AND b=%s"

    def test_skip_string(self):
        assert mc._replace_qmarks("a='?' AND b=?") == "a='?' AND b=%s"


class TestBacktickKey:
    def test_key_column(self):
        out = mc._backtick_key("WHERE key='x'")
        assert "`key`" in out

    def test_protects_keyword_key(self):
        out = mc._backtick_key("ADD PRIMARY KEY (a)")
        assert "PRIMARY KEY" in out and "`key`" not in out


# ====== Cursor / DB 类（mock pymysql） ======


class TestCompatCursor:
    def _cursor(self, raw_rows=None):
        raw = MagicMock()
        if raw_rows is not None:
            raw.fetchall.return_value = raw_rows
            raw.fetchone.return_value = raw_rows[0] if raw_rows else None
        db = mc.MySQLCompatDB(host="h")
        db._raw_cursor = MagicMock(return_value=raw)
        return db, raw

    def test_pragma_table_info_delegates(self):
        db, raw = self._cursor([(0, "id", "int", 1, None, 1)])
        cur = db.cursor()
        cur.execute("PRAGMA table_info(users)")
        assert raw.execute.call_count == 1
        assert "information_schema.columns" in raw.execute.call_args[0][0]
        assert cur.rowcount == 1
        assert cur.fetchone() == (0, "id", "int", 1, None, 1)

    def test_noop_pragma(self):
        db, _ = self._cursor()
        cur = db.cursor()
        cur.execute("__NOOP__")
        assert cur.fetchall() == []

    def test_normal_execute_translates_and_fetches(self):
        db, raw = self._cursor()
        raw.fetchall.return_value = [(1,)]
        raw.fetchone.return_value = (1,)
        raw.rowcount = 1
        cur = db.cursor()
        cur.execute("SELECT * FROM t WHERE id=?")
        # 翻译后的 SQL 走 %s
        assert "%s" in raw.execute.call_args[0][0]
        assert "?" not in raw.execute.call_args[0][0]
        assert cur.fetchall() == [(1,)]

    def test_executemany(self):
        db, raw = self._cursor()
        raw.rowcount = 0
        cur = db.cursor()
        cur.executemany("INSERT INTO t (a) VALUES (?)", [(1,), (2,)])
        assert raw.execute.call_count == 2

    def test_scalar_param_wrapped(self):
        db, raw = self._cursor()
        raw.rowcount = 0
        cur = db.cursor()
        cur.execute("SELECT * FROM t WHERE id=?", 5)
        assert raw.execute.call_args[0][1] == (5,)

    def test_pragma_index_list(self):
        db, raw = self._cursor([(0, "idx_x", 1)])
        cur = db.cursor()
        cur.execute("PRAGMA index_list(users)")
        assert "information_schema.statistics" in raw.execute.call_args[0][0]
        assert cur.fetchall() == [(0, "idx_x", 1)]

    def test_pragma_index_info(self):
        db, raw = self._cursor([(0, 0, "name")])
        cur = db.cursor()
        cur.execute("PRAGMA index_info(idx_x)")
        assert "SEQ_IN_INDEX" in raw.execute.call_args[0][0]
        assert cur.fetchall() == [(0, 0, "name")]

    def test_sqlite_master_sql_normalizes_create(self):
        db, raw = self._cursor([("tbl", "CREATE TABLE `users` (`id` int,`name` text)")])
        cur = db.cursor()
        cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")
        assert cur.fetchall() == [("CREATE TABLE users (id int, name text)",)]

    def test_sqlite_master_sql_no_row(self):
        db, raw = self._cursor([])
        raw.fetchone.return_value = None
        cur = db.cursor()
        cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")
        assert cur.fetchall() == []

    def test_create_index_exists_skips(self):
        db, raw = self._cursor()
        raw.fetchone.return_value = (1,)  # 已存在
        cur = db.cursor()
        cur.execute("CREATE INDEX IF NOT EXISTS idx_x ON users (name)")
        # 只查 statistics，不创建
        assert raw.execute.call_count == 1

    def test_create_index_missing_creates_with_text_prefix(self):
        db, raw = self._cursor()
        # fetchone 依次：statistics 计数(0) → 列类型查询(text)
        raw.fetchone.side_effect = [(0,), ("text",)]
        cur = db.cursor()
        cur.execute("CREATE INDEX IF NOT EXISTS idx_x ON users (name)")
        last_sql = raw.execute.call_args_list[-1][0][0]
        assert "CREATE  INDEX" in last_sql or "CREATE INDEX" in last_sql
        assert "`name`(191)" in last_sql


class TestIssueStatusWriteGeneration:
    """Issue #4022：issue.status 专用写代在 schema 模式（前缀/限定表名）下仍能推进。

    `Cursor.execute` 先把 SQL 过 `qualify_sql`：MySQL 下 `issue` → `grape_runtime.issue`，
    SQLite 下 → `rt_issue`。写代判定必须识别这些改写后的表名，否则置位后状态快照
    永不失效（read-your-writes 退化为 1s TTL）。
    """

    @staticmethod
    def _cursor_with_raw():
        raw = MagicMock()
        raw.rowcount = 1
        db = mc.MySQLCompatDB(host="h")
        db._raw_cursor = MagicMock(return_value=raw)
        return db, db.cursor(), raw

    def test_mysql_schema_qualified_issue_writes_detected(self, monkeypatch):
        monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
        monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
        from src.kernel.db import qualify_sql
        for raw_sql in ("UPDATE issue SET status=? WHERE id=?",
                        "INSERT INTO issue (status) VALUES (?)",
                        "DELETE FROM issue WHERE id=?"):
            qualified = qualify_sql(raw_sql)
            assert "grape_runtime.issue" in qualified, qualified
            assert mc._is_issue_status_write(qualified) is True, qualified

    def test_sqlite_prefix_issue_writes_detected(self, monkeypatch):
        monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
        monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
        from src.kernel.db import qualify_sql
        for raw_sql in ("UPDATE issue SET status=? WHERE id=?",
                        "INSERT INTO issue (status) VALUES (?)",
                        "DELETE FROM issue WHERE id=?"):
            qualified = qualify_sql(raw_sql)
            assert "rt_issue" in qualified, qualified
            assert mc._is_issue_status_write(qualified) is True, qualified

    @pytest.mark.parametrize("sql", [
        "UPDATE rt_issue SET title=? WHERE id=?",          # 未写 status
        "UPDATE rt_issue_state SET status=? WHERE id=?",   # 非 issue 表
        "INSERT INTO rt_issue_state (status) VALUES (?)",
        "DELETE FROM rt_events WHERE id=?",
        "SELECT * FROM rt_issue",
    ])
    def test_non_issue_or_non_status_writes_ignored(self, sql):
        assert mc._is_issue_status_write(sql) is False, sql

    @pytest.mark.parametrize("sql", [
        "UPDATE `grape_runtime`.`issue` SET status=%s WHERE id=%s",
        "UPDATE `rt_issue` SET status=? WHERE id=?",
        "REPLACE INTO `grape_runtime`.issue (status) VALUES (%s)",
    ])
    def test_quoted_and_schema_qualified_issue_writes_detected(self, sql):
        assert mc._is_issue_status_write(sql) is True, sql

    def test_cursor_advances_dedicated_generation_only_for_issue_writes(self, monkeypatch):
        for backend in ("mysql", "sqlite"):
            monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
            monkeypatch.setenv("DEVOPS_DB_BACKEND", backend)
            db, cur, _raw = self._cursor_with_raw()
            assert db.issue_status_write_generation == 0
            cur.execute("UPDATE issue SET status=? WHERE id=?", ("pending_review", 1))
            assert db.issue_status_write_generation == 1, backend
            cur.execute("INSERT INTO issue (status) VALUES (?)", ("active",))
            assert db.issue_status_write_generation == 2, backend
            cur.execute("DELETE FROM issue WHERE id=?", (1,))
            assert db.issue_status_write_generation == 3, backend

            before = db.issue_status_write_generation
            cur.execute("INSERT INTO events (repo_key) VALUES (?)", ("x",))
            cur.execute("UPDATE issue SET title=? WHERE id=?", ("t", 1))
            assert db.issue_status_write_generation == before, backend


class TestCompatDB:
    def test_raw_cursor_connects_on_first_use(self):
        db = mc.MySQLCompatDB(host="10.0.0.1", port=3306, user="u", password="p", database="d")
        # DB_POOL_DISABLED=1 forces the per-thread fallback path (no PooledDB)
        db._pool_disabled = True
        with patch("src.kernel.mysql_compat.pymysql.connect") as m_conn:
            m_conn.return_value.cursor.return_value = MagicMock()
            cur = db._raw_cursor()
        assert cur is not None
        assert m_conn.call_count == 1

    def test_raw_cursor_reconnects_on_ping_failure(self):
        db = mc.MySQLCompatDB(host="h")
        db._pool_disabled = True  # force fallback path
        old_conn = MagicMock()
        db._local.conn = old_conn
        # 第一次 ping 抛异常 → 重新 connect
        old_conn.ping.side_effect = RuntimeError("gone")
        with patch("src.kernel.mysql_compat.pymysql.connect") as m_conn:
            m_conn.return_value.cursor.return_value = MagicMock()
            db._raw_cursor()
        assert m_conn.call_count == 1

    def test_commit_rollback_close_noop_without_conn(self):
        db = mc.MySQLCompatDB()
        db.commit()
        db.rollback()
        db.close()  # 不应抛错

    def test_close_with_conn(self):
        db = mc.MySQLCompatDB()
        fake_conn = MagicMock()
        db._local.conn = fake_conn
        db.close()
        fake_conn.close.assert_called_once()
        assert getattr(db._local, "conn", None) is None

    def test_execute_delegates_to_cursor(self):
        db = mc.MySQLCompatDB()
        db._raw_cursor = MagicMock()
        db._raw_cursor.return_value.rowcount = 0
        cur = db.execute("SELECT 1")
        assert isinstance(cur, mc.MySQLCompatCursor)

    def test_executescript_splits_statements(self):
        db = mc.MySQLCompatDB()
        db._raw_cursor = MagicMock()
        db._raw_cursor.return_value.rowcount = 0
        db.executescript("CREATE TABLE a (id INT);\nCREATE TABLE b (id INT);")
        # 两条语句各执行一次（每次经 translate/execute）
        assert db._raw_cursor.call_count == 2


# ====== Issue #3772：Cursor 迭代 / 上下文协议（双后端一致性） ======


class TestCompatCursorIteration:
    """sqlite3.Cursor 可直接迭代；MySQL 兼容层必须同语义（Issue #3772）。"""

    def _cursor(self, raw_rows):
        raw = MagicMock()
        # 正常 SELECT 路径走 _pycur：fetchone 逐行返回，末尾 None 结束迭代。
        raw.fetchone.side_effect = list(raw_rows) + [None]
        raw.fetchall.return_value = []
        db = mc.MySQLCompatDB(host="h")
        db._raw_cursor = MagicMock(return_value=raw)
        return db, raw

    def test_list_cursor_matches_sqlite_baseline(self):
        import sqlite3

        sconn = sqlite3.connect(":memory:")
        try:
            expected = list(sconn.execute("SELECT 1"))
        finally:
            sconn.close()
        assert expected == [(1,)]

        db, _raw = self._cursor([(1,)])
        cur = db.cursor()
        assert list(cur.execute("SELECT 1")) == expected

    def test_for_loop_equals_fetchall_on_both_backends(self):
        import sqlite3

        sconn = sqlite3.connect(":memory:")
        try:
            expected = list(sconn.execute("SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3"))
        finally:
            sconn.close()

        db, _raw = self._cursor([(1,), (2,), (3,)])
        cur = db.cursor()
        cur.execute("SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3")
        assert [row for row in cur] == expected

    def test_iteration_works_on_prefetched_rows_path(self):
        """PRAGMA 分支走 _rows 预取路径，迭代协议也要一致。"""
        raw = MagicMock()
        raw.fetchall.return_value = [
            (0, "id", "int", 1, None, 1),
            (1, "name", "text", 1, None, 0),
        ]
        db = mc.MySQLCompatDB(host="h")
        db._raw_cursor = MagicMock(return_value=raw)
        cur = db.cursor()
        cur.execute("PRAGMA table_info(users)")
        assert [row[1] for row in cur] == ["id", "name"]

    def test_context_manager_returns_self_and_closes(self):
        db, raw = self._cursor([(1,)])
        cur = db.cursor()
        with cur as ctx:
            assert ctx is cur
            ctx.execute("SELECT 1")
        raw.close.assert_called_once()
        assert cur._pycur is None
