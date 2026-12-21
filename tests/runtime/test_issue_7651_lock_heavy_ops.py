"""Issue #7651：claim / 仓库工作区锁内重活收敛的回归门禁。

钉住三件事：
1. ``claim()`` 的 ``db_lock`` 临界区不再出现 kill/子进程/fetch/rebase；
2. stale 回收的活跃度查询失败时 **fail-closed**（不回收、不杀进程、不进锁）；
3. 活跃度查询是一次批量 SQL，杀进程发生在 ``db_lock`` 之外。
"""
from __future__ import annotations

import ast
import contextlib
import os
import subprocess
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.engine import agent as agent_mod  # noqa: E402
from src.domains.runtime.engine import service as svc  # noqa: E402


def _claim_lock_body() -> ast.With:
    path = os.path.join(ROOT, "src", "domains", "runtime", "engine", "service.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "claim":
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.With) and any(
                        isinstance(i.context_expr, ast.Name)
                        and i.context_expr.id == "db_lock" for i in stmt.items):
                    return stmt
    raise AssertionError("claim() 的 db_lock 临界区未找到")


def test_claim_lock_block_has_no_kill_or_network_io():
    body = _claim_lock_body()
    calls: list[str] = []
    literals: list[str] = []
    for stmt in body.body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name):
                    calls.append(f.id)
                elif isinstance(f, ast.Attribute):
                    calls.append(f.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.append(node.value)
    assert "_kill_stale_engine" not in calls, "claim 锁内不得杀 stale 进程"
    assert "subprocess" not in calls, "claim 锁内不得起子进程"
    assert not any(s in ("fetch", "rebase") for s in literals), \
        f"claim 锁内不得做网络 fetch/rebase: {[s for s in literals if s in ('fetch', 'rebase')]}"


def test_claim_recovers_and_enumerates_before_lock():
    path = os.path.join(ROOT, "src", "domains", "runtime", "engine", "service.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "claim":
            body = node.body
            break
    else:
        raise AssertionError("claim() 未找到")
    order = []
    for stmt in ast.walk(node):
        if isinstance(stmt, ast.Call) and isinstance(stmt.func, ast.Name):
            if stmt.func.id in ("_recover_stale_dispatched", "_claim_runtime_candidates"):
                order.append((stmt.func.id, stmt.lineno))
        if isinstance(stmt, ast.With) and any(
                isinstance(i.context_expr, ast.Name) and i.context_expr.id == "db_lock"
                for i in stmt.items):
            lock_line = stmt.lineno
    assert {name for name, _ in order} == {
        "_recover_stale_dispatched", "_claim_runtime_candidates"}
    assert all(line < lock_line for _, line in order), \
        f"stale 回收/候选枚举必须发生在 db_lock 之前: {order} vs lock {lock_line}"


class _ReadCursor:
    def __init__(self, stale_rows, active_ids=None, raise_activity=False):
        self.stale_rows = stale_rows
        self.active_ids = active_ids or []
        self.raise_activity = raise_activity
        self.sqls: list[str] = []

    def execute(self, sql, params=()):
        self.sqls.append(sql)
        if "FROM task_messages" in sql:
            if self.raise_activity:
                raise RuntimeError("task_messages unavailable")
            self._rows = [(x,) for x in self.active_ids]
        elif "status='dispatched'" in sql:
            self._rows = list(self.stale_rows)
        elif "FROM agent_runtimes" in sql:
            self._rows = [(1, "opencode")]
        elif "FROM agent_tasks" in sql and " IN (" in sql.upper():
            self._rows = [(r[0], "/tmp/wt", r[1], "coding") for r in self.stale_rows]
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DbCursor:
    def __init__(self):
        self.updates = 0
        self._rows = []

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("UPDATE AGENT_TASKS"):
            self.updates += 1
            self._rows = []
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Db:
    def __init__(self):
        self.cur = _DbCursor()
        self.commits = 0

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


class _LockProbe:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        self.state["depth"] += 1
        self.state["entered"] += 1

    def __exit__(self, *exc):
        self.state["depth"] -= 1


def test_recover_fail_closed_on_activity_query_error(monkeypatch):
    stale = [("t_1", 1, 0, 0), ("t_2", 1, 0, 0)]
    c = _ReadCursor(stale, raise_activity=True)
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", _Db())
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend: killed.append(task["id"]))

    svc._recover_stale_dispatched(1)

    assert killed == [], "活跃度查询失败时不得杀进程"
    assert state["entered"] == 0, "活跃度查询失败时应 fail-closed，不进 db_lock 回收"
    assert any("FROM task_messages" in s and " IN (" in s.upper() for s in c.sqls)


def test_recover_batches_activity_and_kills_outside_lock(monkeypatch):
    stale = [("t_1", 1, 0, 0), ("t_2", 1, 0, 0)]
    c = _ReadCursor(stale, active_ids=["t_1"])
    db = _Db()
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(svc, "release_busy_slot", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_sync_event_failed", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend: killed.append((task["id"], state["depth"])))

    svc._recover_stale_dispatched(1)

    activity_sqls = [s for s in c.sqls if "FROM task_messages" in s]
    assert len(activity_sqls) == 1, f"活跃度必须一次批量查询, 实际 {len(activity_sqls)} 次"
    assert " IN (" in activity_sqls[0].upper()
    assert killed == [("t_2", 0)], f"只应杀未活跃任务且必须在锁外, 实际 {killed}"
    assert db.cur.updates == 1, "只应回收未活跃的那一条任务"


def test_lock_heavy_gate_script_passes():
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "check_lock_heavy_ops.py")],
        cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout