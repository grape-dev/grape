"""org 域 id TEXT 化迁移行为锁（202611190100，D105 第三批，声明式）。

背景：organization.id 旧 DDL 为 INTEGER PRIMARY KEY AUTOINCREMENT，owner_id/
org_id/inviter_id/invited_by 及 13 张核心表 org_id 列为 INTEGER——grape_accounts.id
已 uuid7 字符串，写入 organization.owner_id SQLite 混型互查不中、MySQL 严格模式
写崩 1366 / 非严格截 0 错归属。第三批由 `UuidPkMigration` 声明式承载，取代 db_setup 手写双后端实现
收敛为 `UuidPkMigration` 声明式（db_setup._uuid_pk_org_domain_migration）：

- 存量 int 保值（1 → '1' 字符串形态，不重编号不丢行）；
- 哨兵 0/'0'/NULL → ''（''=全局/未归属；MySQL TEXT 列与 0 数值比较会把非数字串
  强转 0 误匹配，'abc'=0 为 TRUE——根因级哨兵更替）；
- uuid 写入 owner_id 可查（混型互查根因消除）；
- 危险 DDL（RENAME/DROP/MODIFY）经 _destructive_ddl 钩子：被拦下 raise 不盖章；
- 可选能力默认关闭，仅显式声明时启用；
- 幂等：二次执行亲和判定命中 TEXT 分支且无混型行 → 零写入。
"""
import os, sqlite3
import importlib
import logging
import pytest

from src.api.db_setup import (
    _uuid_pk_org_domain_migration,
    _ORG_ID_TABLES,
    _ORG_TEXT_COLS,
)
from src.api.uuid_pk_migration import UuidPkMigration


@pytest.fixture(autouse=True)
def _restore_global_db_state():
    """测试体切换 DEVOPS_DB_PATH 并 reload sm/db_setup——teardown 恢复 env 并
    全家族重挂（同 test_account_fk_user_id_text_migration 口径），防污染同进程后续文件。"""
    saved = {k: os.environ.get(k) for k in ("DEVOPS_DB_PATH",)}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    for mod_name in ("src.domains.mgmt.user.db", "src.domains.mgmt.auth.grape_account_db", "src.domains.mgmt.admin.db",
                     "src.domains.mgmt.user.org_db", "src.kernel.persistence.repositories",
                     "src.kernel.persistence.credential_usage_log", "src.api.deps"):
        try:
            importlib.reload(importlib.import_module(mod_name))
        except Exception:
            pass


_UUID = "01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67"


def _legacy_db(tmp_path):
    """模拟存量库：org 域列声明 INTEGER（旧 DDL），int 行 + uuid 行混存，
    含 UNIQUE(org_id, user_id) 与表达式默认值。"""
    p = tmp_path / "legacy_org_domain.db"
    db = sqlite3.connect(str(p))
    c = db.cursor()
    c.execute("""
        CREATE TABLE organization (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(128) NOT NULL,
            slug VARCHAR(64) NOT NULL UNIQUE,
            owner_id INTEGER NOT NULL,
            is_personal INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )""")
    c.execute("""
        CREATE TABLE org_member (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_id INTEGER NOT NULL,
            user_id VARCHAR(36) NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            invited_by INTEGER DEFAULT 0,
            UNIQUE (org_id, user_id)
        )""")
    c.execute("""
        CREATE TABLE managed_repos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_key TEXT NOT NULL,
            org_id INTEGER DEFAULT 0
        )""")
    c.execute("CREATE INDEX idx_mr_org ON managed_repos(org_id)")
    # int 存量行（含哨兵 0）+ uuid 行（混型形态）
    c.execute("INSERT INTO organization (name, slug, owner_id, is_personal) VALUES ('a', 'sa', 1, 1)")
    c.execute(f"INSERT INTO organization (name, slug, owner_id) VALUES ('b', 'sb', '{_UUID}')")
    c.execute("INSERT INTO org_member (org_id, user_id, invited_by) VALUES (1, '1', 0)")
    c.execute(f"INSERT INTO org_member (org_id, user_id, invited_by) VALUES ('{_UUID}', '{_UUID}', 1)")
    c.execute("INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:o/r', 1)")
    c.execute("INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:x/y', 0)")
    c.execute(f"INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:u/v', '{_UUID}')")
    db.commit()
    return db, c


def _decl(c, table, col):
    return next(r[2] for r in c.execute(f"PRAGMA table_info({table})").fetchall()
                if r[1] == col)


