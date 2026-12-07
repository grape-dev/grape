"""Issue #5182 B 验收：迁移 202611260012 在 **真 MySQL 8** 上的启动契约（opt-in）。

为什么必须真库：同单 SQLite 用例（`tests/runtime/test_issue_5182_agent_run_index_migration.py`）
与 fake-raw-cursor 用例（`tests/kernel/test_issue_5182_create_index_virtual_sql.py`）都
证明不了线上缺陷——`CREATE INDEX IF NOT EXISTS` 是 MariaDB 方言，MySQL 8 解析即
1064；异常被迁移吞掉后**永不盖章**，两反查索引始终缺失，`GET /api/runs/{run_id}`
恒全表扫描。只有真 MySQL 8 的解析器/`information_schema` 才能给出「不报 1064」与
「版本行盖章」的证据。

设计纪律同 `tests/runtime/test_issue_3580_inbox_mysql.py`：默认 **skip**，只有显式给出
`GRAPE_TEST_MYSQL_DSN`（可随意清空的**专用测试库**）才跑，CI 由 mysql:8.0 service 注入。
用例只 DROP/CREATE 自己的三张表（agent_tasks / takeover_sessions /
grape_t_schema_migrations），不 DROP 库、不碰应用库。
"""
from __future__ import annotations

import os
import threading
from urllib.parse import unquote, urlparse

import pytest

_DSN = os.environ.get("GRAPE_TEST_MYSQL_DSN", "").strip()

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="GRAPE_TEST_MYSQL_DSN 未设置：本用例需要隔离的 MySQL 8（CI 用 service 注入）",
)

_TABLES = ("agent_tasks", "takeover_sessions", "grape_t_schema_migrations")
_MIG_VERSION = "202611260012"
_INDEXES = (
    ("idx_agent_tasks_run_id", "agent_tasks"),
    ("idx_takeover_sessions_run_id", "takeover_sessions"),
)


def _dsn_parts(dsn: str) -> dict:
    u = urlparse(dsn)
    if u.scheme != "mysql" or not u.hostname or not u.path.strip("/"):
        raise pytest.skip(f"GRAPE_TEST_MYSQL_DSN 非法: {dsn!r}")
    return {
        "host": u.hostname,
        "port": u.port or 3306,
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": u.path.strip("/"),
    }


