"""Ghost running task regression: a `running` row must always carry started_at.

Phenomenon: worker receipts (POST /tasks/{id}/start and the messages auto-fix
branch) call update_task_status(task_id, "running") which used to write `status`
only. After a requeue reset the same row (status=queued, runtime_id=0,
started_at=NULL), a late receipt flipped it back to `running` with no engine and
no start timestamp. Such a row is skipped by every reclaim path (they all match
on started_at) and still occupies the per-issue serial slot, so tasks behind it
queue forever while the related event stays `running`.

Guards under test:
1. update_task_status("running") fills started_at server-side when missing and
   never overwrites an existing one;
2. task_owned_by_credential rejects a receipt for a task that is not bound to an
   engine of the calling credential (requeued rows have runtime_id=0);
3. the no-progress sweep no longer skips rows without started_at (falls back to
   created_at) and can requeue / finalize them;
4. the task_start route returns 409 for terminal / stale receipts.
"""
from datetime import datetime, timedelta, timezone

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service, scheduler

RT_A = 9751
RT_B = 9752
CRED_A = 89751
CRED_B = 89752


def _iso(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_ghost%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_ghost%'")
        c.execute("DELETE FROM agent_runtimes WHERE id IN (?,?)", (RT_A, RT_B))
        db.commit()


def _seed(task_id, *, status="running", started_at=None, created_minutes_ago=20,
          runtime_id=0, attempts=1, errors=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, issue_session_id, runtime_id, "
            "repo_key, agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, runtime_session_id, started_at, created_at, attempts, pool_tag, "
            "pool_agent_type, errors) "
            "VALUES (?, 'sess-ghost', 'iss-ghost', ?, 'ghost/repo', 'vod', 'issue_opened', "
            "?, 'x', '', '{}', '{}', '#9001', 'sess-rt', ?, ?, ?, 'vod', 'vod', ?)",
            (task_id, runtime_id, status, started_at, _iso(created_minutes_ago),
             attempts, errors))
        db.commit()


def _seed_engines():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, "
                  "healthy, installed, busy_slots, max_concurrent) "
                  "VALUES (?, 'ghost-a', ?, 'online', 1, 1, 0, 20)", (RT_A, CRED_A))
        c.execute("INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, "
                  "healthy, installed, busy_slots, max_concurrent) "
                  "VALUES (?, 'ghost-b', ?, 'online', 1, 1, 0, 20)", (RT_B, CRED_B))
        db.commit()


def _row(task_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, started_at, attempts, errors FROM agent_tasks WHERE id=?",
                  (task_id,))
        return c.fetchone()


def setup_function(_fn):
    """每个用例前重建隔离数据（等价 autouse fixture，不想用装饰器写法）。"""
    _clean()
    _seed_engines()


def teardown_function(_fn):
    _clean()


def test_running_without_started_at_gets_filled():
    _seed("t_ghost_a1", status="running", started_at=None)
    service.update_task_status("t_ghost_a1", "running")
    status, started_at, _attempts, _errs = _row("t_ghost_a1")
    assert status == "running"
    assert started_at, "running 必须带 started_at，否则任何回收口径都扫不到该行"


def test_existing_started_at_is_not_overwritten():
    keep = _iso(5)
    _seed("t_ghost_a2", status="running", started_at=keep)
    service.update_task_status("t_ghost_a2", "running")
    assert _row("t_ghost_a2")[1] == keep, "重复上报属幂等，不得刷新开始时间"


def test_ownership_guard_rejects_unbound_task():
    _seed("t_ghost_a3", status="queued", runtime_id=0)
    allowed, why = service.task_owned_by_credential("t_ghost_a3", CRED_A)
    assert (allowed, why) == (False, "no_engine_bound")


def test_ownership_guard_matches_credential():
    _seed("t_ghost_a4", status="running", started_at=_iso(1), runtime_id=RT_A)
    assert service.task_owned_by_credential("t_ghost_a4", CRED_A)[0] is True
    allowed, why = service.task_owned_by_credential("t_ghost_a4", CRED_B)
    assert allowed is False and why == "credential_mismatch"


def test_sweep_requeues_ghost_row_without_started_at():
    _seed("t_ghost_g1", status="running", started_at=None, created_minutes_ago=20)
    scheduler._sweep_no_progress_tasks()
    status, started_at, attempts, errors = _row("t_ghost_g1")
    assert status == "queued", "无 started_at 的 running 行必须被回炉，不得永久跳过"
    assert not (started_at or "").strip()
    assert attempts == 2
    assert "started_at_missing" in (errors or ""), "诊断必须标注本次判据来自兜底计时"


def test_sweep_finalizes_ghost_row_after_requeue_limit():
    prior = '[{"error_code": "NO_PROGRESS_REQUEUE"}]'
    _seed("t_ghost_g2", status="running", started_at=None, created_minutes_ago=20,
          errors=prior)
    scheduler._sweep_no_progress_tasks()
    assert _row("t_ghost_g2")[0] == "failed", "重派上限耗尽后幽灵行必须收口，不能继续挂着"


def test_sweep_keeps_active_task_alive():
    _seed("t_ghost_n1", status="running", started_at=_iso(1), created_minutes_ago=10)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO task_messages (task_id, seq, type, content, created_at) "
                  "VALUES ('t_ghost_n1', 1, 'text', 'progress', ?)", (_iso(0.5),))
        db.commit()
    scheduler._sweep_no_progress_tasks()
    assert _row("t_ghost_n1")[0] == "running", "正常执行中的任务不得被兜底判据误杀"