def _run(conn):
    """声明式迁移入口：与 db_setup 注册迁移 202611190100 同一对象、同一执行路径。"""
    _uuid_pk_org_domain_migration().run(conn)


class TestOrgDomainTextNormalize:
    def test_mixed_types_exist_before(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        for table, col in (("organization", "id"),
                           ("organization", "owner_id"),
                           ("org_member", "org_id"),
                           ("managed_repos", "org_id")):
            types = dict(c.execute(
                f"SELECT typeof({col}), COUNT(*) FROM {table} GROUP BY 1").fetchall())
            # id 主键纯 int；引用列 int 存量行 + uuid 行混存（INTEGER 亲和落 text）
            expect = {"integer": 2} if col == "id" else (
                {"integer": 2, "text": 1} if (table, col) == ("managed_repos", "org_id")
                else {"integer": 1, "text": 1})
            assert types == expect, f"{table}.{col}: {types}"

    def test_pk_text_and_values_preserved(self, tmp_path):
        """迁移保值：organization.id int 1 → '1'；uuid 写 owner_id 可查。"""
        db, c = _legacy_db(tmp_path)
        _run(db)
        db.commit()
        assert _decl(c, "organization", "id").upper() == "TEXT"
        assert _decl(c, "organization", "owner_id").upper() == "TEXT"
        # 主键保值：'1'/'2' 字符串形态，不重编号
        ids = [r[0] for r in c.execute("SELECT id FROM organization ORDER BY id")]
        assert ids == ["1", "2"], ids
        assert all(isinstance(i, str) for i in ids)
        # uuid 写 owner_id 可查（混型互查根因消除）
        assert c.execute("SELECT slug FROM organization WHERE owner_id=?",
                         (_UUID,)).fetchone()[0] == "sb"
        assert c.execute("SELECT COUNT(*) FROM organization WHERE owner_id='1'").fetchone()[0] == 1
        # org_id 引用列保值 + str 参数命中
        assert _decl(c, "org_member", "org_id").upper() == "TEXT"
        assert _decl(c, "managed_repos", "org_id").upper() == "TEXT"
        assert c.execute("SELECT repo_key FROM managed_repos WHERE org_id='1' "
                         "ORDER BY repo_key").fetchall()[0][0] == "g:o/r"
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
                         (_UUID,)).fetchone()[0] == 1
        # int 参数经 TEXT 亲和自动转换仍命中（老调用方 int 传参不受影响）
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
                         (1,)).fetchone()[0] == 1
        # 索引跨重建不丢
        idx = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='managed_repos'").fetchall()}
        assert "idx_mr_org" in idx
        org_idx = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='organization'").fetchall()}
        assert "sqlite_autoindex_organization_1" in org_idx  # UNIQUE(slug) 跨重建不丢
        # 表达式默认值跨重建不丢（PRAGMA 反推会丢括号，DDL 原文改造才保得住）
        ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='organization'").fetchone()[0]
        assert "datetime('now')" in ddl
        # UNIQUE(org_id, user_id) 复合约束仍在 DDL 里
        member_ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='org_member'").fetchone()[0]
        assert "UNIQUE" in member_ddl.upper()

    def test_sentinel_zero_to_empty_string(self, tmp_path):
        """哨兵归零：org_id=0 / invited_by=0 / owner_id 0 → ''。"""
        db, c = _legacy_db(tmp_path)
        c.execute("INSERT INTO organization (name, slug, owner_id) VALUES ('z', 'sz', 0)")
        c.execute("INSERT INTO org_member (org_id, user_id, invited_by) VALUES (0, '9', 0)")
        db.commit()
        _run(db)
        db.commit()
        # 哨兵行归 ''，且空串字面量可查
        assert c.execute("SELECT COUNT(*) FROM organization WHERE owner_id=''").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=''").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM org_member WHERE org_id='' AND invited_by='' "
                         "AND user_id='9'").fetchone()[0] == 1
        # 哨兵不再以 0/'0' 形态残留
        for table, col in (("organization", "owner_id"),
                            ("org_member", "org_id"),
                            ("org_member", "invited_by"),
                            ("managed_repos", "org_id")):
            assert c.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}='0' OR {col}=0"
                             ).fetchone()[0] == 0, f"{table}.{col} 哨兵残留"

    def test_sentinel_null_to_empty_string(self, tmp_path):
        """哨兵归零（NULL 形态）：可空引用列的 NULL 行 → ''（双后端同口径）。"""
        db, c = _legacy_db(tmp_path)
        c.execute("INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:n/u', NULL)")
        db.commit()
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id IS NULL"
                         ).fetchone()[0] == 1
        _run(db)
        db.commit()
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id IS NULL"
                         ).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id='' "
                         "AND repo_key='g:n/u'").fetchone()[0] == 1

    def test_idempotent_second_run_zero_change(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _run(db)
        db.commit()
        # 二次执行：亲和全 TEXT、无混型行、哨兵已归零 → 零写入（total_changes 增量为 0）
        before = db.total_changes
        _run(db)
        db.commit()
        assert db.total_changes == before, "二次启动应零数据写入"
        total = sum(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in ("organization", "org_member", "managed_repos"))
        assert total == 7
        assert _decl(c, "organization", "id").upper() == "TEXT"
        assert _decl(c, "managed_repos", "org_id").upper() == "TEXT"

    def test_second_run_issues_no_write_statement(self, tmp_path):
        """二次启动零写入的行为锁：无匹配行的 UPDATE 不增 total_changes，
        故须直接看执行期语句——重跑不得出现任何写语句。"""
        db, c = _legacy_db(tmp_path)
        _run(db)
        db.commit()
        traced = []
        db.set_trace_callback(traced.append)
        try:
            _run(db)
            db.commit()
        finally:
            db.set_trace_callback(None)
        writes = [s for s in traced if s.strip().upper().startswith(
            ("UPDATE", "INSERT", "DELETE", "ALTER", "DROP", "CREATE"))]
        assert not writes, writes

    def test_missing_tables_and_cols_skipped(self, tmp_path):
        """空库（表不存在）不报错零改动。"""
        db = sqlite3.connect(str(tmp_path / "empty.db"))
        before = db.total_changes
        _run(db)
        db.commit()
        assert db.total_changes == before

    def test_enum_covers_org_tables(self):
        """清单完整性：3 张 org 表 + 13 张核心表 org_id 全量在列（声明式声明点锁定）。"""
        mig = _uuid_pk_org_domain_migration()
        required = {
            ("organization", "owner_id"),
            ("org_member", "org_id"), ("org_member", "invited_by"),
            ("org_invitation", "org_id"), ("org_invitation", "inviter_id"),
            # 组织下派/上下文表：存量库旧 DDL 为 INTEGER org_id
            ("grape_t_org_dispatch", "org_id"), ("grape_t_org_context", "org_id"),
            *[(t, "org_id") for t in _ORG_ID_TABLES],
        }
        assert set(mig.sqlite_text_affinity_cols) == required
        assert set(mig.sentinel_rewrite_cols) == required
        assert set(_ORG_TEXT_COLS) == required
        assert len(_ORG_ID_TABLES) == 13
        # MySQL 目标型口径：主键/唯一键成员 VARCHAR(36)（TEXT 不能进索引/主键 1170），
        # 核心表 org_id 用 TEXT（与全新库 ADD COLUMN org_id TEXT 一致）
        mysql_types = {(t, c): tgt for t, c, tgt in mig.mysql_col_types}
        for pair in (("organization", "id"), ("organization", "owner_id"),
                     ("org_member", "org_id"), ("org_member", "invited_by"),
                     ("org_invitation", "org_id"), ("org_invitation", "inviter_id")):
            assert mysql_types[pair] == "VARCHAR(36)", pair
        for t in _ORG_ID_TABLES:
            assert mysql_types[(t, "org_id")] == "TEXT", t
        for t in ("grape_t_org_dispatch", "grape_t_org_context"):
            assert mysql_types[(t, "org_id")] == "TEXT", t
        # 危险 DDL 钩子必须接入 db_setup._destructive_ddl（cleanup 门槛）
        from src.api import db_setup as _ds
        assert mig.destructive_ddl_hook == _ds._destructive_ddl
        # 运行时兜底补列 DDL 必须声明 TEXT 哨兵 ''（隔离环境建不齐可选表，用源码守卫）
        import inspect
        assert "_ensure_column(c, table, \"org_id\", \"TEXT DEFAULT ''\")" \
            in inspect.getsource(_ds._migrate_add_org_id_columns)


class TestNewCapabilitiesDefaultOff:
    """可选能力默认关闭：不带新参数的 UuidPkMigration 不做哨兵改写/引用列亲和
    归一/危险 DDL 钩子，只走主键重建。"""

    def test_default_params_empty(self):
        mig = UuidPkMigration(pk_table="organization")
        assert mig.sentinel_rewrite_cols == ()
        assert mig.sqlite_text_affinity_cols == ()
        assert mig.mysql_col_types == ()
        assert mig.destructive_ddl_hook is None

    def test_default_off_no_sentinel_no_affinity(self, tmp_path):
        """默认关闭：只走主键重建，引用列/哨兵原样不动。"""
        db, c = _legacy_db(tmp_path)
        UuidPkMigration(pk_table="organization").run(db)
        db.commit()
        # 主键重建照旧（id TEXT PK）
        assert _decl(c, "organization", "id").upper() == "TEXT"
        # 引用列不做亲和归一、哨兵不改写
        assert _decl(c, "org_member", "org_id").upper() == "INTEGER"
        assert _decl(c, "managed_repos", "org_id").upper() == "INTEGER"
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=0"
                         ).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM org_member WHERE invited_by=0"
                         ).fetchone()[0] == 1
        # owner_id 也不随主键重建改亲和（仅显式声明 sqlite_text_affinity_cols 才改）
        assert _decl(c, "organization", "owner_id").upper() == "INTEGER"


