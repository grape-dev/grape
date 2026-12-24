"""管理员杀箱后的控制面收敛（admin kill 主路径，不再是 sweeper 兜底）。

被测：
  src/domains/runtime/public/__init__.py::converge_admin_sandbox_kill
  src/domains/runtime/public/__init__.py::cloud_sandbox_kill_target
  src/domains/runtime/public/__init__.py::_all_open_cloud_sandbox_rows 之外的 runtime 单源写

覆盖：
1. 台账 running + 任务 running → 同一次调用内 killed/failed，终态列/时间戳写入；
2. dispatched 任务同样收敛；queued 任务不动（状态机边界）；
3. 幂等：第二次调用 already=true，不再改写；
4. 箱不存在 → status=not_found，前置只读返回 None；
5. 无关联任务 / 任务已终态 → 只收敛需要收敛的部分；
6. 旧库形态缺 terminal_reason / tombstone_at 列 → 跳过可选列，不抛错。
"""
from datetime import datetime, timezone

from src.domains.runtime.public import (
    cloud_sandbox_kill_target,
    converge_admin_sandbox_kill,
)
from src.kernel import db_registry

SBX = "sbx-converge-0001"
SBX_NO_TASK = "sbx-converge-no-task"
SBX_TERMINAL_TASK = "sbx-converge-terminal-task"
SBX_KILLED_TASK_RUNNING = "sbx-converge-killed-task-running"
SBX_OPTIONAL_COLS = "sbx-converge-optional-cols"
SBX_MISSING = "sbx-converge-missing"
TASK = "t_converge_running"
TASK_DISPATCHED = "t_converge_dispatched"
TASK_QUEUED = "t_converge_queued"
TASK_DONE = "t_converge_done"


def _cleanup():
    with db_registry.cursor_for("runtime", write=True) as c:
        for sid in (SBX, SBX_NO_TASK, SBX_TERMINAL_TASK, SBX_KILLED_TASK_RUNNING,
                    SBX_OPTIONAL_COLS, SBX_MISSING):
            c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,))
        for tid in (TASK, TASK_DISPATCHED, TASK_QUEUED, TASK_DONE):
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))


def _seed_sandbox(sandbox_id: str, *, state: str = "running", task_id: str = ""):
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,))
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes "
            "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, "
            "created_at, last_refresh_at, desired_state, observed_at, generation, "
            "task_id, terminal_reason, tombstone_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"row-{sandbox_id}", "25", "gitcode:test/repo", sandbox_id, "cubesandbox",
             "p-converge", state, now, now, state, now, 1, task_id, "", ""))


def _seed_task(task_id: str, status: str = "running"):
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, prompt, "
            "repo_key, issue_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, f"session-{task_id}", 1, status, "converge test",
             "gitcode:test/repo", "25", datetime.now(timezone.utc).isoformat()))


def _sandbox_row(sandbox_id: str):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT state, terminal_reason, tombstone_at, last_refresh_at, "
                  "observed_at, desired_state, generation, task_id "
                  "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,))
        return c.fetchone()


def _task_row(task_id: str):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT status, exit_code, completed_at, errors, result_text "
                  "FROM agent_tasks WHERE id=?", (task_id,))
        return c.fetchone()


def setup_function(_fn):
    _cleanup()


def teardown_function(_fn):
    _cleanup()


def test_converge_running_sandbox_and_running_task():
    _seed_sandbox(SBX, task_id=TASK)
    _seed_task(TASK, "running")

    out = converge_admin_sandbox_kill(SBX, actor="console-admin")

    assert out["status"] == "killed"
    assert out["sandbox_id"] == SBX
    assert out["sandbox_state"] == "killed"
    assert out["task_id"] == TASK
    assert out["task_state"] == "failed"
    assert out["task_converged"] is True
    assert out["applied"] is True
    assert out["already"] is False
    assert out["reason"] == "admin_killed"

    row = _sandbox_row(SBX)
    assert row[0] == "killed"
    assert row[1] == "admin_killed", "terminal_reason 必须记录 admin_killed"
    assert row[2], "tombstone_at 终态时间戳必须写入"
    assert row[3], "last_refresh_at 更新时间必须写入"
    assert row[4], "observed_at 必须写入"
    assert row[5] == "killed", "desired_state 应与终态一致"
    assert int(row[6] or 0) == 2, "generation 必须推进以压制迟到旧代次"

    task = _task_row(TASK)
    assert task[0] == "failed"
    assert task[1] == -1
    assert task[2], "completed_at 必须写入"
    assert "admin killed" in (task[3] or "")
    assert f"sandbox {SBX}" in (task[3] or "")
    assert "console-admin" in (task[3] or "")
    assert "admin killed" in (task[4] or "")


