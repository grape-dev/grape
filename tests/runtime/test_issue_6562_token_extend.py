"""Issue #6562：会话 token 滑动续期（不轮换值）与调度接线。

验证点：
  · extend_session_token 只改写 expires_at（经 tokens 端口），不生成新值；
  · sweep_extend_running_session_tokens 只扫 running/dispatched，按 task_id（=session_key）续期；
  · 单条失败不影响其它任务，返回计数；
  · 调度节流：10 分钟窗口内不重复触发。
"""
from __future__ import annotations

import time

import pytest

from src.kernel.auth_sdk import auth_token as at


def test_extend_session_token_sets_expiry_without_rotating(monkeypatch):
    seen = {}

    def _fake_extend_active(session_key, expires_at, now=None):
        seen["key"], seen["exp"] = session_key, expires_at
        return 1

    # 续期只走「未撤销行」的端口（QA O-1）；用 set_expiry 会把 revoke 过的行复活
    monkeypatch.setattr(at._tokens, "session_token_extend_active", _fake_extend_active)
    monkeypatch.setattr(at._tokens, "session_token_set_expiry",
                        lambda *a: pytest.fail("续期不得调用 set_expiry（会复活已撤销令牌）"))
    n = at.extend_session_token("t_task1", ttl=2700)
    assert n == 1
    assert seen["key"] == "t_task1"
    assert abs(seen["exp"] - (int(time.time()) + 2700)) <= 5


def test_extend_session_token_noop_without_key(monkeypatch):
    called = []
    monkeypatch.setattr(at._tokens, "session_token_extend_active",
                        lambda *a: called.append(a) or 1)
    assert at.extend_session_token("") == 0
    assert called == []


def test_extend_session_token_swallows_port_error(monkeypatch):
    monkeypatch.setattr(at._tokens, "session_token_extend_active",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    assert at.extend_session_token("t_x", ttl=60) == 0


class _FakeCursor:
    def __init__(self, ids):
        self._ids = ids

    def execute(self, sql, params=()):
        assert "status IN ('running','dispatched')" in sql
        return self

    def fetchall(self):
        return [(i,) for i in self._ids]


class _FakeDB:
    def __init__(self, ids):
        self._ids = ids

    def cursor(self):
        return _FakeCursor(self._ids)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_sweep_extends_only_running_tasks(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import env_extra_security as ees

    monkeypatch.setattr(ees, "runtime_agent_tasks_write",
                        lambda **kw: _FakeDB(["t_a", "t_b"]))
    from src.kernel.ports import tokens as _ports
    # 端口只按「运行集合里的 key」返回即将到期行；t_c 已结束，根本不会出现在候选里
    monkeypatch.setattr(_ports, "session_token_list_expiring_for_keys",
                        lambda keys, threshold, now=None: [(k, 1) for k in keys],
                        raising=False)
    calls = []

    def _fake_extend(key, ttl=None):
        calls.append((key, ttl))
        if key == "t_b":
            raise RuntimeError("boom")
        return 1

    monkeypatch.setattr(at, "extend_session_token", _fake_extend)
    res = svc.sweep_extend_running_session_tokens(ttl=2700)
    assert res == {"tasks": 2, "extended": 1, "failed": 1, "ttl": 2700}
    assert calls == [("t_a", 2700), ("t_b", 2700)]


def test_sweep_judges_candidates_beyond_running_limit(monkeypatch):
    """并发 > limit 时候选不能被丢掉：按候选 session_key 逐个判定，而不是只取前 N 个运行任务。"""
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import env_extra_security as ees

    running = {f"t_{i}" for i in range(0, 700, 50)}          # 14 个，最后一个是 t_650
    running.add("t_699")                                     # 并发再大也必须轮到

    class _Cur:
        def execute(self, sql, params=()):
            assert "LIMIT" not in sql, "运行集合不得再用 LIMIT 截断"
            return self

        def fetchall(self):
            return [(k,) for k in running]

    class _DB:
        def cursor(self): return _Cur()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda **kw: _DB())
    from src.kernel.ports import tokens as _ports
    monkeypatch.setattr(_ports, "session_token_list_expiring_for_keys",
                        lambda keys, threshold, now=None: [(k, 100) for k in keys], raising=False)
    extended = []
    monkeypatch.setattr(at, "extend_session_token",
                        lambda key, ttl=None: extended.append(key) or 1)
    res = svc.sweep_extend_running_session_tokens(ttl=2700, limit=500)
    assert res["tasks"] == len(running)
    assert "t_699" in extended and "t_650" in extended
    assert res["extended"] == len(running)


def test_sweep_membership_against_real_sqlite(tmp_path, monkeypatch):
    """真 SQL 验证：先取运行集合，再按 key 集合取到期候选（结束的会不占窗口）。"""
    import sqlite3
    from contextlib import contextmanager
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import env_extra_security as ees
    from src.kernel.ports import tokens as _ports

    db_path = tmp_path / "rt.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, status TEXT)")
    rows = [(f"t_{i}", "done") for i in range(700)]
    rows[650] = ("t_650", "running")
    rows[699] = ("t_699", "dispatched")
    conn.executemany("INSERT INTO agent_tasks VALUES (?,?)", rows)
    conn.commit()

    @contextmanager
    def _rt_db(**kw):
        yield conn

    monkeypatch.setattr(ees, "runtime_agent_tasks_write", _rt_db)
    monkeypatch.setattr(_ports, "session_token_list_expiring_for_keys",
                        lambda keys, threshold, now=None: [(k, 100) for k in keys],
                        raising=False)
    extended = []
    monkeypatch.setattr(at, "extend_session_token",
                        lambda key, ttl=None: extended.append(key) or 1)

    res = svc.sweep_extend_running_session_tokens(ttl=2700, limit=500)
    assert sorted(extended) == ["t_650", "t_699"]
    assert res["extended"] == 2
    conn.close()


def test_scheduler_throttles_token_extend():
    from src.domains.runtime.engine import scheduler as sch

    sch._last_token_extend_at = 0.0
    # 判断本身不占窗口：没拿到锁（未 mark）时下轮仍应到点
    assert sch._token_extend_due(now=1000.0) is True
    assert sch._token_extend_due(now=1000.0) is True
    sch._mark_token_extend(now=1000.0)
    assert sch._token_extend_due(now=1000.0 + 300) is False
    assert sch._token_extend_due(now=1000.0 + sch._TOKEN_EXTEND_INTERVAL_SEC + 1) is True