class TestDestructiveDdlHook:
    """危险 DDL 钩子：SQLite RENAME/DROP 统一过钩子；
    被拦下（返回 False）→ raise 不盖章且数据零改动；钩子异常向上传播。"""

    @staticmethod
    def _declared():
        """与 org 域声明同参数，但钩子可注入。"""
        from src.api import db_setup as _ds
        cols = tuple(_ds._uuid_pk_org_domain_migration().sqlite_text_affinity_cols)
        types = tuple(_ds._uuid_pk_org_domain_migration().mysql_col_types)

        def build(hook):
            return UuidPkMigration(
                pk_table="organization",
                sqlite_text_affinity_cols=cols,
                sentinel_rewrite_cols=cols,
                mysql_col_types=types,
                destructive_ddl_hook=hook,
            )
        return build

    def test_hook_routes_rename_and_drop(self, tmp_path):
        """执行路径证明：RENAME 与 DROP TABLE 语句均经钩子下发。"""
        db, c = _legacy_db(tmp_path)
        seen = []

        def recording_hook(c_, ddl, kind_hint="cleanup"):
            seen.append((kind_hint, ddl))
            c_.execute(ddl)
            return True
        build = self._declared()
        build(recording_hook).run(db)
        db.commit()
        assert any("RENAME TO" in ddl and kind == "cleanup" for kind, ddl in seen), seen
        assert any("DROP TABLE" in ddl and kind == "cleanup" for kind, ddl in seen), seen
        assert _decl(c, "organization", "id").upper() == "TEXT"

    def test_hook_blocked_raises_and_keeps_data(self, tmp_path):
        """被 cleanup 门槛拦下（返回 False）→ raise（不盖章）；且旧表原样。"""
        db, c = _legacy_db(tmp_path)
        build = self._declared()
        with pytest.raises(RuntimeError, match="门槛拦下|cleanup"):
            build(lambda c_, ddl, kind_hint="cleanup": False).run(db)
        db.rollback()
        # 旧表原样：主键未重建（RENAME 未执行），数据未动
        assert _decl(c, "organization", "id").upper() == "INTEGER"
        assert c.execute("SELECT COUNT(*) FROM organization").fetchone()[0] == 2
        assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE "
                         "'%uuidmig_old%'").fetchone()[0] == 0

    def test_hook_exception_propagates(self, tmp_path):
        """钩子异常向上传播：不吞错、不误报成功（执行器据此不盖章）。"""
        db, c = _legacy_db(tmp_path)
        build = self._declared()

        def exploding_hook(c_, ddl, kind_hint="cleanup"):
            raise RuntimeError("mdl timeout boom")
        with pytest.raises(RuntimeError, match="mdl timeout boom"):
            build(exploding_hook).run(db)


