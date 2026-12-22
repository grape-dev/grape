"""Issue #7651：claim / 仓库工作区锁内重活收敛的回归门禁。

钉住：
- ``claim()`` 的 ``db_lock`` 临界区不出现 kill/子进程/fetch/rebase，且锁内复核
  候选状态/路由身份/同会话串行槽，原子 UPDATE 带停放守卫；
- stale 回收活跃度查询失败时 fail-closed，且先原子确认仍 dispatched 再杀进程；
- 活跃度查询为批量 SQL，杀进程在 ``db_lock`` 之外；
- 静态门禁识别列表字面量里的 git fetch 与 ``_validate_issue_baseline``。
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
from src.domains.runtime.engine import os_adapter  # noqa: E402
from src.domains.runtime.engine import repogit  # noqa: E402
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
    def __init__(self, stale_rows, active_ids=None, raise_activity=False,
                 raise_detail=False, detail_cwd="/tmp/wt"):
        self.stale_rows = stale_rows
        self.active_ids = active_ids or []
        self.raise_activity = raise_activity
        self.raise_detail = raise_detail
        self.detail_cwd = detail_cwd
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
            if self.raise_detail:
                raise RuntimeError("agent_tasks detail unavailable")
            self._rows = [(r[0], self.detail_cwd, r[1], "coding") for r in self.stale_rows]
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DbCursor:
    def __init__(self, update_rowcount=1):
        self.updates = 0
        self.update_rowcount = update_rowcount
        self.rowcount = 0
        self._rows = []

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("UPDATE AGENT_TASKS"):
            self.updates += 1
            self.rowcount = self.update_rowcount
            self._rows = []
        else:
            self.rowcount = 0
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Db:
    def __init__(self, cur=None):
        self.cur = cur or _DbCursor()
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
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: [])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(task["id"]))

    svc._recover_stale_dispatched()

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
    # 旧进程快照在回收 UPDATE 之前采集；回收后新启动的同 cwd 引擎不在快照内。
    monkeypatch.setattr(agent_mod, "_stale_engine_pids",
                        lambda task, backend: [(111, 7)] if task["id"] == "t_2" else [])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(
                            (task["id"], state["depth"], pids)))

    svc._recover_stale_dispatched()

    activity_sqls = [s for s in c.sqls if "FROM task_messages" in s]
    assert len(activity_sqls) == 1, f"活跃度必须一次批量查询, 实际 {len(activity_sqls)} 次"
    assert " IN (" in activity_sqls[0].upper()
    assert killed == [("t_2", 0, [(111, 7)])], \
        f"只应杀快照到的未活跃任务旧 pid 且必须在锁外, 实际 {killed}"
    assert db.cur.updates == 1, "只应回收未活跃的那一条任务"


def test_recover_does_not_kill_when_reclaim_not_confirmed(monkeypatch):
    stale = [("t_1", 1, 0, 0)]
    c = _ReadCursor(stale)
    db = _Db(_DbCursor(update_rowcount=0))
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(svc, "release_busy_slot", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: [(222, 7)])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(task["id"]))

    svc._recover_stale_dispatched()

    assert db.cur.updates == 1, "应尝试原子回收"
    assert killed == [], "并发 recoverer/task_start 已处理后不得再杀进程"


def test_recover_skips_tasks_without_detail(monkeypatch):
    stale = [("t_1", 1, 0, 0)]
    c = _ReadCursor(stale, raise_detail=True)
    db = _Db()
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: [(333, 7)])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(task["id"]))

    svc._recover_stale_dispatched()

    assert db.cur.updates == 0, "无法确认 cwd/backend 的任务不得 requeue"
    assert killed == [], "未确认的任务不得杀进程"
    assert state["entered"] == 0, "无 detail 时不应进入回收事务"


def test_recover_skips_tasks_when_pid_probe_fails(monkeypatch):
    """探测失败（None）与「无匹配进程」（[]）必须分开：None 本轮不回收。"""
    stale = [("t_1", 1, 0, 0)]
    c = _ReadCursor(stale)
    db = _Db()
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(task["id"]))

    svc._recover_stale_dispatched()

    assert db.cur.updates == 0, "pid 探测失败的任务不得 requeue（否则旧引擎仍在跑）"
    assert killed == [], "探测失败不得杀进程"
    assert state["entered"] == 0, "探测失败时不应进入回收事务"


def test_recover_recovers_when_probe_finds_no_process(monkeypatch):
    """空快照（[]）表示确认无旧进程：可以回收且不杀进程。"""
    stale = [("t_1", 1, 0, 0)]
    c = _ReadCursor(stale)
    db = _Db()
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: [])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append((task["id"], pids)))

    svc._recover_stale_dispatched()

    assert db.cur.updates == 1, "确认无旧进程时应正常回收"
    assert killed == [("t_1", [])], "空快照调 kill 但不带 pid"


def test_recover_skips_tasks_without_cwd(monkeypatch):
    """cwd 为空时没有归属判据，不得回落到进程自身目录探测后回收。"""
    stale = [("t_1", 1, 0, 0)]
    c = _ReadCursor(stale, detail_cwd="")
    db = _Db()
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: [])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(task["id"]))

    svc._recover_stale_dispatched()

    assert db.cur.updates == 0, "cwd 未确认的任务不得 requeue"
    assert killed == [], "cwd 未确认的任务不得杀进程"
    assert state["entered"] == 0, "cwd 未确认时不应进入回收事务"


def test_recover_skips_tasks_without_backend(monkeypatch):
    """runtime_id 缺失导致 backend 映射不可用：跳过，不按 opencode 默认探测回收。"""
    stale = [("t_1", 0, 0, 0)]
    c = _ReadCursor(stale)
    db = _Db()
    state = {"depth": 0, "entered": 0}
    killed = []
    monkeypatch.setattr(svc, "_rt_read_ctx", lambda: contextlib.nullcontext(c))
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", db)
    monkeypatch.setattr(agent_mod, "_stale_engine_pids", lambda *a, **k: [])
    monkeypatch.setattr(agent_mod, "_kill_stale_engine",
                        lambda task, backend, pids=None: killed.append(task["id"]))

    svc._recover_stale_dispatched()

    assert db.cur.updates == 0, "backend 未确认的任务不得 requeue"
    assert killed == [], "backend 未确认的任务不得杀进程"
    assert state["entered"] == 0, "backend 未确认时不应进入回收事务"


def test_stale_engine_pids_requires_cwd(monkeypatch):
    calls = []
    monkeypatch.setattr(os_adapter, "probe_process_snapshots_by_cwd",
                        lambda *a, **k: calls.append(a) or [])
    assert agent_mod._stale_engine_pids({"cwd": "", "id": "t_1"}) is None
    assert calls == [], "空 cwd 不得回落到进程自身目录探测"


def test_stale_engine_pids_attaches_start_ticks(monkeypatch):
    """快照随 pid 保存探测时 start-ticks，供终止侧识别 pid 复用。"""
    monkeypatch.setattr(os_adapter, "probe_process_by_cwd", lambda *a, **k: [100, 200])
    monkeypatch.setattr(os_adapter, "_proc_start_ticks",
                        lambda pid: {100: 11, 200: 22}[pid])
    assert agent_mod._stale_engine_pids({"cwd": "/tmp/wt", "id": "t_1"}) == [
        (100, 11), (200, 22)]


def test_kill_engine_pid_skips_reused_pid_by_start_ticks(monkeypatch):
    """快照 start-ticks 与当前不一致（pid 已被复用）时跳过初始终止，不误杀新进程。"""
    terminated = []

    def _fake_terminate(*a, **k):
        terminated.append((a, k))
        return {"killed": [4242], "escaped": [], "failed": [], "escalated": False}

    monkeypatch.setattr(os_adapter, "is_windows", lambda: False)
    monkeypatch.setattr(os_adapter, "proc_cwd", lambda pid: "/tmp/wt")
    monkeypatch.setattr(os_adapter, "dir_within", lambda p, r: True)
    monkeypatch.setattr(os_adapter, "_proc_start_ticks", lambda pid: 99)
    monkeypatch.setattr(os_adapter, "terminate_process_tree", _fake_terminate)

    # 快照记录的 start=10，当前 pid 4242 已是 start=99 的复用进程 → 跳过，不发信号。
    assert agent_mod._kill_engine_pid(
        4242, "/tmp/wt", "opencode", expected_start=10, rescan_workspace=False) is False
    assert terminated == [], "pid 复用（start-ticks 变化）时不得发初始终止信号"

    # start-ticks 一致（仍是快照里的旧进程）→ 正常走终止底层。
    assert agent_mod._kill_engine_pid(
        4242, "/tmp/wt", "opencode", expected_start=99, rescan_workspace=False) is True
    assert len(terminated) == 1


def test_pinned_kill_does_not_rescan_workspace(monkeypatch):
    """快照 kill 关闭 cwd 反查：回收后同 cwd 新引擎不会被并进终止名单。"""
    # 快照：目标 100 与同 cwd、父链已断、带执行器标记的进程 200。
    snap = {
        100: {"pid": 100, "state": "S", "ppid": 1, "pgid": 100,
              "cwd": "/tmp/wt", "cmdline": "opencode run", "age": 1, "start": 10},
        200: {"pid": 200, "state": "S", "ppid": 1, "pgid": 200,
              "cwd": "/tmp/wt", "cmdline": "opencode run", "age": 1, "start": 20},
    }
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", False)
    monkeypatch.setattr(os_adapter, "dir_within", lambda p, r: True)

    # pinned 路径：只保留快照子孙，不按 cwd 反查 → 同 cwd 新进程 200 不得并入。
    assert os_adapter.escaped_process_pids(
        100, snapshot=snap, rescan_workspace=False) == []
    # sweep 路径：缺省反查补齐组外逃逸进程。
    assert os_adapter.escaped_process_pids(100, snapshot=snap) == [200]


def test_probe_fails_closed_when_live_cwd_unreadable(monkeypatch):
    """pgrep 命中但存活进程 cwd 读不到：探测失败，不得返回空列表当作无匹配。"""
    class _R:
        returncode = 0
        stdout = "4242\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    monkeypatch.setattr(os_adapter, "proc_cwd", lambda pid: None)
    monkeypatch.setattr(os_adapter, "_proc_stat_tail",
                        lambda pid: ["S", 1, 1] + [0] * 17)
    with pytest.raises(os_adapter.ProcessProbeError):
        os_adapter.probe_process_by_cwd("opencode", "/tmp/wt")


def test_probe_skips_exited_pid(monkeypatch):
    """pgrep 命中但进程已退出：不是候选，返回空列表而非探测失败。"""
    class _R:
        returncode = 0
        stdout = "4242\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    monkeypatch.setattr(os_adapter, "proc_cwd", lambda pid: None)
    monkeypatch.setattr(os_adapter, "_proc_stat_tail", lambda pid: None)
    assert os_adapter.probe_process_by_cwd("opencode", "/tmp/wt") == []


def test_windows_terminate_escalates_to_force(monkeypatch):
    """Windows 上不响应 /T 的引擎必须在宽限后升级 /F，否则回收后仍新旧并跑。"""
    tasks = []

    class _R:
        def __init__(self, rc, out=""):
            self.returncode = rc
            self.stdout = out

    def _run(argv, **kw):
        tasks.append(argv)
        if argv[0] == "taskkill":
            return _R(0)
        return _R(0, '"node.exe","4242","Console","1","10 K"\n')

    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", True)
    monkeypatch.setattr(subprocess, "run", _run)

    facts = os_adapter.terminate_process_tree(4242, grace_seconds=0.01)
    assert facts["escalated"] is True
    assert any("/F" in argv for argv in tasks if argv[0] == "taskkill")


class _ClaimCursor:
    def __init__(self, row, update_rowcount=0):
        self.row = row
        self.update_rowcount = update_rowcount
        self.rowcount = 0
        self.sqls: list[str] = []
        self._rows = []

    def execute(self, sql, params=()):
        self.sqls.append(sql)
        if "SELECT credential_id FROM agent_runtimes" in sql:
            self._rows = [(0,)]
        elif "SELECT status, runtime_id, pool_agent_type, pool_engine_ids" in sql:
            self._rows = [self.row]
        elif sql.lstrip().upper().startswith("UPDATE AGENT_TASKS"):
            self.rowcount = self.update_rowcount
            self._rows = []
        else:
            self.rowcount = 0
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _ClaimDb:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass


def _run_claim(monkeypatch, row, holder="", update_rowcount=0):
    import src.kernel.lock_instrument as lock_mod
    from src.domains.runtime.engine import backend_health

    cur = _ClaimCursor(row, update_rowcount)
    state = {"depth": 0, "entered": 0}
    task_row = {
        "id": "t_1", "status": row[0], "runtime_id": row[1],
        "pool_agent_type": row[2], "pool_engine_ids": row[3],
        "pool_engine_uids": "", "pool_selector": "",
        "issue_session_id": "", "agent_session_id": holder,
    }
    snapshot = {"engine_uid": "", "tags": set(), "disk": None,
                "active_issue": set(), "active_agent": {holder} if holder else set()}
    monkeypatch.setattr(lock_mod, "lock_owner",
                        lambda name: contextlib.nullcontext())
    monkeypatch.setattr(backend_health, "claim_allowed", lambda *a, **k: True)
    monkeypatch.setattr(svc, "_recover_stale_dispatched", lambda: None)
    monkeypatch.setattr(svc, "_claim_runtime_candidates", lambda *a, **k: ["t_1"])
    monkeypatch.setattr(svc, "_claim_prepare_candidates",
                        lambda *a, **k: (["t_1"], {"t_1": task_row}, snapshot))
    monkeypatch.setattr(svc, "_claim_review_rows",
                        lambda *a, **k: {"t_1": task_row})
    monkeypatch.setattr(svc, "_active_session_snapshot",
                        lambda *a, **k: (set(), snapshot["active_agent"]))
    monkeypatch.setattr(svc, "_env_visibility_allows", lambda *a, **k: True)
    monkeypatch.setattr(svc, "_runtime_broadcast_enabled", lambda *a, **k: True)
    monkeypatch.setattr(svc, "_claim_capacity_gate", lambda *a, **k: False)
    monkeypatch.setattr(svc, "_claim_park_fragment", lambda *a, **k: (
        " AND (queue_parked_until IS NULL OR queue_parked_until <= ?)", ("2099",)))
    monkeypatch.setattr(svc, "_selector_guard_blocks", lambda *a, **k: False)
    monkeypatch.setattr(svc, "_disk_guard_blocks", lambda *a, **k: False)
    monkeypatch.setattr(svc, "_session_serial_holder", lambda *a, **k: holder)
    monkeypatch.setattr(svc, "db_lock", _LockProbe(state))
    monkeypatch.setattr(svc, "_rt_db", _ClaimDb(cur))

    out = svc.claim(1)
    updates = [s for s in cur.sqls
               if s.lstrip().upper().startswith("UPDATE AGENT_TASKS")]
    return out, updates


def test_claim_skips_candidate_no_longer_queued(monkeypatch):
    out, updates = _run_claim(monkeypatch, ("running", 1, "", ""))
    assert out is None and updates == []


def test_claim_skips_candidate_reassigned_to_other_runtime(monkeypatch):
    out, updates = _run_claim(monkeypatch, ("queued", 2, "", ""))
    assert out is None and updates == []


def test_claim_skips_candidate_when_session_slot_taken(monkeypatch):
    out, updates = _run_claim(monkeypatch, ("queued", 1, "", ""),
                              holder="t_sibling")
    assert out is None and updates == []


def test_claim_update_carries_park_guard(monkeypatch):
    _, updates = _run_claim(monkeypatch, ("queued", 1, "", ""),
                            update_rowcount=0)
    assert updates and "queue_parked_until" in updates[0]


def test_shares_ref_store_distinguishes_linked_worktree(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    admin = base / "worktrees" / "wt"
    admin.mkdir(parents=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    assert repogit._shares_ref_store(str(base), str(wt)) is True

    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    assert repogit._shares_ref_store(str(base), str(clone)) is False


def _load_gate_module():
    import importlib.util
    path = os.path.join(ROOT, "scripts", "check_lock_heavy_ops.py")
    spec = importlib.util.spec_from_file_location("lock_heavy_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gate_detects_list_literal_git_fetch():
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with db_lock:\n'
        '        _run_git(["-C", d, "fetch", "origin", "dev"])\n')
    body = tree.body[0].body[0].body
    assert "_run_git:fetch" in gate._heavy_labels(body)


def test_gate_detects_validate_issue_baseline():
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with _repo_lock(x):\n'
        '        _validate_issue_baseline(d, 1, "qa", "dev")\n')
    body = tree.body[0].body[0].body
    assert "_validate_issue_baseline" in gate._heavy_labels(body)


def test_gate_labels_prefetch_retry_as_explicit_exception():
    """``fetch=not _base_prefetched`` 运行时可能锁内 fetch，必须打独立标签纳入棘轮。"""
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with _repo_lock(x):\n'
        '        _branch_vs_baseline(a, b, c, fetch=not _base_prefetched)\n')
    body = tree.body[0].body[0].body
    assert "_branch_vs_baseline:prefetch_retry" in gate._heavy_labels(body)


def test_gate_detects_terminate_process_tree():
    """进程终止底层也是锁内重活：`_kill_engine_pid` 挪进锁内必须被棘轮拦截。"""
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with db_lock:\n'
        '        terminate_process_tree(1)\n')
    body = tree.body[0].body[0].body
    assert "terminate_process_tree" in gate._heavy_labels(body)


def test_gate_labels_base_ref_visible_fetch():
    """``fetch=not _base_ref_visible`` 是共享 refs 不可见时的锁内 fetch 显式例外。"""
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with _repo_lock(x):\n'
        '        _refresh_baseline_ref(a, b, fetch=not _base_ref_visible)\n')
    body = tree.body[0].body[0].body
    assert "_refresh_baseline_ref:base_ref_visible_fetch" in gate._heavy_labels(body)


def test_gate_skips_literal_fetch_false():
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with _repo_lock(x):\n'
        '        _branch_vs_baseline(a, b, c, fetch=False)\n')
    body = tree.body[0].body[0].body
    assert gate._heavy_labels(body) == []


def test_lock_heavy_gate_script_passes():
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "check_lock_heavy_ops.py")],
        cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_gate_detects_reset_as_rebase_class_verb():
    """`reset --hard` 与 rebase 同属锁内工作区重写，必须被重活动词拦截（#7677）。"""
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with _repo_lock(x):\n'
        '        _run_git(["-C", d, "reset", "--hard", ref])\n')
    body = tree.body[0].body[0].body
    assert "_run_git:reset" in gate._heavy_labels(body)


def test_gate_detects_per_candidate_select_in_lock_loop():
    """锁内 for 循环里逐候选 `WHERE id=?` 重读应判 per_candidate_sql（#7677）。"""
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with db_lock:\n'
        '        for tid in cand:\n'
        '            c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id=?", (tid,))\n')
    body = tree.body[0].body[0].body
    assert gate._per_candidate_sql_labels(body) == ["per_candidate_sql"]


def test_gate_allows_event_seq_tail_and_update():
    """认领成功后的固定 `SELECT event_seq` 回读与原子 UPDATE 不算逐候选放大。"""
    gate = _load_gate_module()
    tree = ast.parse(
        'def f():\n'
        '    with db_lock:\n'
        '        for tid in cand:\n'
        '            c.execute("UPDATE agent_tasks SET status=? WHERE id=? AND status=?", (a, tid, b))\n'
        '            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (tid,))\n')
    body = tree.body[0].body[0].body
    assert gate._per_candidate_sql_labels(body) == []


def test_claim_lock_block_has_no_per_candidate_select():
    """#7677：claim 锁块内不得再出现逐候选 SELECT；复核只按候选集合批量取。"""
    gate = _load_gate_module()
    assert gate._per_candidate_sql_labels(_claim_lock_body().body) == []
