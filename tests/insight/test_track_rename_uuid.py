"""迁移 202611300013（obs_track_* → grape_t_obs_track_* + UUID 主键）的回归。

外部审查（双轨 CS8-02 / 架构 Info-4）指出的风险：这是本 PR 唯一的破坏性迁移
（DROP TABLE ×7 + uuid5 主键派生 + repo_dim_id 整数→UUID 换码 + 幂等重试），
却没有用例；且**最早一版旧表没有 `node_kind` 列**，写死列清单会让存量库上的
`SELECT ... node_kind` 直接 1054、迁移永不盖章。

本用例就用「最早版旧 schema」做输入，验证：
1. 旧表存在、缺 node_kind 也能搬完（按列存在性裁剪）；
2. 新表落位、7 张旧表被 DROP、行数与换码正确（repo_dim_id → uuid5）；
3. 复跑幂等：第二次 moved == 0，不报错、不再 DROP。
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.api import db_setup as _ds  # noqa: E402
from src.domains.insight.migrations import track_rename_uuid as mig  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

LEGACY_DDL = (
    # dim_repo / catalog 的旧主键不是 id（迁移里有 _LEGACY_PK 映射）
    "CREATE TABLE obs_track_dim_repo (repo_dim_id INTEGER PRIMARY KEY, repo_key TEXT, "
    "org_id TEXT, created_at TEXT)",
    "CREATE TABLE obs_track_dim_node (id INTEGER PRIMARY KEY, app_id TEXT, raw_node TEXT, "
    "node_kind TEXT, updated_at TEXT)",
    "CREATE TABLE obs_track_event_catalog (name TEXT PRIMARY KEY, type TEXT, owner TEXT, "
    "schema_json TEXT, status TEXT, since TEXT, description TEXT)",
    # 最早版：没有 node_kind
    "CREATE TABLE obs_track_event (id INTEGER PRIMARY KEY, event_id TEXT, day TEXT, name TEXT, "
    "type TEXT, app_id TEXT, app_version TEXT, channel TEXT, user_id TEXT, org_id TEXT, "
    "device_id TEXT, session_id TEXT, page_id TEXT, repo_dim_id INTEGER, anon INTEGER, "
    "props_json TEXT, sample_rate REAL, client_ts INTEGER, server_ts INTEGER, ip_hash TEXT, "
    "source TEXT)",
    "CREATE TABLE obs_track_uv_day (id INTEGER PRIMARY KEY, day TEXT, dim_type TEXT, "
    "dim_value TEXT, distinct_id TEXT, first_ts INTEGER)",
    "CREATE TABLE obs_track_rollup (id INTEGER PRIMARY KEY, resolution TEXT, bucket TEXT, "
    "metric TEXT, app_id TEXT, dim_key TEXT, value REAL, updated_at TEXT)",
    "CREATE TABLE obs_track_ingest_reject (id INTEGER PRIMARY KEY, day TEXT, reason TEXT, "
    "event_name TEXT, cnt INTEGER, updated_at TEXT)",
)

LEGACY_TABLES = tuple(t.split("(")[0].split()[-1] for t in LEGACY_DDL)


def _q(sql: str, args: tuple = ()) -> list:
    with db_lock:
        return db.execute(sql, args).fetchall()


@pytest.fixture()
def legacy_db(monkeypatch):
    """在测试库里重建「最早版旧 schema + 数据」，并放行破坏性 DDL 闸门。"""
    def _fake_destructive(cursor, ddl, **_kw):
        # 真实现会在过闸门后执行 DDL；这里同一语义：执行 + 返回 True。
        # 只返回 True 不执行会让「旧表应被 DROP」的断言失真。
        cursor.execute(ddl)
        return True

    monkeypatch.setattr(_ds, "_destructive_ddl", _fake_destructive)
    with db_lock:
        for t in LEGACY_TABLES:
            db.execute(f"DROP TABLE IF EXISTS {t}")
        for t in mig.LEGACY:
            db.execute(f"DROP TABLE IF EXISTS {t[1]}")
        for ddl in LEGACY_DDL:
            db.execute(ddl)
        db.execute("INSERT INTO obs_track_dim_repo VALUES (1, 'org/repo-a', 'o1', '2026-11-01')")
        db.execute("INSERT INTO obs_track_dim_repo VALUES (2, 'org/repo-b', 'o1', '2026-11-02')")
        db.execute("INSERT INTO obs_track_dim_node VALUES (1, 'grape-dsh', 'review', 'review', '2026-11-01')")
        db.execute("INSERT INTO obs_track_event_catalog VALUES ('config.save', 'action', 'grape', "
                   "'{}', 'active', '2026-11-01', 'd')")
        db.execute(
            "INSERT INTO obs_track_event (id, event_id, day, name, type, app_id, app_version, "
            "channel, user_id, org_id, device_id, session_id, page_id, repo_dim_id, anon, "
            "props_json, sample_rate, client_ts, server_ts, ip_hash, source) "
            "VALUES (10, 'e10', '2026-11-30', 'config.save', 'action', 'grape-dsh', '1.0.0', "
            "'cli', 'u1', 'o1', 'd1', 's1', '', 1, 0, '{}', 1.0, 0, 0, 'h1', 'client')")
        db.execute(
            "INSERT INTO obs_track_event (id, event_id, day, name, type, app_id, app_version, "
            "channel, user_id, org_id, device_id, session_id, page_id, repo_dim_id, anon, "
            "props_json, sample_rate, client_ts, server_ts, ip_hash, source) "
            "VALUES (11, 'e11', '2026-11-30', 'config.save', 'action', 'grape-dsh', '1.0.0', "
            "'cli', 'u1', 'o1', 'd1', 's1', '', 2, 0, '{}', 1.0, 0, 0, 'h2', 'client')")
        db.execute("INSERT INTO obs_track_uv_day VALUES (1, '2026-11-30', 'user', 'u1', 'u1', 0)")
        db.execute("INSERT INTO obs_track_rollup VALUES (1, 'day', '2026-11-30', 'events', "
                   "'grape-dsh', '', 2, '2026-11-30')")
        db.execute("INSERT INTO obs_track_ingest_reject VALUES (1, '2026-11-30', 'bad_batch', "
                   "'', 1, '2026-11-30')")
        db.commit()
    yield
    with db_lock:
        for t in LEGACY_TABLES:
            db.execute(f"DROP TABLE IF EXISTS {t}")
        for t in mig.LEGACY:
            db.execute(f"DROP TABLE IF EXISTS {t[1]}")
        db.commit()


def _exists(table: str) -> bool:
    return bool(_q("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,))[0][0])


def test_migration_moves_rows_and_drops_legacy_tables(legacy_db):
    moved = mig.migrate(conn=db)
    assert moved == 9, moved  # 2 dim_repo + 1 dim_node + 1 catalog + 2 event + 1 uv + 1 rollup + 1 reject

    for old in LEGACY_TABLES:
        assert not _exists(old), f"旧表 {old} 应被 DROP"
    for _old, new, _cols in mig.LEGACY:
        assert _exists(new), f"新表 {new} 不在位"

    rows = _q("SELECT id, event_id, repo_dim_id, node_kind FROM grape_t_obs_track_event ORDER BY event_id")
    assert [r[1] for r in rows] == ["e10", "e11"]
    for r in rows:
        assert len(r[0]) in (32, 36) and uuid.UUID(r[0])  # uuid5().hex = 32 hex，列宽 VARCHAR(36) 兼容
        assert r[3] == ""  # 旧表没有 node_kind → 新表该列为空串，不因缺列失败

    expected = {mig._pk_uuid("obs_track_dim_repo", 1): "e10",
                mig._pk_uuid("obs_track_dim_repo", 2): "e11"}
    got = {r[2]: r[1] for r in rows}
    assert got == expected, got  # repo_dim_id 整数 → uuid5 换码

    # 维度/目录表的主键形态：dim_repo 用 uuid5(repo_dim_id)，catalog 用业务自然键 name
    assert _q("SELECT repo_dim_id FROM grape_t_obs_track_dim_repo ORDER BY repo_key")[0][0] == \
        mig._pk_uuid("obs_track_dim_repo", 1)
    assert _q("SELECT name FROM grape_t_obs_track_event_catalog")[0][0] == "config.save"
    assert int(_q("SELECT COUNT(*) FROM grape_t_obs_track_event")[0][0]) == 2


def test_migration_is_idempotent(legacy_db):
    assert mig.migrate(conn=db) == 9
    assert mig.migrate(conn=db) == 0  # 旧表已不在 → 无可搬，且不报错
    assert int(_q("SELECT COUNT(*) FROM grape_t_obs_track_event")[0][0]) == 2


def test_migration_moves_rows_across_batches(legacy_db):
    """>500 行（跨批次）必须全量搬迁：读写不能共用同一个游标（CS4-17 Critical）。

    共用游标时 `executemany` 会重置未读完的结果集，第一页之后的行被静默丢弃；
    013 是不可逆 DROP 旧表的破坏性迁移，丢行会被幂等盖章固化。这条用例用 600 行
    事件把跨批路径钉住。
    """
    extra = 598
    with db_lock:
        db.executemany(
            "INSERT INTO obs_track_event (id, event_id, day, name, type, app_id, app_version, "
            "channel, user_id, org_id, device_id, session_id, page_id, repo_dim_id, anon, "
            "props_json, sample_rate, client_ts, server_ts, ip_hash, source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(100 + i, f"e{100 + i}", "2026-11-30", "config.save", "action", "grape-dsh",
              "1.0.0", "cli", f"u{i}", "o1", "d1", "s1", "", 1, 0, "{}", 1.0, 0, 0,
              "h", "client") for i in range(extra)],
        )
        db.commit()

    assert mig.migrate(conn=db) == extra + 9  # 600 事件 + 9 条维度/目录/汇总行

    total = int(_q("SELECT COUNT(*) FROM grape_t_obs_track_event")[0][0])
    assert total == extra + 2, total
    ids = {r[0] for r in _q("SELECT event_id FROM grape_t_obs_track_event")}
    assert len(ids) == extra + 2, len(ids)
    assert {"e10", "e11", "e100", "e697"} <= ids