class TestNoZeroSentinelLiterals:
    """MySQL 强转根因防回归：TEXT 列与 0 数值比较会把非数字串强转 0 误匹配
    （'abc'=0 TRUE）。本批文件范围内所有 org 哨兵 SQL 字面量必须是 ''，禁止
    `org_id=0` / `org_id = 0` / `org_id > 0` 形态回潮。"""

    _FILES = ("src/api/db_setup.py", "src/domains/mgmt/user/org_db.py",
              "src/api/org_context.py", "src/api/deps.py")
    _BAD = ("org_id=0", "org_id = 0", "org_id > 0", "org_id>0",
            "invited_by=0", "inviter_id=0", "owner_id=0")

    def test_no_zero_sentinel_in_sql(self):
        import re
        offenders = []
        for path in self._FILES:
            src = open(path, encoding="utf-8").read()
            for pat in self._BAD:
                for m in re.finditer(re.escape(pat), src):
                    line = src.count("\n", 0, m.start()) + 1
                    offenders.append(f"{path}:{line}: {pat}")
        assert not offenders, f"哨兵字面量 0 回潮（MySQL TEXT 列强转误匹配根因）: {offenders}"


def test_new_ddl_declares_text(tmp_path, monkeypatch):
    """行为锁：init_database 后 org 域全部清单列 PRAGMA 亲和即 TEXT/VARCHAR（新装零迁移）。"""
    import sys
    sys.path.insert(0, ".")
    monkeypatch.setenv("DEVOPS_DB_PATH", str(tmp_path / "fresh.db"))
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    # 可选表 org_id 列由运行时幂等迁移补齐（init 期部分表未建会跳过），显式补跑一次
    db_setup._migrate_add_org_id_columns()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        bad = []
        for table, col in _uuid_pk_org_domain_migration().sqlite_text_affinity_cols:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols:
                continue  # 未在本库建的可选表由运行时迁移 _migrate_add_org_id_columns 兜底
            decl = next((r[2] or "" for r in cols if r[1] == col), None)
            if decl is None:
                # 可选核心表在本隔离环境未建（legacy schema 未跑），org_id 由
                # _migrate_add_org_id_columns 运行时兜底——形态由 DDL 字面量守卫覆盖
                continue
            elif decl.strip().upper() != "TEXT" and not decl.strip().upper().startswith("VARCHAR"):
                bad.append(f"{table}.{col}: {decl}")
        # organization.id 主键 TEXT
        decl_id = _decl(c, "organization", "id")
        assert decl_id.strip().upper() == "TEXT", decl_id
    assert not bad, f"新 DDL 未字符串亲和化: {bad}"
    # 全新库迁移三态自检行已达标 → 零数据写入
    before = db.total_changes
    _uuid_pk_org_domain_migration().run(db)
    with db_lock:
        db.commit()
    assert db.total_changes == before, "全新库迁移自检应零写入"


