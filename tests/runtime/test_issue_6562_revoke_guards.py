"""Issue #6562 QA O-1/O-2：撤销标记与续期取数口径（真表）。

- revoke 打 revoked_at + 缩短 expires_at；续期只延长未撤销行（不被复活）；
- 续期候选由运行集合驱动，已结束会话的 token 不再占窗口。
"""
from __future__ import annotations

import time
import uuid

import pytest

from src.domains.runtime.engine import service as svc
import src.domains.runtime.engine.env_extra_security as ees
from src.kernel.auth_sdk import auth_token as at
from src.kernel.ports import tokens as _ports
from src.kernel.session_manager import db, db_lock


def _schema_ok() -> bool:
    with db_lock:
        cols = {r[1] for r in db.cursor().execute(
            "PRAGMA table_info(session_api_tokens)").fetchall()}
    return "revoked_at" in cols


@pytest.fixture()
def tok(monkeypatch):
    if not _schema_ok():
        try:
            from src.domains.mgmt.migrations.session_token_revoked_at import (
                add_session_token_revoked_at as _migrate)
            _migrate()
        except Exception as _e:  # noqa: BLE001
            pytest.fail(f"session_api_tokens 缺 revoked_at 且迁移 202612130001 失败: {_e}")
        if not _schema_ok():
            pytest.fail("session_api_tokens 缺 revoked_at（迁移后仍未收敛）")
    key = "t6562g-" + uuid.uuid4().hex[:8]
    now = int(time.time())
    with db_lock:
        db.cursor().execute(
            "INSERT INTO session_api_tokens "
            "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind, revoked_at) "
            "VALUES (?,?,?,?,?,?,?,0)",
            (key, "r", "a", "0", "sha-" + key, now + 3600, "session"))
        db.commit()
    try:
        yield key, now
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key=?", (key,))
            db.commit()


def test_revoke_marks_then_extend_cannot_resurrect(tok):
    key, _now = tok
    assert at.revoke_session_token(key) is True

    with db_lock:
        revoked_at, expires_at = db.cursor().execute(
            "SELECT revoked_at, expires_at FROM session_api_tokens WHERE session_key=?",
            (key,)).fetchone()
    assert int(revoked_at) > 0, "revoke 必须打显式撤销标记"
    assert int(expires_at) <= int(time.time()) + 600, "宽限期应已缩短到期时间"

    # 滑动续期不得把它推回 now+TTL
    assert at.extend_session_token(key, ttl=3600) == 0
    with db_lock:
        exp2 = db.cursor().execute(
            "SELECT expires_at FROM session_api_tokens WHERE session_key=?",
            (key,)).fetchone()[0]
    assert int(exp2) == int(expires_at)


def test_rotate_marks_old_rows_and_sweep_cannot_revive_them():
    """QA F1：轮换只缩短 expires_at 时，续期会把旧值推回未来；必须同时打 revoked_at。"""
    import sqlite3
    from contextlib import contextmanager
    from src.domains.mgmt import public as pub

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE session_api_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_key TEXT, repo_key TEXT, agent_type TEXT, user_id TEXT, "
        "token_sha256 TEXT, expires_at INTEGER, kind TEXT, revoked_at INTEGER DEFAULT 0)")

    @contextmanager
    def _cur(write=False):
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        finally:
            c.close()

    @contextmanager
    def _tx():
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            c.close()

    import unittest.mock as um
    with um.patch.object(pub, "_any_cursor", _cur), um.patch.object(pub, "_any_tx", _tx):
        now = 1_800_000_000
        pub.session_token_insert("k1", "r", "a", "0", "sha-old", now + 600)
        pub.session_token_insert("k1", "r", "a", "0", "sha-old2", now + 600)
        pub.session_token_rotate("k1", "r", "a", "0", "sha-new", now + 21600, now)
        rows = conn.execute(
            "SELECT token_sha256, expires_at, COALESCE(revoked_at,0) FROM session_api_tokens "
            "WHERE session_key='k1' ORDER BY id").fetchall()
        assert rows[0][2] == now and rows[1][2] == now, rows
        assert rows[2][0] == "sha-new" and rows[2][2] == 0, rows
        # 续期不得复活任何已作废行，只延长新行
        n = pub.session_token_extend_active("k1", now + 30000, now=now)
        assert n == 1
        after = dict(conn.execute(
            "SELECT token_sha256, expires_at FROM session_api_tokens WHERE session_key='k1'"
        ).fetchall())
        assert after["sha-old"] == now and after["sha-old2"] == now
        assert after["sha-new"] == now + 30000

    conn.close()


