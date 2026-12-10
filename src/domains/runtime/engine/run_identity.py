from __future__ import annotations

import uuid

from src.kernel.config import log

__all__ = ["new_run_id", "allocate_run_id", "run_id_exists", "RunIdConflictError",
           "new_unique_task_id", "ensure_task_run", "get_task_run",
           "inject_run_env", "bind_takeover_session", "merge_event_run_payload",
           "event_run_id_like_patterns", "dumps_event_payload"]

RUN_ID_REGISTRY_TABLE = "grape_t_run_id_registry"
_RUN_ID_MAX_ATTEMPTS = 8


class RunIdConflictError(RuntimeError):

    code = "RUN_ID_CONFLICT"

    def __init__(self, message: str = "", attempts: int = 0):
        self.attempts = int(attempts or 0)
        super().__init__(f"{self.code}: {message or 'run_id allocation exhausted'}"
                         f" (attempts={self.attempts})")


def dumps_event_payload(payload: dict) -> str:
    import json as _json
    return _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def event_run_id_like_patterns(run_id: str) -> tuple[str, str]:
    return f'%"run_id":"{run_id}"%', f'%"run_id": "{run_id}"%'


def _is_missing_column_error(exc: Exception) -> bool:
    _m = str(exc).lower()
    return ("no such column" in _m or "unknown column" in _m
            or "1054" in _m or "1146" in _m)


def _log_degrade(op: str, exc: Exception, **fields) -> None:
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    if _is_missing_column_error(exc):
        log.warning(f"run_identity: {op} degraded (缺列/迁移未跑) {detail}: {exc}")
    else:
        log.error(f"run_identity: {op} degraded (非缺列错误，需排查) {detail}: {exc}")


def new_run_id() -> str:
    return uuid.uuid4().hex


def _missing_table_error(exc: Exception) -> bool:
    _m = str(exc).lower()
    return "no such table" in _m or "doesn't exist" in _m or "1146" in _m


def _unique_conflict_error(exc: Exception) -> bool:
    _m = str(exc).lower()
    return "unique" in _m or "duplicate" in _m or "1062" in _m


def run_id_exists(run_id: str) -> bool:
    _rid = str(run_id or "").strip()
    if not _rid:
        return False
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            try:
                c.execute(
                    f"SELECT 1 FROM {RUN_ID_REGISTRY_TABLE} WHERE run_id=? LIMIT 1", (_rid,))
                if c.fetchone():
                    return True
            except Exception as exc:  # noqa: BLE001 - 缺表退化为跨表检查
                if not _missing_table_error(exc):
                    raise
            c.execute("SELECT 1 FROM agent_tasks WHERE run_id=? LIMIT 1", (_rid,))
            if c.fetchone():
                return True
            c.execute("SELECT 1 FROM takeover_sessions WHERE run_id=? LIMIT 1", (_rid,))
            return bool(c.fetchone())
    except Exception as e:
        _log_degrade("run_id_exists failed", e, run_id=_rid)
        return False


def _register_run_id(run_id: str, task_id: str = "") -> bool:
    from src.kernel.time_utils import utc_now_iso
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                f"INSERT INTO {RUN_ID_REGISTRY_TABLE} (run_id, task_id, created_at) "
                "VALUES (?,?,?)", (run_id, str(task_id or ""), utc_now_iso()))
            db.commit()
            return True
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            if _missing_table_error(exc):
                return False
            if _unique_conflict_error(exc):
                raise RunIdConflictError(f"duplicate run_id {run_id}", attempts=1)
            raise


def allocate_run_id(prefix: str = "", task_id: str = "",
                    max_attempts: int = _RUN_ID_MAX_ATTEMPTS) -> str:
    _prefix = str(prefix or "").strip()
    attempts = max(1, int(max_attempts or _RUN_ID_MAX_ATTEMPTS))
    last_conflict = ""
    for _ in range(attempts):
        candidate = new_run_id()
        if _prefix:
            candidate = f"{_prefix}-{candidate}"
        try:
            registered = _register_run_id(candidate, task_id)
        except RunIdConflictError:
            last_conflict = candidate
            continue
        except Exception as e:
            _log_degrade("allocate_run_id register failed", e, run_id=candidate)
            registered = False
        if registered:
            return candidate
        try:
            if not run_id_exists(candidate):
                return candidate
        except Exception as e:  # noqa: BLE001
            _log_degrade("allocate_run_id existence check failed", e, run_id=candidate)
            return candidate
        last_conflict = candidate
    raise RunIdConflictError(
        f"run_id collision persisted, last={last_conflict}", attempts=attempts)


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