def _mk_sqlite(tmp_path, table="runtime_credentials", org_decl="INTEGER", name="orgfn.db"):
    """最小 sqlite 库：一张 org_id 列（亲和可指定）的核心表。"""
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / name))
    conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, org_id {org_decl})")
    conn.commit()
    return conn


def _bind(monkeypatch, conn):
    from src.api import db_setup
    from src.kernel import session_manager
    monkeypatch.setattr(db_setup, "db", conn)
    monkeypatch.setattr(session_manager, "db", conn)
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "sqlite")
    return db_setup


def test_registered_fn_refuses_to_stamp_when_columns_stay_numeric(tmp_path, monkeypatch):
    """注册式迁移的转换后自查：仍有数值列 → ERROR + raise（执行器据此不盖章）。

    这条守卫必须挂在 `_fn_normalize_org_domain_text`：`_migrate_add_org_id_columns()`
    只在列缺失时补列，存量库启动时根本不执行，兜不住「转换没生效」；同时也兜住
    `_destructive_ddl()` 对非 MDL 异常 fail-open 的问题。
    """
    from src.api import db_setup
    conn = _mk_sqlite(tmp_path)
    _bind(monkeypatch, conn)

    class _NoopMigration:
        def run(self, conn=None):
            return None

    # 模拟「转换函数没生效」：列保持 INT，不给它机会重建
    monkeypatch.setattr(db_setup, "_uuid_pk_org_domain_migration", lambda: _NoopMigration())
    errors = []

    class _H(logging.Handler):
        def emit(self, rec):
            if rec.levelname == "ERROR":
                errors.append(rec.getMessage())

    h = _H()
    db_setup.log.addHandler(h)
    old = db_setup.log.level
    db_setup.log.setLevel(logging.INFO)
    try:
        with pytest.raises(RuntimeError) as ei:
            db_setup._fn_normalize_org_domain_text()
    finally:
        db_setup.log.removeHandler(h)
        db_setup.log.setLevel(old)
        conn.close()
    assert "runtime_credentials" in str(ei.value)
    assert errors and "仍有数值列" in errors[-1]


def test_registered_fn_stamps_after_real_conversion(tmp_path, monkeypatch):
    """真转换路径不抛错（sqlite 整表重建把 org_id 改为 TEXT 亲和）。"""
    from src.api import db_setup
    conn = _mk_sqlite(tmp_path)
    _bind(monkeypatch, conn)
    db_setup._fn_normalize_org_domain_text()
    decl = next((r[2] for r in conn.execute("PRAGMA table_info(runtime_credentials)")
                 if r[1] == "org_id"), "")
    assert decl.strip().upper() == "TEXT", decl
    conn.close()


