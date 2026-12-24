from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone


def _iso(seconds_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _sqlite_sandbox_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_cloud_sandboxes ("
        "id TEXT, sandbox_id TEXT, task_id TEXT, last_refresh_at TEXT, "
        "created_at TEXT, provider_id TEXT, state TEXT)"
    )
    conn.execute("CREATE TABLE agent_tasks (id TEXT, status TEXT)")
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes VALUES (?,?,?,?,?,?,?)",
        ("r1", "sbx-1", "t1", _iso(5), _iso(60), "p1", "running"),
    )
    conn.execute("INSERT INTO agent_tasks VALUES ('t1', 'running')")
    return conn


class _CursorCtx:

    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn.cursor()

    def __exit__(self, *exc):
        return False


def test_b1_sqlite_real_cursor_in_placeholder(monkeypatch):
    import src.domains.runtime.public as rt_public
    import src.kernel.db_registry as db_registry

    conn = _sqlite_sandbox_db()
    seen = []

    def _cursor_for(dom, write=False):
        seen.append(dom)
        return _CursorCtx(conn)

    monkeypatch.setattr(db_registry, "cursor_for", _cursor_for)

    rows, dom = rt_public._cloud_sandbox_open_rows(["p1", "p2"])
    assert dom == "runtime"
    assert [r["task_id"] for r in rows] == ["t1"], "IN 占位符在 sqlite 真实游标下必须命中"

    sm = rt_public._task_status_map(["t1", "t_missing"])
    assert sm == {"t1": "running"}


def test_a11_runtime_only_no_mgmt_fallback(monkeypatch):
    import src.domains.runtime.public as rt_public
    import src.kernel.db_registry as db_registry

    conn = _sqlite_sandbox_db()
    seen = []

    def _cursor_for(dom, write=False):
        seen.append(dom)
        return _CursorCtx(conn)

    monkeypatch.setattr(db_registry, "cursor_for", _cursor_for)

    rt_public._cloud_sandbox_open_rows(["p1"])
    rt_public._task_status_map(["t1"])
    assert seen == ["runtime", "runtime"], "只查 runtime 域，绝不回退 mgmt"


def test_a11_runtime_table_missing_raises(monkeypatch):
    import pytest
    import contextlib
    import src.domains.runtime.public as rt_public
    import src.kernel.db_registry as db_registry

    db_registry._forbidden.clear() if hasattr(db_registry, "_forbidden") else None

    @contextlib.contextmanager
    def _boom(dom, write=False):
        raise RuntimeError("(1146, \"Table 'grape_t_cloud_sandboxes' doesn't exist\")")
        yield

    monkeypatch.setattr(db_registry, "cursor_for", _boom)

    with pytest.raises(RuntimeError, match="1146"):
        rt_public._cloud_sandbox_open_rows(["p1"])


def test_a11_reconcile_writes_runtime_only(monkeypatch):
    import src.domains.runtime.public as rt_public
    import src.kernel.db_registry as db_registry

    rows = [("r1", "sbx-1", "t1", _iso(9000), _iso(9000))]
    seen = []

    monkeypatch.setattr(rt_public, "_fetch_sandbox_table",
                        lambda sql, params=(): (rows, "runtime"))
    monkeypatch.setattr(rt_public, "_task_status_map",
                        lambda ids: {"t1": "completed"})

    class _FakeCursor:
        rowcount = 1

        def execute(self, sql, params):
            seen.append((sql, params))

    class _FakeCtx:
        def __init__(self, dom, write):
            seen.append(("open", dom, write))

        def __enter__(self):
            return _FakeCursor()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(db_registry, "cursor_for",
                        lambda dom, write=False: _FakeCtx(dom, write))

    out = rt_public.reconcile_stale_cloud_sandboxes(["p1"])
    assert out["updated"] == 1
    assert [s for s in seen if s[0] == "open"] == [("open", "runtime", True)], \
        "写必须只开 runtime 域连接"


def test_a11_reconcile_write_uses_qmark(monkeypatch):
    import src.domains.runtime.public as rt_public
    import src.kernel.db_registry as db_registry

    rows = [("r1", "sbx-1", "t1", _iso(9000), _iso(9000))]
    captured = {}

    monkeypatch.setattr(rt_public, "_fetch_sandbox_table",
                        lambda sql, params=(): (rows, "runtime"))
    monkeypatch.setattr(rt_public, "_task_status_map",
                        lambda ids: {"t1": "completed"})

    class _FakeCursor:
        rowcount = 1

        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params

    class _FakeCtx:
        def __init__(self, dom, write):
            pass

        def __enter__(self):
            return _FakeCursor()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(db_registry, "cursor_for",
                        lambda dom, write=False: _FakeCtx(dom, write))

    rt_public.reconcile_stale_cloud_sandboxes(["p1"])
    assert "?" in captured["sql"], "UPDATE 参数化必须用 ? 占位符"
    assert "%s" not in captured["sql"]
    assert captured["sql"].strip().upper().startswith("UPDATE")
