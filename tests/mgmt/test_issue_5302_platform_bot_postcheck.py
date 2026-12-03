"""Issue #5302 批次 5：迁移 202612020002 后置校验在存量升级库上必须收敛。

缺陷：回滚快照按设计记录「迁移前平台行状态」，其中 ``bot_username`` 在已跑过
202611170035 的实例上就等于 meta 的 ``global_bot_<p>_username``；后置校验却把
meta 的 username 一并当明文令牌扫描，命中快照就抛错 → 每次启动 ERROR、永不盖章。
本文件用真实迁移函数 + 真实 sqlite 锁住三种形态：存量同值、空行播种、守卫负向。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from src.api import db_setup as ds

SNAPSHOT_KEY = "platform_bot_seed_rollback_v1"


@pytest.fixture
def conn(monkeypatch):
    """独立内存库 + 两个域共用（单库形态），只替换迁移的连接解析。"""
    c = sqlite3.connect(":memory:")
    c.executescript("""
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE grape_t_repo_platforms (
        provider TEXT PRIMARY KEY,
        bot_username TEXT NOT NULL DEFAULT '',
        bot_token_enc TEXT NOT NULL DEFAULT '',
        updated_at TEXT
    );
    """)
    monkeypatch.setattr(ds, "_migration_conn", lambda domain, default=None: c)
    return c


def _seed(conn, provider, username, token_enc):
    conn.execute(
        "INSERT INTO grape_t_repo_platforms(provider,bot_username,bot_token_enc,updated_at)"
        " VALUES (?,?,?, '2026-12-01 00:00:00')", (provider, username, token_enc))
    conn.commit()


def _meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value))
    conn.commit()


def test_postcheck_passes_on_existing_upgraded_row(conn):
    """存量库：平台行用户名已由 202611170035 播种成与 meta 同值 —— 必须通过。"""
    _seed(conn, "gitee", "gitee_bot", "enc:v1:kid:nonce:cipher")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    ds._postcheck_seed_platform_bot_from_meta()  # 不抛即收敛

    snapshot = json.loads(
        conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0])
    assert snapshot["gitee"]["bot_username"] == "gitee_bot"  # 快照按设计记迁移前用户名
    assert "plain-token-abc" not in json.dumps(snapshot)


def test_postcheck_passes_when_row_was_empty(conn):
    """新库里平台行为空：fn 播种用户名 + 加密令牌，postcheck 通过且不落明文。"""
    _seed(conn, "gitee", "", "")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    ds._postcheck_seed_platform_bot_from_meta()

    row = conn.execute(
        "SELECT bot_username, bot_token_enc FROM grape_t_repo_platforms"
        " WHERE provider='gitee'").fetchone()
    assert row[0] == "gitee_bot"
    assert row[1] and row[1] != "plain-token-abc"
    snapshot_raw = conn.execute(
        "SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0]
    assert "plain-token-abc" not in snapshot_raw


def test_postcheck_still_rejects_snapshot_with_plaintext_token(conn):
    """守卫负向：快照里真的抄了 meta 明文令牌时仍必须报错（不得放宽成永真）。"""
    _seed(conn, "gitee", "", "")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    # 模拟「快照被写入方塞进了明文令牌」，其余结构保持合法，确保命中的是明文守卫
    snapshot = json.loads(
        conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0])
    snapshot["gitee"]["meta_keys"].append("plain-token-abc")
    _meta(conn, SNAPSHOT_KEY, json.dumps(snapshot))

    with pytest.raises(RuntimeError) as excinfo:
        ds._postcheck_seed_platform_bot_from_meta()
    assert "明文令牌" in str(excinfo.value)


def test_backfill_is_idempotent_and_keeps_existing_values(conn):
    """幂等：平台行已有值不覆盖，快照已存在不重写。"""
    _seed(conn, "gitee", "gitee_bot", "enc:v1:kid:nonce:cipher")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    first = conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0]
    ds._fn_seed_platform_bot_from_meta()
    second = conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0]
    row = conn.execute(
        "SELECT bot_username, bot_token_enc FROM grape_t_repo_platforms"
        " WHERE provider='gitee'").fetchone()

    assert row == ("gitee_bot", "enc:v1:kid:nonce:cipher")
    assert first == second


def test_backfill_platform_bot_logs_seeded_fields(monkeypatch, caplog):
    """读路径隐式写平台行时必须留一行可归因日志（架构守护 PR #2854 I2）。"""
    import logging

    import sqlalchemy.orm as sa_orm

    import src.kernel.persistence.engine as engine_mod
    import src.kernel.persistence.repositories_platform_object as repo_mod
    from src.domains.mgmt.user import db as udb

    class _Row:
        bot_token_enc = ""
        bot_username = ""
        bot_token_status = ""

    class _Session:
        def __init__(self, *args, **kwargs):
            self.committed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def commit(self):
            self.committed = True

    monkeypatch.setattr(sa_orm, "Session", _Session)
    monkeypatch.setattr(engine_mod, "get_domain_engine", lambda domain: object())
    monkeypatch.setattr(repo_mod.RepoPlatformRepo, "get", staticmethod(lambda s, provider: _Row()))
    monkeypatch.setattr(udb, "_encrypt_repo_secret", lambda value: "enc")
    udb._global_bot_cache.clear()

    with caplog.at_level(logging.INFO):
        udb._backfill_platform_bot("gitee", token="tok-value", username="gitee_bot")

    messages = [r.getMessage() for r in caplog.records]
    assert any("seeded token,username" in m for m in messages), messages
    assert not any("tok-value" in m for m in messages), messages