def test_sqlite_legacy_migration_uses_declarative_and_skips_mysql(tmp_path, monkeypatch):
    """202611183007（SQLite 专用老号）同样走声明式对象；MySQL 后端直接返回。

    该老号已在各环境盖章，删号会让它永久跳过——保留登记，执行体改为声明式。
    """
    from src.api import db_setup
    conn = _mk_sqlite(tmp_path)
    _bind(monkeypatch, conn)
    db_setup._fn_normalize_org_domain_text_sqlite()
    decl = next((r[2] for r in conn.execute("PRAGMA table_info(runtime_credentials)")
                 if r[1] == "org_id"), "")
    assert decl.strip().upper() == "TEXT", decl
    conn.close()
    # MySQL 后端：历史迁移已盖章，直接返回、零改动
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    conn2 = _mk_sqlite(tmp_path, name="orgfn_ms.db")
    monkeypatch.setattr(db_setup, "db", conn2)
    db_setup._fn_normalize_org_domain_text_sqlite()
    decl2 = next((r[2] for r in conn2.execute("PRAGMA table_info(runtime_credentials)")
                  if r[1] == "org_id"), "")
    assert decl2.strip().upper() == "INTEGER", decl2
    conn2.close()


class _ScriptedCursor:
    """最小游标替身：按 SQL 内容返回预设行，并记录执行过的语句。

    用于在没有 MySQL 的环境里验证「先判 TABLE_TYPE、再谈 ALTER」的分支顺序
    （无 MySQL 环境下的常驻护栏；真库行为由 test_org_id_mysql_widen 的 gated
    用例覆盖）。
    """

    def __init__(self, table_types, column_rows=None, recheck_row=("varchar", 191)):
        self.table_types = table_types       # {table_name: "VIEW"|"BASE TABLE"}
        self.column_rows = column_rows or {}  # {(table, col): (IS_NULLABLE, DATA_TYPE, MAXLEN, DEFAULT)}
        self.recheck_row = recheck_row        # MODIFY 后复检返回 (DATA_TYPE, CHARACTER_MAXIMUM_LENGTH)
        self.sql = []
        self.executed = []                    # [(规范化 sql, params)] 逐条记录（含 UPSERT 参数）
        self.rowcount = 0
        self._rows = []

    def execute(self, sql, params=None):
        norm = " ".join(sql.split())
        self.sql.append(norm)
        self.executed.append((norm, params))
        self._rows = []
        if "FROM information_schema.TABLES" in sql:
            t = (params or (None,))[0]
            tt = self.table_types.get(t)
            self._rows = [(tt,)] if tt else []
        elif "information_schema.columns" in sql and "IS_NULLABLE" in sql:
            key = tuple((params or (None, None))[:2])
            row = self.column_rows.get(key, ("YES", "int", None, "0"))
            self._rows = [row]                      # 存量 int 列（可覆写）
        elif "information_schema.columns" in sql and "CHARACTER_MAXIMUM_LENGTH" in sql:
            self._rows = [self.recheck_row]         # 类型复检
        elif "information_schema.columns" in sql:
            self._rows = [("int",)]                 # 列存在性探测
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _ScriptedConn:
    def __init__(self, cursor):
        self._c = cursor

    def cursor(self):
        return self._c

    def commit(self):
        pass


def test_cross_domain_view_never_reaches_alter(monkeypatch):
    """非基表必须在 ALTER/UPDATE 之前被跳过（无 MySQL 也能跑）。

    三库拓扑下非 owner 域库里这张表是跨域可更新视图：ALTER 必 1346/1347，
    UPDATE 会穿透改写别域基表。锚点是「TABLE_TYPE 探测发生在任何写语句之前」。
    """
    from src.api import db_setup

    cur = _ScriptedCursor({t: "VIEW" for t in db_setup._ORG_ID_TABLES})
    cur.table_types.update({"organization": "VIEW", "org_member": "VIEW",
                            "org_invitation": "VIEW"})
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    monkeypatch.setattr(db_setup, "_destructive_ddl",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("视图路径不该走到 _destructive_ddl")))
    db_setup._uuid_pk_org_domain_migration().run(_ScriptedConn(cur))
    assert cur.sql, "至少应探测过一次 TABLE_TYPE"
    assert not [s for s in cur.sql if s.upper().startswith(("ALTER", "UPDATE"))], cur.sql