_TASK_ID_ATTEMPTS = 5


def new_unique_task_id(attempts: int = _TASK_ID_ATTEMPTS) -> str:
    import uuid as _uuid
    for _ in range(max(int(attempts or 1), 1)):
        _tid = "t_" + _uuid.uuid4().hex[:12]
        try:
            db, lock = _rt_pair()
            with lock:
                c = db.cursor()
                c.execute("SELECT 1 FROM agent_tasks WHERE id=? LIMIT 1", (_tid,))
                if not c.fetchone():
                    return _tid
        except Exception as e:
            _log_degrade("new_unique_task_id check failed", e, task=_tid)
            return _tid
    return "t_" + _uuid.uuid4().hex


def get_task_run(task_id: str) -> tuple[str, int]:
    if not task_id:
        return "", 0
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute("SELECT run_id, generation FROM agent_tasks WHERE id=?", (str(task_id),))
            row = c.fetchone()
        if not row:
            return "", 0
        return str(row[0] or ""), int(row[1] or 0)
    except Exception as e:
        _log_degrade("get_task_run failed", e, task=task_id)
        return "", 0


def ensure_task_run(task_id: str, strict: bool = False) -> tuple[str, int]:
    if not task_id:
        return "", 0
    try:
        run_id, generation = get_task_run(task_id)
        if run_id:
            return run_id, generation
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute("SELECT run_id, generation FROM agent_tasks WHERE id=?", (str(task_id),))
            row = c.fetchone()
            if not row:
                return "", 0
            run_id = str(row[0] or "")
            generation = int(row[1] or 0)
            if not run_id:
                run_id = allocate_run_id(prefix="t", task_id=str(task_id))
                generation = generation or 1
                c.execute(
                    "UPDATE agent_tasks SET run_id=?, generation=? "
                    "WHERE id=? AND (run_id IS NULL OR run_id='')",
                    (run_id, generation, str(task_id)))
                _written = int(getattr(c, "rowcount", 0) or 0) > 0
                if not _written:
                    c.execute("SELECT run_id, generation FROM agent_tasks WHERE id=?",
                              (str(task_id),))
                    row = c.fetchone()
                    if row:
                        run_id = str(row[0] or "") or run_id
                        generation = int(row[1] or generation)
            db.commit()
        return run_id, generation
    except RunIdConflictError as exc:
        if strict:
            raise
        _log_degrade("ensure_task_run run_id conflict (degraded)", exc, task=task_id)
        return "", 0
    except Exception as e:
        _log_degrade("ensure_task_run failed", e, task=task_id)
        return "", 0


def inject_run_env(env: dict, task_id: str) -> dict:
    if not isinstance(env, dict):
        return env
    try:
        if env.get("GRAPE_RUN_ID"):
            return env
        run_id, generation = ensure_task_run(task_id)
        if run_id:
            env.setdefault("GRAPE_RUN_ID", run_id)
            env.setdefault("GRAPE_GENERATION", str(generation or 1))
    except Exception as e:
        _log_degrade("inject_run_env failed", e, task=task_id)
    return env


def bind_takeover_session(session_id: str, run_id: str) -> bool:
    if not (session_id and run_id):
        return False
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute("UPDATE takeover_sessions SET run_id=? WHERE id=?", (run_id, str(session_id)))
            db.commit()
        return True
    except Exception as e:
        _log_degrade("bind_takeover_session failed", e, session=session_id)
        return False


def merge_event_run_payload(event_seq: int, run_id: str, generation: int = 0) -> bool:
    if not (event_seq and run_id):
        return False
    import json as _json
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (int(event_seq),))
            row = c.fetchone()
            if not row:
                return False
            try:
                payload = _json.loads(row[0] or "{}") if row[0] else {}
            except (ValueError, TypeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if payload.get("run_id") == run_id and payload.get("generation"):
                return True
            payload.setdefault("run_id", run_id)
            payload.setdefault("generation", int(generation or 0))
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (dumps_event_payload(payload), int(event_seq)))
            db.commit()
        return True
    except Exception as e:
        _log_degrade("merge_event_run_payload failed", e, seq=event_seq)
        return False
