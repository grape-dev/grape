"""Issue #6605 — insight public 的 rc（grape_t_repo_credentials）读路径守卫探测。

rc 表归 insight；非 owner 库只有跨域视图（列快照）或没有视图——视图缺列/关系缺失时
RepoBotToken 的 rc 查询必然 miss/报错并回落 legacy 列。本文件锁三条契约：
  1. 契约列齐 → ready=True；
  2. 视图快照缺列（如缺 cred_type）→ ready=False、missing 列出缺列；
  3. 关系不存在（探列为空）→ ready=False、missing 为全部契约列；
  4. 探测异常 → probe_ok=False（调用方不得据此拦截读路径）。

seam：`_any_cursor`（与 rc 读路径同一路由，insight DSN/主库由 db_registry 决定）。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

import src.domains.insight.public as ip  # noqa: E402

RC_COLUMNS = ("id", "repo_key", "cred_type", "value", "updated_at")


def _cursor_with(columns, error=None):
    class _Cur:
        def execute(self, sql, params=()):
            if error is not None:
                raise error
            # PRAGMA table_info 返回 (cid, name, type, notnull, dflt, pk)；
            # information_schema 回退路径返回 (pos, name, type, notnull, default, key)
            self._rows = [(i, c, "text", 0, "", 0) for i, c in enumerate(columns)]
            return self

        def fetchall(self):
            return list(self._rows)

    class _Ctx:
        def __enter__(self):
            return _Cur()

        def __exit__(self, *a):
            return False

    return _Ctx()


@pytest.fixture(autouse=True)
def _reset():
    ip.reset_rc_schema_probe()
    yield
    ip.reset_rc_schema_probe()


def test_ready_when_columns_present(monkeypatch):
    monkeypatch.setattr(ip, "_any_cursor", lambda: _cursor_with(list(RC_COLUMNS)))
    state = ip.repo_credential_schema_ready()
    assert state["ready"] is True
    assert state["missing"] == []
    assert state["probe_ok"] is True


def test_stale_view_missing_columns(monkeypatch):
    stale = [c for c in RC_COLUMNS if c != "cred_type"]  # 跨域视图列快照缺 cred_type
    monkeypatch.setattr(ip, "_any_cursor", lambda: _cursor_with(stale))
    state = ip.repo_credential_schema_ready()
    assert state["ready"] is False
    assert state["missing"] == ["cred_type"]


def test_relation_missing_means_all_columns_missing(monkeypatch):
    monkeypatch.setattr(ip, "_any_cursor", lambda: _cursor_with([]))
    state = ip.repo_credential_schema_ready()
    assert state["ready"] is False
    assert set(state["missing"]) >= {"id", "repo_key", "cred_type", "value"}


def test_probe_failure_reports_probe_ok_false(monkeypatch):
    monkeypatch.setattr(ip, "_any_cursor", lambda: _cursor_with(None, error=RuntimeError("db down")))
    state = ip.repo_credential_schema_ready()
    assert state["probe_ok"] is False
    assert state["ready"] is False


def test_probe_cached_per_process(monkeypatch):
    """每进程只探测一次：重复调用不重复打库（计数游标）。"""
    calls = {"n": 0}

    def _ctx():
        calls["n"] += 1
        return _cursor_with(list(RC_COLUMNS))

    monkeypatch.setattr(ip, "_any_cursor", _ctx)
    for _ in range(5):
        assert ip.repo_credential_schema_ready()["ready"] is True
    assert calls["n"] == 1