def test_cleanup_gate_rejection_blocks_stamping(monkeypatch):
    """危险 DDL 被 cleanup 门槛拦下时必须 raise（不盖章），不能静默放过。

    三库蓝绿共存期：落后实例（自身版本 < meta.min_code_version）不该做 MODIFY；
    但「跳过」必须让执行器不盖章，否则版本号被盖死、列永远停在 INT。
    """
    from src.api import db_setup

    cur = _ScriptedCursor({t: "BASE TABLE" for t in db_setup._ORG_ID_TABLES})
    cur.table_types.update({"organization": "BASE TABLE", "org_member": "BASE TABLE",
                            "org_invitation": "BASE TABLE"})
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    monkeypatch.setattr(db_setup, "_destructive_ddl", lambda *a, **k: False)
    with pytest.raises(RuntimeError) as ei:
        db_setup._uuid_pk_org_domain_migration().run(_ScriptedConn(cur))
    assert "cleanup 门槛" in str(ei.value)
    assert not [s for s in cur.sql if s.upper().startswith(("ALTER", "UPDATE"))], cur.sql


def test_mysql_backend_dispatches_to_mysql_path(monkeypatch):
    """MySQL 后端必须分流到 `_run_mysql`（不是 SQLite 的 PRAGMA 重建路径）。

    回归锚点：SQLite 路径（PRAGMA / sqlite_master）在 MySQL 上直接 1064，升级库的
    org_id 会停在 INT，新代码写 '' 哨兵时报
    (1366, "Incorrect integer value: '' for column 'org_id'")。这里只锁「分流」，
    真类型转换由 tests/kernel/test_org_id_mysql_widen.py 在真 MySQL 上验。
    """
    from src.api import db_setup
    from src.kernel import mysql_compat

    seen = {}

    def _fake_mysql(self, conn):
        seen["conn"] = conn

    monkeypatch.setattr(mysql_compat, "get_db_backend", lambda: "mysql")
    monkeypatch.setattr(UuidPkMigration, "_run_mysql", _fake_mysql)
    sentinel = object()
    db_setup._uuid_pk_org_domain_migration().run(sentinel)
    assert seen["conn"] is sentinel


def test_cleanup_gate_blocks_modify_before_ddl_and_skips_stamp(monkeypatch):
    """行为锁：cleanup 门槛拦下 → raise → 本次不盖章（无真 MySQL 也能跑）。

    蓝绿共存期的落后实例（自身版本 < meta.min_code_version）：`_destructive_ddl()`
    的 False 分支必须让声明式迁移在**任何写语句之前** raise，执行器以「fn 抛错 =
    不盖章」为约定吞掉异常——否则 INT 列被盖章掩埋，下次启动不再重试，org_id 永远
    停在 INT（'' 哨兵报 1366）。锚点：
    ① raise 文案点名 cleanup 门槛/不盖章（区别于数值列自查）；
    ② 注册式迁移整链执行后盖章表无 202611190100（异常被执行器吞掉）；
    ③ 拦截前只有 information_schema 只读探测（先判门槛后 DDL）。
    """
    from src.api import db_setup
    from src.api.db_setup import Migration

    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    # 走真实 _destructive_ddl 的 False 分支（门槛拦截），而非整体 stub 它
    monkeypatch.setattr(db_setup, "_cleanup_gate_passed", lambda: False)

    # ①+③ 拦截路径：首列（organization.id）探测为 INT 基表列 → 门槛拦下 → raise
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)})
    with pytest.raises(RuntimeError) as ei:
        db_setup._uuid_pk_org_domain_migration().run(_ScriptedConn(cur))
    msg = str(ei.value)
    assert "被 cleanup 门槛拦下" in msg
    assert "不盖章" in msg
    assert "仍有数值列" not in msg
    # ③ 拦截前只有只读探测：DDL（ALTER/MODIFY）与写语句零执行
    assert cur.executed, "应先做 TABLE_TYPE/列型探测"
    assert not [s for s, _ in cur.executed
                if "ALTER" in s.upper() or "MODIFY" in s.upper()], cur.sql
    for s, _ in cur.executed:
        assert s.upper().startswith("SELECT") and "information_schema" in s.lower(), s

    # ② 注册式迁移整链：同一 fn 抛错 → 执行器吞掉 → 盖章表无该版本
    cur2 = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)})
    conn2 = _ScriptedConn(cur2)
    monkeypatch.setattr(db_setup, "db", conn2)
    registry = [Migration(
        version=db_setup._ORG_TEXT_MIGRATION_VERSION,
        name="d105-org-domain-text-normalize",
        kind="safe",
        fn=db_setup._fn_normalize_org_domain_text,
        domains=("mgmt", "runtime"),
    )]
    # 不抛错即为执行器吞掉异常；盖章 UPSERT（INSERT OR REPLACE INTO
    # grape_t_schema_migrations）参数中不得出现该版本号
    db_setup._run_migrations_with_conn(conn2, registry=registry, allow_legacy=False)
    stamped = [p for s, p in cur2.executed
               if s.upper().startswith("INSERT") and p
               and db_setup._ORG_TEXT_MIGRATION_VERSION in p]
    assert not stamped, f"门槛拦截后不得盖章: {stamped}"
    assert not [s for s, _ in cur2.executed
                if "ALTER" in s.upper() or "MODIFY" in s.upper()], cur2.sql