def test_unique_key_downgrade_resets_revoked_at_then_renewable():
    """QA 规则外 F-1：撤销量后再签发同 key，唯一键降级覆盖必须把 revoked_at 归零。"""
    import sqlite3
    from contextlib import contextmanager
    from src.domains.mgmt import public as pub
    import unittest.mock as um

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE session_api_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_key TEXT UNIQUE, repo_key TEXT, agent_type TEXT, user_id TEXT, "
        "token_sha256 TEXT, expires_at INTEGER, kind TEXT, revoked_at INTEGER DEFAULT 0)")

    @contextmanager
    def _cur(write=False):
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        finally:
            c.close()

    @contextmanager
    def _tx():
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            c.close()

    with um.patch.object(pub, "_any_cursor", _cur), um.patch.object(pub, "_any_tx", _tx):
        now = 1_800_000_000
        pub.session_token_insert("k2", "r", "a", "0", "sha-1", now + 600)
        pub.session_token_mark_revoked("k2", now)
        pub.session_token_set_expiry("k2", now + 180)
        # 同 key 再签发：撞唯一键 → 降级覆盖
        pub.session_token_rotate("k2", "r", "a", "0", "sha-2", now + 21600, now)
        row = conn.execute(
            "SELECT token_sha256, revoked_at, expires_at FROM session_api_tokens "
            "WHERE session_key='k2'").fetchone()
        assert row[0] == "sha-2" and (row[1] or 0) == 0, row
        assert pub.session_token_extend_active("k2", now + 30000, now=now) == 1

    conn.close()


def test_extend_active_skips_revoked_rows(tok):
    key, _now = tok
    assert _ports.session_token_extend_active(key, int(time.time()) + 3600) == 1
    with db_lock:
        db.cursor().execute(
            "UPDATE session_api_tokens SET revoked_at=? WHERE session_key=?",
            (int(time.time()), key))
        db.commit()
    assert _ports.session_token_extend_active(key, int(time.time()) + 7200) == 0


def test_sweep_ignores_finished_sessions_even_if_they_expire_first(monkeypatch, tok):
    """已结束但未 purge 的令牌不能占住续期窗口（QA O-2 的原故障形态）。"""
    key, now = tok

    class _Cur:
        def execute(self, sql, params=()):
            return self

        def fetchall(self):
            return [(key,)]  # 唯一运行中的会话

    class _DB:
        def cursor(self): return _Cur()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda **kw: _DB())
    # 让本会话 token 落在窗口内
    with db_lock:
        db.cursor().execute(
            "UPDATE session_api_tokens SET expires_at=? WHERE session_key=?",
            (now + 30, key))
        db.commit()
    extended = []
    monkeypatch.setattr(at, "extend_session_token",
                        lambda k, ttl=None: extended.append(k) or 1)
    res = svc.sweep_extend_running_session_tokens(ttl=2700, limit=1)
    assert extended == [key]
    assert res["extended"] == 1

def test_sweep_limit_one_does_not_pick_earlier_finished_token(monkeypatch, tok):
    """R-2：旧实现按全局 expires_at 取 limit=1 会先拿结束会话，运行中的 key 被饿死。"""
    key, now = tok
    ended = "t6562x-" + uuid.uuid4().hex[:8]
    with db_lock:
        db.cursor().execute(
            "INSERT INTO session_api_tokens "
            "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind, revoked_at) "
            "VALUES (?,?,?,?,?,?,?,0)",
            (ended, "r", "a", "0", "sha-" + ended, now + 5, "session"))
        db.cursor().execute(
            "UPDATE session_api_tokens SET expires_at=? WHERE session_key=?", (now + 30, key))
        db.commit()

    class _Cur:
        def execute(self, sql, params=()):
            return self

        def fetchall(self):
            return [(key,)]  # ended 不在 running/dispatched

    class _DB:
        def cursor(self): return _Cur()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda **kw: _DB())
    extended = []
    monkeypatch.setattr(at, "extend_session_token",
                        lambda k, ttl=None: extended.append(k) or 1)
    try:
        res = svc.sweep_extend_running_session_tokens(ttl=2700, limit=1)
        assert extended == [key], "结束会话的 token 不得占住 limit=1 的窗口"
        assert res["extended"] == 1
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key=?", (ended,))
            db.commit()