def test_converge_is_idempotent_on_second_call():
    _seed_sandbox(SBX, task_id=TASK)
    _seed_task(TASK, "running")
    assert converge_admin_sandbox_kill(SBX)["already"] is False

    again = converge_admin_sandbox_kill(SBX)
    assert again["status"] == "killed"
    assert again["sandbox_state"] == "killed"
    assert again["task_state"] == "failed"
    assert again["task_converged"] is False
    assert again["applied"] is False
    assert again["already"] is True


def test_converge_unknown_sandbox_returns_not_found():
    assert cloud_sandbox_kill_target(SBX_MISSING) is None
    out = converge_admin_sandbox_kill(SBX_MISSING)
    assert out["status"] == "not_found"
    assert out["sandbox_state"] == "not_found"
    assert out["task_state"] == ""
    assert out["already"] is False
    assert out["applied"] is False


def test_converge_dispatched_task_is_converged_too():
    _seed_sandbox(SBX, task_id=TASK_DISPATCHED)
    _seed_task(TASK_DISPATCHED, "dispatched")

    out = converge_admin_sandbox_kill(SBX)
    assert out["task_state"] == "failed"
    assert out["task_converged"] is True
    assert _task_row(TASK_DISPATCHED)[0] == "failed"


def test_converge_leaves_queued_task_untouched():
    """queued 是「待重新认领」状态，不在 desync 收敛集合内，不得误杀。"""
    _seed_sandbox(SBX, task_id=TASK_QUEUED)
    _seed_task(TASK_QUEUED, "queued")

    out = converge_admin_sandbox_kill(SBX)
    assert out["sandbox_state"] == "killed"
    assert out["task_state"] == "queued"
    assert out["task_converged"] is False
    assert _task_row(TASK_QUEUED)[0] == "queued"


def test_converge_without_task_only_touches_ledger():
    _seed_sandbox(SBX_NO_TASK, task_id="")

    out = converge_admin_sandbox_kill(SBX_NO_TASK)
    assert out["sandbox_state"] == "killed"
    assert out["task_state"] == ""
    assert out["already"] is False
    assert _sandbox_row(SBX_NO_TASK)[0] == "killed"
    assert converge_admin_sandbox_kill(SBX_NO_TASK)["already"] is True


def test_converge_killed_ledger_with_running_task_reports_applied():
    """台账已 killed 但任务仍 running：仍需收敛任务，already 不能误报 true。"""
    _seed_sandbox(SBX_KILLED_TASK_RUNNING, state="killed", task_id=TASK)
    _seed_task(TASK, "running")

    out = converge_admin_sandbox_kill(SBX_KILLED_TASK_RUNNING)
    assert out["sandbox_state"] == "killed"
    assert out["task_state"] == "failed"
    assert out["task_converged"] is True
    assert out["applied"] is True
    assert out["already"] is False
    assert converge_admin_sandbox_kill(SBX_KILLED_TASK_RUNNING)["already"] is True


def test_converge_terminal_task_is_idempotent():
    _seed_sandbox(SBX_TERMINAL_TASK, state="killed", task_id=TASK_DONE)
    _seed_task(TASK_DONE, "cancelled")

    out = converge_admin_sandbox_kill(SBX_TERMINAL_TASK)
    assert out["sandbox_state"] == "killed"
    assert out["task_state"] == "cancelled"
    assert out["task_converged"] is False
    assert out["already"] is True
    assert _task_row(TASK_DONE)[0] == "cancelled"


def test_converge_skips_missing_optional_columns(monkeypatch):
    """旧库没有 terminal_reason/tombstone_at：按 table_columns 探测后跳过，不抛错。"""
    _seed_sandbox(SBX_OPTIONAL_COLS, task_id=TASK)
    _seed_task(TASK, "running")

    from src.kernel import ddl_safety

    monkeypatch.setattr(
        ddl_safety, "table_columns",
        lambda c, table: ["state", "last_refresh_at", "observed_at",
                          "desired_state", "generation"])

    out = converge_admin_sandbox_kill(SBX_OPTIONAL_COLS, reason="admin_killed")
    assert out["sandbox_state"] == "killed"
    row = _sandbox_row(SBX_OPTIONAL_COLS)
    assert row[0] == "killed"
    assert row[1] == "", "缺 terminal_reason 列时不得硬写"
    assert row[2] == "", "缺 tombstone_at 列时不得硬写"
    assert row[3], "last_refresh_at 仍应按现有列更新"


def test_kill_target_read_returns_identity_fields():
    _seed_sandbox(SBX, task_id=TASK)
    target = cloud_sandbox_kill_target(SBX)
    assert target is not None
    assert target["sandbox_id"] == SBX
    assert target["state"] == "running"
    assert target["task_id"] == TASK
    assert target["provider_id"] == "p-converge"