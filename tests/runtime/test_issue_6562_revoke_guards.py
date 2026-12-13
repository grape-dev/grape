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


def test_extend_active_port_skips_revoked_row(tok):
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
