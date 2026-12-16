"""Issue #6754：全新 SQLite 库无 user_accounts 旧表时，D32 迁移应按「无历史账号」正常结束。

三类分支（隔离 SQLite 库）：
1. 无旧表 + grape_accounts 可读 → run_migration 正常返回，不上抛；
2. 旧表存在 → 原迁移逻辑执行，重复执行幂等（不产生重复账号）；
3. 无旧表 + 目标表缺失 → 异常上抛（不得降级为成功）。
另覆盖 _ensure_migrated_column 异常收敛：仅忽略「列已存在」类错误。
"""
import sqlite3
import threading

import pytest

import scripts.migrate_user_accounts_to_grape as mig

# user_accounts 全量列集（_migrate_user_accounts 的 SELECT 契约）
_UA_COLUMNS = [
    "id INTEGER PRIMARY KEY", "username TEXT", "password_hash TEXT",
    "nickname TEXT", "token_version INTEGER", "gitcode_id TEXT",
    "gitcode_api_token TEXT", "github_id TEXT", "github_login TEXT",
    "github_api_token TEXT", "huawei_cloud_ak TEXT", "huawei_cloud_sk TEXT",
    "CODEARTS_CLI_AK TEXT", "CODEARTS_CLI_SK TEXT", "feishu_app_id TEXT",
    "feishu_app_secret TEXT", "created_at TEXT", "last_active_at TEXT",
]

_GRAPE_COLUMNS = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT", "username TEXT",
    "email TEXT", "password_hash TEXT", "nickname TEXT", "status INTEGER",
    "token_version INTEGER", "last_active_at TEXT", "created_at TEXT",
    "updated_at TEXT",
]

# 阶段 2 关联表清单（缺表会让 _update_related_tables 直接抛错）
_RELATED = {
    "user_repos": "user_id", "chat_conversations": "user_id",
    "organization": "owner_id", "org_member": "user_id",
    "issue": "user_id", "issue_state": "scene_user_id",
    "agent_tasks": "user_id", "scene_market": "source_user_id",
    "scene_likes": "user_id", "skill_likes": "user_id",
    "session_api_tokens": "user_id", "api_tokens": "user_id",
    "user_feedback": "user_id", "org_invitation": "invitee_user_id",
    "audit_logs": "user_id", "exchange_codes": "user_id",
    "autopilot_tasks": "created_by", "community_posts": "user_id",
    "community_comments": "user_id", "community_post_likes": "user_id",
    "external_identities": "grape_user_id", "unified_user_mapping": "user_id",
    "feishu_onboard_task": "user_id", "binding_tickets": "initiating_user_id",
    "user_credentials": "user_id",
}
_RELATED_EXTRA = {"issue": "scene_user_id", "binding_tickets": "original_user_id"}


@pytest.fixture
def d32(monkeypatch, tmp_path):
    """隔离库：替换迁移脚本的 db / db_lock 模块全局。"""
    conn = sqlite3.connect(str(tmp_path / "d32.db"), check_same_thread=False)
    monkeypatch.setattr(mig, "db", conn)
    monkeypatch.setattr(mig, "db_lock", threading.RLock())
    yield conn
    conn.close()


def _create_grape_accounts(conn):
    conn.execute(f"CREATE TABLE grape_accounts ({', '.join(_GRAPE_COLUMNS)})")


def _create_related_tables(conn):
    for table, column in _RELATED.items():
        conn.execute(f"CREATE TABLE {table} ({column} INTEGER)")
        extra = _RELATED_EXTRA.get(table)
        if extra:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {extra} INTEGER")


def test_fresh_install_no_legacy_table_skips(d32):
    """分支 1：无 user_accounts 且 grape_accounts 可读 → 正常结束。"""
    _create_grape_accounts(d32)
    d32.execute("INSERT INTO grape_accounts (username) VALUES ('admin')")
    d32.commit()

    id_map = mig.run_migration(False)
    assert id_map == {}
    assert d32.execute("SELECT COUNT(*) FROM grape_accounts").fetchone()[0] == 1

    # 幂等：重复执行同样正常结束
    assert mig.run_migration(False) == {}


def test_legacy_table_migrates_and_idempotent(d32):
    """分支 2：旧表存在 → 迁移正常执行；重复执行不产生重复账号。"""
    _create_grape_accounts(d32)
    _create_related_tables(d32)
    cols = ", ".join(x.split()[0] for x in _UA_COLUMNS)
    d32.execute(f"CREATE TABLE user_accounts ({cols})")
    d32.execute(
        f"INSERT INTO user_accounts ({cols}) VALUES "
        "(1, 'alice', 'hash', 'Alice', 0, '', '', '', '', '', '', '', '', '', '', '', '2026-01-01', '2026-01-01')"
    )
    d32.commit()

    id_map = mig.run_migration(False)
    assert 1 in id_map

    rows = d32.execute("SELECT id, username FROM grape_accounts WHERE username='alice'").fetchall()
    assert len(rows) == 1
    migrated = d32.execute("SELECT migrated FROM user_accounts WHERE id=1").fetchone()[0]
    assert migrated == 1

    # 幂等：重复执行不产生重复账号
    mig.run_migration(False)
    count = d32.execute("SELECT COUNT(*) FROM grape_accounts WHERE username='alice'").fetchone()[0]
    assert count == 1


def test_fresh_install_without_target_table_raises(d32):
    """分支 3：无旧表且目标表缺失 → 异常上抛（/readyz 依赖该失败标记）。"""
    d32.execute("CREATE TABLE unrelated (x INTEGER)")
    d32.commit()
    with pytest.raises(sqlite3.OperationalError):
        mig.run_migration(False)


def test_ensure_migrated_column_ignores_only_duplicate(d32, monkeypatch):
    """异常收敛：duplicate column 忽略；其余异常上抛。"""
    d32.execute(f"CREATE TABLE user_accounts ({', '.join(_UA_COLUMNS)})")
    d32.commit()

    # 首次添加成功，重复添加（duplicate column）被忽略
    mig._ensure_migrated_column()
    mig._ensure_migrated_column()
    has_col = d32.execute(
        "SELECT 1 FROM pragma_table_info('user_accounts') WHERE name='migrated'"
    ).fetchone()
    assert has_col is not None

    # 其他异常必须上抛（不得无差别吞掉）
    class Boom(Exception):
        pass

    class _Cursor:
        def execute(self, *_a, **_k):
            raise Boom("disk I/O error")

    class _FakeDB:
        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(mig, "db", _FakeDB())
    with pytest.raises(Boom):
        mig._ensure_migrated_column()
