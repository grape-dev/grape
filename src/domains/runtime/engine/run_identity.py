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

__all__ = ["new_run_id", "ensure_task_run", "get_task_run", "inject_run_env",
           "bind_takeover_session", "merge_event_run_payload"]


def new_run_id() -> str:
    """生成 run_id（uuid4 十六进制，32 位，URL/日志安全）。"""
    return uuid.uuid4().hex


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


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
        log.warning(f"run_identity: get_task_run failed task={task_id}: {e}")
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
                run_id = new_run_id()
                generation = generation or 1
                c.execute("UPDATE agent_tasks SET run_id=?, generation=? WHERE id=?",
                          (run_id, generation, str(task_id)))
            db.commit()
        return run_id, generation
    except Exception as e:
        log.warning(f"run_identity: ensure_task_run failed task={task_id}: {e}")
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
        log.warning(f"run_identity: inject_run_env failed task={task_id}: {e}")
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
        log.warning(f"run_identity: bind_takeover_session failed session={session_id}: {e}")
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
                      (_json.dumps(payload, ensure_ascii=False), int(event_seq)))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"run_identity: merge_event_run_payload failed seq={event_seq}: {e}")
        return False
