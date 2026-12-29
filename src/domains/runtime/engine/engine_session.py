"""Issue #7705：任务引擎会话互斥与工作区/分支租约隔离的会话登记。

承载「同一 task_id 任意时刻至多一个活跃 engine 会话」约束：
- 会话启动前登记；若同 task 已有未终态活跃会话，先将其收敛为 aborted，
  收敛失败则拒绝新会话启动；
- 任务终态写回时关闭对应执行代次的活跃会话；
- 提供 ``has_active_session`` 给 redispatch 入口做上一轮会话未终态的前置判定。

登记表使用 canonical DDL（schema_ddl._TASK_ENGINE_SESSIONS_DDL），并对存量库
惰性 CREATE TABLE IF NOT EXISTS，不依赖迁移版本。所有写入在 runtime 域
``db_lock`` 下执行；读探测失败按无活跃会话降级，不阻断任务终态。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile
from src.domains.runtime.schema_ddl import _TASK_ENGINE_SESSIONS_DDL as DDL
try:
    from src.domains.insight.observability import ENGINE_SESSION as _METRIC_SESSION
except ImportError:
    class _NoopMetric:
        def labels(self, *a, **k):
            return self

        def inc(self, *a, **k):
            pass

    _METRIC_SESSION = _NoopMetric()

TABLE = "grape_t_task_engine_sessions"
STATUS_ACTIVE = "active"
STATUS_FINISHED = "finished"
STATUS_ABORTED = "aborted"
ACTIVE_TASK_STATUSES = ("dispatched", "running", "pending_self_report")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ctx():
    from src.domains.runtime.engine import service as svc
    db = getattr(svc, "_rt_db", None)
    lock = getattr(svc, "db_lock", None)
    if db is not None and lock is not None:
        return db, lock
    from src.kernel import session_manager as sm
    return sm.db, sm.db_lock


def _is_missing_table(exc: BaseException) -> bool:
    s = str(exc).lower()
    return ("no such table" in s or "doesn't exist" in s or "unknown table" in s
            or "no such column" in s)


def _ensure_table(cursor) -> None:
    cursor.execute(DDL)


def _row_to_dict(row) -> dict:
    return {
        "id": row[0] or "",
        "task_id": row[1] or "",
        "runtime_id": int(row[2] or 0),
        "runtime_session_id": row[3] or "",
        "generation": row[4] or "",
        "cwd": row[5] or "",
        "status": row[6] or "",
        "error": row[7] or "",
        "started_at": row[8] or "",
        "ended_at": row[9] or "",
    }


def list_active_sessions(task_id: str) -> list[dict]:
    """该任务当前未终态的活跃会话（runtime_session_id 非空）。"""
    tid = str(task_id or "")
    if not tid:
        return []
    db, lock = _ctx()
    try:
        with lock:
            c = db.cursor()
            try:
                rows = c.execute(
                    "SELECT id, task_id, runtime_id, runtime_session_id, generation, "
                    "cwd, status, error, started_at, ended_at FROM " + TABLE + " "
                    "WHERE task_id=? AND status=? AND runtime_session_id!=''",
                    (tid, STATUS_ACTIVE)).fetchall()
            except Exception as exc:
                if _is_missing_table(exc):
                    return []
                raise
            return [_row_to_dict(r) for r in (rows or [])]
    except Exception as exc:
        log.debug(f"engine_session: list_active failed task={tid}: {exc}")
        return []


def has_active_session(task_id: str) -> bool:
    """任务是否存在未终态活跃引擎会话（registry 命中或 task 行有非空会话指针）。"""
    tid = str(task_id or "")
    if not tid:
        return False
    if list_active_sessions(tid):
        return True
    db, lock = _ctx()
    try:
        with lock:
            c = db.cursor()
            row = c.execute(
                "SELECT status, COALESCE(runtime_session_id,'') FROM agent_tasks WHERE id=?",
                (tid,)).fetchone()
            if not row:
                return False
            status = str(row[0] or "").strip().lower()
            return status in ACTIVE_TASK_STATUSES and bool(str(row[1] or "").strip())
    except Exception as exc:
        log.debug(f"engine_session: task row probe skipped task={tid}: {exc}")
        return False


def _release_superseded_lease(cwd: str, task_id: str, session_id: str) -> None:
    if not cwd or not session_id:
        return
    try:
        from src.domains.runtime.engine import repogit
        repogit.release_workspace_lease(cwd, task_id=task_id, session_id=session_id)
    except Exception as exc:
        log.debug(f"engine_session: release superseded lease skipped "
                  f"task={task_id} session={session_id}: {exc}")


def register_session_start(task_id: str, *, runtime_id: int = 0,
                           runtime_session_id: str = "", generation: str = "",
                           cwd: str = "", session_id: str = "") -> dict:
    """登记一次 engine 会话启动；同 task 存在活跃会话时先收敛旧会话。

    返回 ``{"ok": bool, "session_id": str, "cancelled": [...], "reason": str}``。
    旧会话收敛失败（仍残留 active）时拒绝新会话，保证至多一个活跃会话。
    """
    tid = str(task_id or "")
    if not tid:
        return {"ok": True, "session_id": "", "cancelled": [], "reason": ""}
    with feature_span("engine_session.register_start", {"task_id": tid}), \
         feature_profile({"feature": "engine_session", "operation": "register_start"}):
        return _register_session_start_impl(
            task_id, runtime_id=runtime_id, runtime_session_id=runtime_session_id,
            generation=generation, cwd=cwd, session_id=session_id)


def _register_session_start_impl(task_id: str, *, runtime_id: int = 0,
                                 runtime_session_id: str = "", generation: str = "",
                                 cwd: str = "", session_id: str = "") -> dict:
    tid = str(task_id or "")
    if not tid:
        return {"ok": True, "session_id": "", "cancelled": [], "reason": ""}
    sid = str(session_id or uuid.uuid4().hex)
    gen = str(generation or "")
    now = _now_iso()
    db, lock = _ctx()
    with lock:
        c = db.cursor()
        try:
            _ensure_table(c)
            rows = c.execute(
                "SELECT id, generation, runtime_session_id, cwd FROM " + TABLE + " "
                "WHERE task_id=? AND status=?", (tid, STATUS_ACTIVE)).fetchall()
            active = [(_r[0] or "", _r[1] or "", _r[2] or "", _r[3] or "")
                      for _r in (rows or [])]
            if gen:
                for old_id, old_gen, old_sid, _old_cwd in active:
                    if old_gen == gen and (
                            (runtime_session_id and old_sid == str(runtime_session_id))
                            or old_id == sid):
                        return {"ok": True, "session_id": old_id, "cancelled": [],
                                "reason": "idempotent"}
            cancelled: list[str] = []
            superseded: list[tuple[str, str, str]] = []
            for old_id, _old_gen, _old_sid, old_cwd in active:
                if old_id == sid:
                    continue
                cur = c.execute(
                    "UPDATE " + TABLE + " SET status=?, ended_at=?, updated_at=?, error=? "
                    "WHERE id=? AND status=?",
                    (STATUS_ABORTED, now, now, "superseded_by_new_session",
                     old_id, STATUS_ACTIVE))
                if int(getattr(cur, "rowcount", 0) or 0) > 0:
                    cancelled.append(old_id)
                    superseded.append((old_id, old_cwd, _old_sid))
            remaining = c.execute(
                "SELECT id FROM " + TABLE + " WHERE task_id=? AND status=?",
                (tid, STATUS_ACTIVE)).fetchall()
            leftover = [str(_r[0] or "") for _r in (remaining or []) if str(_r[0] or "") != sid]
            if leftover:
                db.rollback()
                return {"ok": False, "session_id": "", "cancelled": cancelled,
                        "reason": "cancel_failed"}
            rsv = str(runtime_session_id or sid)
            c.execute(
                "INSERT INTO " + TABLE + " (id, task_id, runtime_id, runtime_session_id, "
                "generation, cwd, status, error, started_at, ended_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, '', ?, ?)",
                (sid, tid, int(runtime_id or 0), rsv, gen, str(cwd or ""),
                 STATUS_ACTIVE, now, now, now))
            db.commit()
        except Exception as exc:
            try:
                db.rollback()
            except Exception as _rb_e:
                log.debug(f"engine_session: rollback failed task={tid}: {_rb_e}")
            log.warning(f"engine_session: register failed task={tid}: {exc}")
            _METRIC_SESSION.labels(status="failed").inc()
            return {"ok": False, "session_id": "", "cancelled": [],
                    "reason": "session_register_failed"}
    for old_id, old_cwd, old_sid in superseded:
        _release_superseded_lease(old_cwd, tid, old_id or old_sid)
    if cancelled:
        _METRIC_SESSION.labels(status="superseded").inc(len(cancelled))
        log.info(f"engine_session: task {tid} superseded old session(s) {cancelled} "
                 f"new_session={sid}")
    _METRIC_SESSION.labels(status="active").inc()
    return {"ok": True, "session_id": sid, "cancelled": cancelled, "reason": ""}


def start_session_for_task(task_id: str, *, runtime_id: int = 0,
                           runtime_session_id: str = "", cwd: str = "",
                           generation: str = "") -> dict:
    """执行入口调用：读取任务当前执行代次（started_at）并登记会话。"""
    tid = str(task_id or "")
    if not tid:
        return {"ok": True, "session_id": "", "cancelled": [], "reason": ""}
    gen = str(generation or "")
    if not gen:
        db, lock = _ctx()
        try:
            with lock:
                c = db.cursor()
                row = c.execute(
                    "SELECT COALESCE(started_at,'') FROM agent_tasks WHERE id=?",
                    (tid,)).fetchone()
                gen = str(row[0] or "") if row else ""
        except Exception as exc:
            log.debug(f"engine_session: started_at probe skipped task={tid}: {exc}")
    if not gen:
        gen = _now_iso()
    return register_session_start(
        tid, runtime_id=runtime_id, runtime_session_id=runtime_session_id,
        generation=gen, cwd=cwd)


def finish_session(task_id: str, *, generation: str = "", session_id: str = "",
                   status: str = STATUS_FINISHED, reason: str = "") -> int:
    """任务终态/会话结束时关闭活跃会话；只关闭匹配代次/会话的记录。"""
    tid = str(task_id or "")
    if not tid:
        return 0
    with feature_span("engine_session.finish", {"task_id": tid}), \
         feature_profile({"feature": "engine_session", "operation": "finish"}):
        return _finish_session_impl(
            task_id, generation=generation, session_id=session_id,
            status=status, reason=reason)


def _finish_session_impl(task_id: str, *, generation: str = "", session_id: str = "",
                         status: str = STATUS_FINISHED, reason: str = "") -> int:
    tid = str(task_id or "")
    if not tid:
        return 0
    now = _now_iso()
    db, lock = _ctx()
    closed: list[tuple[str, str]] = []
    try:
        with lock:
            c = db.cursor()
            _ensure_table(c)
            try:
                if session_id:
                    rows = c.execute(
                        "SELECT id, cwd FROM " + TABLE + " WHERE task_id=? AND id=? AND status=?",
                        (tid, str(session_id), STATUS_ACTIVE)).fetchall()
                elif generation:
                    rows = c.execute(
                        "SELECT id, cwd FROM " + TABLE + " WHERE task_id=? AND generation=? "
                        "AND status=?", (tid, str(generation), STATUS_ACTIVE)).fetchall()
                else:
                    rows = c.execute(
                        "SELECT id, cwd FROM " + TABLE + " WHERE task_id=? AND status=?",
                        (tid, STATUS_ACTIVE)).fetchall()
            except Exception as _sel_e:
                if _is_missing_table(_sel_e):
                    return 0
                raise
            closed = [(str(_r[0] or ""), str(_r[1] or "")) for _r in (rows or [])]
            if session_id:
                cur = c.execute(
                    "UPDATE " + TABLE + " SET status=?, ended_at=?, updated_at=?, error=? "
                    "WHERE task_id=? AND id=? AND status=?",
                    (status, now, now, str(reason or ""), tid, str(session_id), STATUS_ACTIVE))
            elif generation:
                cur = c.execute(
                    "UPDATE " + TABLE + " SET status=?, ended_at=?, updated_at=?, error=? "
                    "WHERE task_id=? AND generation=? AND status=?",
                    (status, now, now, str(reason or ""), tid, str(generation), STATUS_ACTIVE))
            else:
                cur = c.execute(
                    "UPDATE " + TABLE + " SET status=?, ended_at=?, updated_at=?, error=? "
                    "WHERE task_id=? AND status=?",
                    (status, now, now, str(reason or ""), tid, STATUS_ACTIVE))
            n = int(getattr(cur, "rowcount", 0) or 0)
            db.commit()
    except Exception as exc:
        if not _is_missing_table(exc):
            log.debug(f"engine_session: finish skipped task={tid}: {exc}")
        try:
            db.rollback()
        except Exception as _rb_e:
            log.debug(f"engine_session: finish rollback skipped task={tid}: {_rb_e}")
        return 0
    for _sid, _cwd in closed:
        _release_superseded_lease(_cwd, tid, _sid)
    if n:
        _METRIC_SESSION.labels(status=status).inc(n)
    return n