@pytest.fixture()
def mysql_db(monkeypatch):
    """隔离 MySQL 8：清表 → 建最小基线两表 → 把迁移依赖的 db_pair/后端判定指过来。"""
    from src.kernel.mysql_compat import MySQLCompatDB
    from src.kernel import owner_db
    import src.api.db_setup as ds

    db = MySQLCompatDB(charset="utf8mb4", **_dsn_parts(_DSN))
    lock = threading.RLock()

    # 生产 MySQL 部署里 _mysql_backend() 为真：_index_present/_ensure_column 走
    # information_schema + ALGORITHM=INSTANT。测试环境无 DEVOPS_DB 配置，显式置真。
    monkeypatch.setattr(ds, "_mysql_backend", lambda: True)
    # 迁移内部 `from src.kernel.owner_db import db_pair` 在调用时解析 → 指向隔离库。
    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (db, lock))
    # 执行器每条迁移前对「全局 db」下发 SET SESSION，与隔离连接无关，跳过。
    monkeypatch.setattr(ds, "_ensure_migration_session_lock_timeout",
                        lambda *a, **k: None)

    c = db.cursor()
    for t in _TABLES:
        c.execute(f"DROP TABLE IF EXISTS {t}")
    db.commit()

    version = c.execute("SELECT VERSION()").fetchone()[0]
    if not str(version).startswith("8.") or "mariadb" in str(version).lower():
        pytest.skip(f"本用例需要 MySQL 8（MariaDB 支持 IF NOT EXISTS，测不出缺陷）: {version}")

    # 基线表：只含迁移之外的列。列形态与线上建表一致（id 文本 + 事件序号）。
    c.execute(
        "CREATE TABLE agent_tasks ("
        " id VARCHAR(64) PRIMARY KEY,"
        " event_seq BIGINT DEFAULT 0,"
        " status VARCHAR(32) DEFAULT '',"
        " updated_at DATETIME NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    c.execute(
        "CREATE TABLE takeover_sessions ("
        " id VARCHAR(64) PRIMARY KEY,"
        " issue_id VARCHAR(64) DEFAULT '',"
        " created_at DATETIME NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    c.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        " version VARCHAR(32) NOT NULL,"
        " name VARCHAR(128) NOT NULL,"
        " kind VARCHAR(16) NOT NULL,"
        " applied_at DATETIME NOT NULL,"
        " duration_ms INT DEFAULT 0,"
        " checksum VARCHAR(64) DEFAULT NULL,"
        " PRIMARY KEY (version)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    db.commit()

    yield db

    c = db.cursor()
    for t in _TABLES:
        try:
            c.execute(f"DROP TABLE IF EXISTS {t}")
            db.commit()
        except Exception:  # noqa: BLE001 - 清理失败不掩盖测试结论
            db.rollback()
    db.close()


def _read(db, sql, params=None):
    c = db.cursor()
    c.execute(sql, params or ())
    rows = c.fetchall()
    db.commit()  # 默认 REPEATABLE READ：读完提交才看到别的会话写入
    return rows


def _index_columns(db, table: str) -> dict:
    """{index_name: [column, ...]}（information_schema.statistics 实测）。"""
    rows = _read(
        db,
        "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s ORDER BY SEQ_IN_INDEX",
        (table,),
    )
    out: dict = {}
    for name, col in rows:
        out.setdefault(name, []).append(col)
    return out


def _ledger_rows(db) -> list:
    return _read(
        db,
        "SELECT version, name, kind FROM grape_t_schema_migrations WHERE version=%s",
        (_MIG_VERSION,),
    )


def test_fresh_db_creates_indexes_and_post_check_passes(mysql_db):
    """全新库首启：判存建索引（不是 IF NOT EXISTS）→ post_check 通过 → 盖章。

    旧实现（`CREATE INDEX IF NOT EXISTS`）在本用例第一步就抛 1064，这正是线上
    「永不盖章」的根因，所以「不抛」本身就是 1064 回归断言。
    """
    from src.domains.runtime.migrations import agent_run_columns as mig

    mig.add_agent_run_columns(conn=mysql_db)
    mig.verify_agent_run_columns(conn=mysql_db)  # 不抛 = post_check 通过

    for idx, table in _INDEXES:
        cols = _index_columns(mysql_db, table)
        assert idx in cols, cols
        assert cols[idx] == ["run_id"], cols[idx]

    # 三列也已落地（列与索引同迁移）
    rows = _read(
        mysql_db,
        "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND (TABLE_NAME, COLUMN_NAME) IN "
        "(('agent_tasks','run_id'),('agent_tasks','generation'),"
        " ('takeover_sessions','run_id'))",
    )
    assert len(rows) == 3, rows


def test_second_startup_is_idempotent(mysql_db):
    """连续两次启动（迁移 fn 会重跑）：不重复建索引、不报错、post_check 仍通过。"""
    from src.domains.runtime.migrations import agent_run_columns as mig

    mig.add_agent_run_columns(conn=mysql_db)
    mig.add_agent_run_columns(conn=mysql_db)  # 幂等：判存命中 → skip

    for idx, table in _INDEXES:
        cols = _index_columns(mysql_db, table)
        assert cols[idx] == ["run_id"], cols[idx]
    mig.verify_agent_run_columns(conn=mysql_db)


def test_upgrade_db_columns_landed_indexes_missing_converges(mysql_db):
    """存量事故库形态：三列已在、两索引缺、台账未盖章 → 升级启动补索引并盖章。

    线上事故库正是 MySQL DDL 非事务留下的这个中间态；post_check 必须判「缺索引」
    不盖章（本次缺陷后果链），fn 重跑后收敛。
    """
    from src.domains.runtime.migrations import agent_run_columns as mig

    mig.add_agent_run_columns(conn=mysql_db)
    c = mysql_db.cursor()
    for idx, table in _INDEXES:
        c.execute(f"DROP INDEX {idx} ON {table}")
    mysql_db.commit()

    with pytest.raises(RuntimeError) as exc:
        mig.verify_agent_run_columns(conn=mysql_db)
    assert "缺索引" in str(exc.value)

    mig.add_agent_run_columns(conn=mysql_db)  # 列已存在 → 只补索引
    mig.verify_agent_run_columns(conn=mysql_db)


def test_version_row_stamped_and_restart_runs_nothing(mysql_db):
    """执行器口径：post_check 通过才盖章；第二次启动 0 pending、台账仍只有一行。"""
    import src.api.db_setup as ds
    from src.domains.runtime.migrations import agent_run_columns as mig

    # 单库测试环境：不做三库域过滤（CI 进程角色可能映射成 mgmt，会把 runtime 条目滤掉）
    ds_filter = ds.filter_migration_registry
    ds.filter_migration_registry = lambda reg: list(reg or [])
    try:
        entry = ds.Migration(
            version=_MIG_VERSION,
            name="issue4362-agent-run-columns",
            kind="safe",
            fn=mig.add_agent_run_columns,
            domains=("runtime",),
            post_check=mig.verify_agent_run_columns,
        )
        ds._run_migrations_with_conn(mysql_db, registry=[entry], allow_legacy=False)

        rows = _ledger_rows(mysql_db)
        assert rows and rows[0][0] == _MIG_VERSION, rows
        assert rows[0][2] == "safe", rows
        for idx, table in _INDEXES:
            assert _index_columns(mysql_db, table)[idx] == ["run_id"]

        # 第二次启动：台账已盖章 → 0 pending，不得重跑 fn（不抛、索引仍唯一）
        ds._run_migrations_with_conn(mysql_db, registry=[entry], allow_legacy=False)
        assert len(_ledger_rows(mysql_db)) == 1
        for idx, table in _INDEXES:
            assert _index_columns(mysql_db, table)[idx] == ["run_id"]
    finally:
        ds.filter_migration_registry = ds_filter