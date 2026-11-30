"""Issue #4362：run_id / generation 贯穿（生成 + 落库 + 环境注入）。

生成点：takeover claim（`start_takeover` / 重连）时服务端生成 run_id（uuid4），
幂等落 ``agent_tasks.run_id`` / ``agent_tasks.generation``（迁移补列，#4361 同批）与
``takeover_sessions.run_id``，并经 ``GRAPE_RUN_ID`` / ``GRAPE_GENERATION`` 注入
执行环境（takeover bundle env）——客户端据此在 commit 末段写 git trailer
（``Grape-Run-Id`` / ``Grape-Generation``）、PR body 尾部写 ``<!-- grape:run -->`` 块。

注意：``generation`` 字段与 #4361 的 lease/generation 语义对齐（同事务生成）；
#4361 未合入前 generation 以本模块的自增口径为准（首生成记 1）。
任何异常不阻断主链路（返回空值，闸门侧自动降级跳过回读一致性校验）。
"""
from __future__ import annotations

import uuid

from src.kernel.config import log

__all__ = ["new_run_id", "new_unique_task_id", "ensure_task_run", "get_task_run",
           "inject_run_env", "bind_takeover_session", "merge_event_run_payload",
           "event_run_id_like_patterns", "dumps_event_payload"]


def dumps_event_payload(payload: dict) -> str:
    """events.payload 统一序列化（紧凑分隔符，无 `": "` 空格）。

    写侧（本模块）与读侧（`routes/runs.py` 反查）必须同一口径：默认
    ``json.dumps`` 会产出 ``"run_id": "x"``（冒号后带空格），而紧凑形态为
    ``"run_id":"x"``；两侧不一致会导致 LIKE 反查恒不匹配（Issue #4362 QA S3）。
    """
    import json as _json
    return _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def event_run_id_like_patterns(run_id: str) -> tuple[str, str]:
    """events.payload 里 run_id 的两种历史序列化形态 LIKE 模式（读侧共用）。

    返回 (紧凑形态, 带空格形态)：新写入走紧凑形态；带空格形态兼容旧行，避免
    反查在历史数据上失效（S3 的兼容面）。
    """
    return f'%"run_id":"{run_id}"%', f'%"run_id": "{run_id}"%'


def _is_missing_column_error(exc: Exception) -> bool:
    """区分「旧库缺列（迁移未跑）」与代码错误（QA Standards #3）。"""
    _m = str(exc).lower()
    return ("no such column" in _m or "unknown column" in _m
            or "1054" in _m or "1146" in _m)


def _log_degrade(op: str, exc: Exception, **fields) -> None:
    """降级日志：缺列（滚动窗口）用 warning，其余代码错误用 error 便于巡检发现。"""
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    if _is_missing_column_error(exc):
        log.warning(f"run_identity: {op} degraded (缺列/迁移未跑) {detail}: {exc}")
    else:
        log.error(f"run_identity: {op} degraded (非缺列错误，需排查) {detail}: {exc}")


def new_run_id() -> str:
    """生成 run_id（uuid4 十六进制，32 位，URL/日志安全）。"""
    return uuid.uuid4().hex


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


# B2 数值五源（MR !2638 平台复审）：<undecided: 需要并发建任务碰撞率实测；
# 5 次为 policy bound（uuid4 前 12 位撞号概率极低，5 次重试已覆盖天文数字场景）>。
_TASK_ID_ATTEMPTS = 5


def new_unique_task_id(attempts: int = _TASK_ID_ATTEMPTS) -> str:
    """生成平台内唯一 task_id（``t_`` + uuid4 前 12 位），撞号时重试。

    Issue #4909：uuid 为随机源，但并发/极端碰撞下仍可能重复。建 task 前查
    ``agent_tasks.id``，命中即换新值；全部尝试失败时退回完整 uuid4 hex（32 位，
    碰撞概率可忽略）。异常（表未就绪/读失败）直接返回首个候选，不阻断建任务。
    """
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
    """读取执行实例的 (run_id, generation)；无/异常 → ("", 0)。"""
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


def ensure_task_run(task_id: str) -> tuple[str, int]:
    """幂等确保执行实例有 run_id（无则生成 uuid4、generation 置 1）。

    返回 (run_id, generation)；异常/无 task_id → ("", 0)（不阻断 claim 主链路）。
    """
    if not task_id:
        return "", 0
    try:
        run_id, generation = get_task_run(task_id)
        if run_id:
            return run_id, generation
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            # 先探列再写：迁移未跑（旧库滚动窗口）不炸主链路
            c.execute("SELECT run_id, generation FROM agent_tasks WHERE id=?", (str(task_id),))
            row = c.fetchone()
            if not row:
                return "", 0
            run_id = str(row[0] or "")
            generation = int(row[1] or 0)
            if not run_id:
                _candidate = new_run_id()
                generation = generation or 1
                # Issue #4909：条件 UPDATE 原子分配 run_id——并发多路只允许一路
                # 写入（另一路的 WHERE 不命中），随后回读胜出值，保证同一 task
                # 的 run_id 唯一可追溯（不再被后写覆盖成两个 run_id）。
                c.execute(
                    "UPDATE agent_tasks SET run_id=?, generation=? "
                    "WHERE id=? AND (run_id IS NULL OR run_id='')",
                    (_candidate, generation, str(task_id)))
                _written = int(getattr(c, "rowcount", 0) or 0) > 0
                if not _written:
                    c.execute("SELECT run_id, generation FROM agent_tasks WHERE id=?",
                              (str(task_id),))
                    row = c.fetchone()
                    if row:
                        run_id = str(row[0] or "") or _candidate
                        generation = int(row[1] or generation)
                else:
                    run_id = _candidate
            db.commit()
        return run_id, generation
    except Exception as e:
        _log_degrade("ensure_task_run failed", e, task=task_id)
        return "", 0


def inject_run_env(env: dict, task_id: str) -> dict:
    """把 GRAPE_RUN_ID / GRAPE_GENERATION 注入执行环境（已有值不覆盖）。

    env 无 run_id 时按 task_id 幂等生成并回写 agent_tasks（claim 侧单点收口）；
    注入失败静默跳过（不阻断 bundle 组装）。返回注入后的 env（原 dict 就地更新）。
    """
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
    """run_id 落 takeover session（列缺失/异常静默降级，不阻断）。"""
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
    """run_id/generation 并入 events.payload（JSON merge，异常静默降级）。

    反查链路（PR body/trailer → run_id → events）的落点；payload JSON 解析失败
    视为空 dict 重建（不覆盖已有键，只 setdefault run_id/generation）。
    """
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