def test_mysql_explicit_varchar_shorter_than_36_is_widened(monkeypatch):
    """主键/唯一键成员存量 VARCHAR(<36) 必须 MODIFY——否则 UUID 静默截断。"""
    from src.api.uuid_pk_migration import UuidPkMigration
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "varchar", 10, None)},
        recheck_row=("varchar", 36))
    UuidPkMigration(
        pk_table="organization",
        mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
    ).run(_ScriptedConn(cur))
    assert [s for s in cur.sql
            if s.upper().startswith("ALTER TABLE ORGANIZATION MODIFY ID VARCHAR(36)")], cur.sql


def test_mysql_explicit_varchar_36_is_skipped(monkeypatch):
    """存量 VARCHAR(36) 已达标：不重复 MODIFY（幂等）。"""
    from src.api.uuid_pk_migration import UuidPkMigration
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "varchar", 36, None)},
        recheck_row=("varchar", 36))
    UuidPkMigration(
        pk_table="organization",
        mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
    ).run(_ScriptedConn(cur))
    assert not [s for s in cur.sql if s.upper().startswith("ALTER TABLE")], cur.sql


def test_undeclared_capabilities_keep_legacy_pk_criterion(tmp_path):
    """未声明可选能力的迁移沿用 DDL 含 AUTOINCREMENT 判据，不重建裸 INTEGER PK。"""
    db = sqlite3.connect(str(tmp_path / "legacy_bare.db"))
    c = db.cursor()
    c.execute("CREATE TABLE grape_accounts (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO grape_accounts (id, name) VALUES (1, 'a')")
    db.commit()
    before = db.total_changes
    UuidPkMigration(pk_table="grape_accounts").run(db)
    db.commit()
    assert _decl(c, "grape_accounts", "id").upper() == "INTEGER"
    assert db.total_changes == before


def test_declared_capabilities_rebuild_bare_integer_pk(tmp_path):
    """声明可选能力的迁移按 PRAGMA 主键列声明判定，裸 INTEGER PK 老表同样重建。"""
    db = sqlite3.connect(str(tmp_path / "declared_bare.db"))
    c = db.cursor()
    c.execute("CREATE TABLE organization (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO organization (id, name) VALUES (1, 'a')")
    db.commit()
    UuidPkMigration(
        pk_table="organization",
        sqlite_text_affinity_cols=(("organization", "id"),),
    ).run(db)
    db.commit()
    assert _decl(c, "organization", "id").upper() == "TEXT"
    assert c.execute("SELECT id FROM organization").fetchone()[0] == "1"


def test_mysql_hook_exception_propagates(monkeypatch):
    """MySQL 侧钩子异常向上传播：不吞错、不误报转换成功（执行器据此不盖章）。"""
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)})

    def exploding_hook(c_, ddl, kind_hint="cleanup"):
        raise RuntimeError("mdl timeout boom")

    with pytest.raises(RuntimeError, match="mdl timeout boom"):
        UuidPkMigration(
            pk_table="organization",
            mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
            destructive_ddl_hook=exploding_hook,
        ).run(_ScriptedConn(cur))
    assert not [s for s in cur.sql if s.upper().startswith("ALTER")], cur.sql


def test_mysql_dangerous_ddl_falls_back_to_cleanup_gate(monkeypatch):
    """未注入钩子时 MySQL MODIFY 同样经 `db_setup._destructive_ddl` 下发。"""
    from src.api import db_setup
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    seen = []

    def recording(c_, ddl, kind_hint="cleanup"):
        seen.append((kind_hint, ddl))
        c_.execute(ddl)
        return True

    monkeypatch.setattr(db_setup, "_destructive_ddl", recording)
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)},
        recheck_row=("varchar", 36))
    UuidPkMigration(
        pk_table="organization",
        mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
    ).run(_ScriptedConn(cur))
    assert any(kind == "cleanup" and "MODIFY id VARCHAR(36)" in ddl
               for kind, ddl in seen), seen
