"""PR !2367 架构守护整改（A11/B1）——public 层沙箱台账真实游标用例。

QA 架构守护 3.0 第 6 轮 BLOCKED 项回归：

- **B1**：`_cloud_sandbox_open_rows` / `_task_status_map` 的 IN 占位符从 MySQL `%s`
  改为 `?`（统一 sqlite 方言）。之前全部用例 monkeypatch `_fetch_sandbox_table`，
  真实 SQL 路径在 SQLite 后端下一跑就 `OperationalError: near "%"`（吊销 409 门禁
  在单库拓扑静默失效）。本文件用**真实 sqlite3 游标**驱动，锁死该回归。
- **A11**：`grape_t_cloud_sandboxes` / `agent_tasks` 归 runtime（table_ownership.json），
  public 层判据读写收敛 runtime 单源，不再按 1146 回退读/写 mgmt。故障注入（runtime
  缺表）验证 1146 原样抛出、写不再落非 owner 域。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone


def _iso(seconds_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _sqlite_sandbox_db() -> sqlite3.Connection:
    """内存 sqlite 库，建 runtime 域的两张 owner 表 + 造行。"""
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
    """把真实 sqlite 连接包成 cursor_for 的 context-manager 语义。"""

    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn.cursor()

    def __exit__(self, *exc):
        return False


def test_b1_sqlite_real_cursor_in_placeholder(monkeypatch):
    """B1：真实 sqlite3 游标跑 IN 查询——`?` 占位符不崩（`%s` 会 `OperationalError`）。"""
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
    """A11：token/台账读只走 runtime 单源，领域序里不再出现 mgmt。"""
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
    """A11：runtime 缺表 → 1146 原样抛出，不再静默回退 mgmt（判据不建立在异域数据上）。"""
    import pytest
    import contextlib
    import src.domains.runtime.public as rt_public
    import src.kernel.db_registry as db_registry

    db_registry._forbidden.clear() if hasattr(db_registry, "_forbidden") else None

    @contextlib.contextmanager
    def _boom(dom, write=False):
        raise RuntimeError("(1146, \"Table 'grape_t_cloud_sandboxes' doesn't exist\")")
        yield  # pragma: no cover

    monkeypatch.setattr(db_registry, "cursor_for", _boom)

    with pytest.raises(RuntimeError, match="1146"):
        rt_public._cloud_sandbox_open_rows(["p1"])


def test_a11_reconcile_writes_runtime_only(monkeypatch):
    """A11：reconcile 的 UPDATE 只落 runtime 域（写不随任何变量漂移到 mgmt）。"""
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
    """A11/B1：reconcile 的 UPDATE 参数化用 `?`（与 #3527 双域回退重构后的单域写一致）。"""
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