def _route_start(task_id, credential_id):
    from fastapi import HTTPException
    from src.domains.runtime.routes import runtime as rt_routes
    try:
        body = rt_routes.runtime_task_start(task_id, credential_id)
        return 200, body
    except HTTPException as e:
        return e.status_code, e.detail


def test_task_start_rejects_foreign_credential():
    _seed("t_ghost_r1", status="running", started_at=_iso(2), runtime_id=RT_A)
    code, _ = _route_start("t_ghost_r1", CRED_B)
    assert code == 409, "别的凭证不得声称接了本任务"


def test_task_start_idempotent_for_owner():
    _seed("t_ghost_r2", status="running", started_at=_iso(2), runtime_id=RT_A)
    code, body = _route_start("t_ghost_r2", CRED_A)
    assert code == 200 and body == {"status": "running"}


def test_task_start_rejects_terminal_task():
    _seed("t_ghost_r3", status="failed", started_at=_iso(9), runtime_id=RT_A)
    code, _ = _route_start("t_ghost_r3", CRED_A)
    assert code == 409, "终态任务不得被迟到回执刷回 running"


def test_task_start_rejects_requeued_task():
    _seed("t_ghost_r4", status="queued", runtime_id=0)
    code, _ = _route_start("t_ghost_r4", CRED_A)
    assert code == 409, "重派复位(runtime_id=0)的任务必须拒绝迟到回执（幽灵态入口）"

class _ScriptedCursor:
    """只回放 SELECT 结果、UPDATE 一律报告 0 行的假游标（模拟「执行已被取代」）。"""

    def __init__(self, rows, rowcount=0):
        self._rows = list(rows)
        self.rowcount = rowcount

    def execute(self, sql, params=()):
        self._last_sql = sql
        return self

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        return []


class _ScriptedDb:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True


def test_finalize_superseded_ghost_row_skips_terminal_side_effects(monkeypatch):
    """stage① 通过、stage③ 命中 0 行（幽灵行在锁外窗口被 requeue + 重新 claim）。

    IS NULL 乐观条件必须和 started_at=? 分支一样配 rowcount 门：命中 0 行就放弃，
    否则会继续扣新执行的 busy_slot、结算 session、把事件级联成 failed 并吊销新执行
    的 session token（#3741 同类「旧执行收口打穿新执行」）。
    """
    fake = _ScriptedDb(_ScriptedCursor([("running", RT_A, None), ("running", RT_A, None)],
                                       rowcount=0))
    monkeypatch.setattr(service, "_rt_db", fake)
    calls = []
    monkeypatch.setattr(service, "release_busy_slot",
                        lambda *a, **k: calls.append("busy_slot"))
    monkeypatch.setattr(service, "_cascade_event_terminal",
                        lambda *a, **k: calls.append("cascade") or False)
    from src.domains.runtime.engine import session_guard
    monkeypatch.setattr(session_guard, "note_claim_outcome",
                        lambda *a, **k: calls.append("session"))

    service.update_task_status("t_ghost_supersede", "failed",
                               expect_started_at_is_null=True)

    assert calls == [], f"命中 0 行后不得产生任何终态副作用，实际: {calls}"
    assert fake.committed is False, "supersede 分支不得提交事务"


def test_finalize_ghost_row_happy_path_still_terminal():
    """反向兜底：真命中幽灵行时仍然正常收口（rowcount 门不得把正常路径一起关掉）。"""
    _seed("t_ghost_sup_ok", status="running", started_at=None, runtime_id=0)
    service.update_task_status("t_ghost_sup_ok", "failed",
                               expect_started_at_is_null=True)
    assert _row("t_ghost_sup_ok")[0] == "failed"


def _route_fail(task_id, credential_id, run_token=None):
    from fastapi import HTTPException
    from src.domains.runtime.routes import runtime as rt_routes
    body = rt_routes.FailBody(error="boom", exit_code=1, run_token=run_token or "")
    try:
        return 200, rt_routes.runtime_task_fail(task_id, body, credential_id)
    except HTTPException as e:
        return e.status_code, e.detail


def test_fail_without_run_token_rejects_foreign_engine():
    """旧 worker 把 task_start 的 409 当网络失败后调 fail（不带 run_token）：
    空 token 跳过 stale 校验，会把另一台引擎正在执行的任务判死。必须拒绝。"""
    _seed("t_ghost_f1", status="running", started_at=_iso(1), runtime_id=RT_A)
    code, detail = _route_fail("t_ghost_f1", CRED_B)
    assert code == 409, f"跨引擎的迟到 fail 必须被拒绝，实际 {code} {detail}"
    assert _row("t_ghost_f1")[0] == "running", "被拒绝的 fail 不得改动任务状态"


def test_fail_without_run_token_accepts_owning_engine():
    _seed("t_ghost_f2", status="running", started_at=_iso(1), runtime_id=RT_A)
    code, _ = _route_fail("t_ghost_f2", CRED_A)
    assert code == 200
    assert _row("t_ghost_f2")[0] == "failed", "归属引擎自己的 fail 必须照常生效"
