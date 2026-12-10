"""沙箱平台侧生命周期事件采集与查询（Issue #5432）。

问题：终止归因在无任何平台侧证据时兜底断言 ``sandbox_evict``，与真实驱逐同形，
监控把未归因死亡记成沙箱驱逐，结论不可证伪。本模块承接 provider 生命周期事件
（created / evicted / oom_killed / host_shutdown），以 sandbox_id + provider_uid +
task_id + event_seq + 时间对齐落库，并提供查询面：

- ``record_sandbox_lifecycle_event``：采集入库（幂等同键去重）；
- ``query_sandbox_lifecycle_events``：按 sandbox_id / task_id / event_type 查询；
- ``sandbox_eviction_evidence``：仅当存在 evicted/oom_killed/host_shutdown 事件时
  返回证据（供终止归因决定是否输出 ``sandbox_evict``）。

依赖边界（红线）：纯库操作模块，只 import kernel（owner_db / session_manager / sandbox_uid），
不 import executor / cloud_worker / 路由，避免模块级 import 环（check-arch R5）。
"""
from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.env_values import env_int

TABLE = "grape_t_sandbox_lifecycle_events"

#: 平台侧生命周期事件全集。
EVENT_TYPES = ("created", "evicted", "oom_killed", "host_shutdown")

#: 构成"沙箱/宿主驱逐"证据的事件（created 不是驱逐）。
EVICTION_EVENT_TYPES = ("evicted", "oom_killed", "host_shutdown")

#: provider 上报的状态 → 生命周期事件类型（未列出返回空串，不落事件）。
_STATE_TO_EVENT = {
    "creating": "created",
    "created": "created",
    "running": "created",
    "evicted": "evicted",
    "oom_killed": "oom_killed",
    "oomkilled": "oom_killed",
    "host_shutdown": "host_shutdown",
}


# 事件 detail 落 TEXT 列前的保留上限（env `GRAPE_LIFECYCLE_DETAIL_MAX`）：
# 挡住整段日志灌库，不是协议上限——取值待实测收敛，见
# docs/issue-5432/pending-values.md。
_LIFECYCLE_DETAIL_MAX = env_int("GRAPE_LIFECYCLE_DETAIL_MAX", 1000, minimum=1)
# 读端点默认条数与上限（env `GRAPE_LIFECYCLE_READ_DEFAULT` / `_READ_MAX`）：
# 排障查询面的分页需求未实测，当前值是工程占位，见同一份待决策清单。
_LIFECYCLE_READ_DEFAULT = env_int("GRAPE_LIFECYCLE_READ_DEFAULT", 100, minimum=1)
_LIFECYCLE_READ_MAX = env_int("GRAPE_LIFECYCLE_READ_MAX", 1000, minimum=1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_event_type(value) -> str:
    """把 provider 状态 / 显式事件名归一为 EVENT_TYPES 之一；未知返回空串。"""
    v = str(value or "").strip().lower().replace("-", "_")
    if v in EVENT_TYPES:
        return v
    return _STATE_TO_EVENT.get(v, "")


def _row_to_dict(row) -> dict:
    return {
        "id": row[0],
        "sandbox_id": row[1],
        "provider_uid": row[2] or "",
        "event_type": row[3],
        "task_id": row[4] or "",
        "event_seq": row[5] or "",
        "detail": row[6] or "",
        "created_at": row[7] or "",
    }


def lifecycle_event_exists(*, sandbox_id: str, event_type: str) -> bool:
    """同一 (sandbox_id, event_type) 是否已采集。

    供调用侧在解析 event_seq / provider_uid 之前短路：重复上报不再为一条必然
    被去重的事件付跨域读。
    """
    from src.kernel.owner_db import db_pair

    db, _ = db_pair("runtime")
    sid = str(sandbox_id or "").strip()
    etype = normalize_event_type(event_type)
    if not sid or not etype:
        return False
    row = db.cursor().execute(
        f"SELECT 1 FROM {TABLE} WHERE sandbox_id=? AND event_type=? LIMIT 1",
        (sid, etype)).fetchone()
    return bool(row)


def record_sandbox_lifecycle_event(*, sandbox_id: str, event_type: str,
                                   provider_uid="", task_id: str = "",
                                   event_seq="", detail: str = "",
                                   created_at: str = "",
                                   dedupe: bool = True) -> dict:
    """采集一条沙箱生命周期事件；非法 sandbox_id / event_type 直接忽略返回 {}。

    ``dedupe=True`` 时同一 (sandbox_id, event_type) 只保留首条（created 幂等），
    避免 worker 重复上报同一状态刷爆事件表。
    """
    sid = str(sandbox_id or "").strip()
    etype = normalize_event_type(event_type)
    if not sid or not etype:
        return {}
    _pid = "" if provider_uid in (None, "") else str(provider_uid)
    _tid = str(task_id or "")
    _seq = "" if event_seq in (None, "") else str(event_seq)
    # detail 落 TEXT 列的保留上限：挡住整段日志灌库，env 可覆盖，取值待实测（docs/issue-5432/pending-values.md）。
    _detail = str(detail or "")[:_LIFECYCLE_DETAIL_MAX]
    _at = str(created_at or "") or _now_iso()

    from src.kernel.owner_db import db_pair
    from src.kernel.sandbox_uid import new_row_uid

    db, db_lock = db_pair("runtime")
    with db_lock:
        c = db.cursor()
        if dedupe:
            row = c.execute(
                f"SELECT id FROM {TABLE} WHERE sandbox_id=? AND event_type=? LIMIT 1",
                (sid, etype)).fetchone()
            if row:
                return {"sandbox_id": sid, "event_type": etype,
                        "task_id": _tid, "event_seq": _seq, "created_at": _at,
                        "deduped": True}
        rid = new_row_uid()
        try:
            c.execute(
                f"INSERT INTO {TABLE} "
                "(id, sandbox_id, provider_uid, event_type, task_id, event_seq, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, sid, _pid, etype, _tid, _seq, _detail, _at))
            db.commit()
        except Exception as exc:  # noqa: BLE001 - 唯一约束兜底：并发上报按已去重处理
            from src.kernel.session_manager import _is_constraint_error
            if not _is_constraint_error(exc):
                raise
            return {"sandbox_id": sid, "event_type": etype,
                    "task_id": _tid, "event_seq": _seq, "created_at": _at,
                    "deduped": True}
    return {"id": rid, "sandbox_id": sid, "provider_uid": _pid,
            "event_type": etype, "task_id": _tid, "event_seq": _seq,
            "detail": _detail, "created_at": _at}


def query_sandbox_lifecycle_events(*, sandbox_id: str = "", task_id: str = "",
                                   event_type: str = "", limit: int | None = None) -> list[dict]:
    """按关联键查询生命周期事件（倒序，带 limit 上限防止无界扫描）。"""
    conds = []
    params: list = []
    if sandbox_id:
        conds.append("sandbox_id=?")
        params.append(str(sandbox_id))
    if task_id:
        conds.append("task_id=?")
        params.append(str(task_id))
    if event_type:
        conds.append("event_type=?")
        params.append(normalize_event_type(event_type) or str(event_type))
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    # 默认 100 / 上限 1000:按单 sandbox 事件类型数(去重后仅几条)取有界扫描,
    # 条数默认/上限可由 env 覆盖（GRAPE_LIFECYCLE_READ_DEFAULT/_MAX），分页需求待实测
    # （docs/issue-5432/pending-values.md）。
    try:
        _limit = max(1, min(int(limit or _LIFECYCLE_READ_DEFAULT), _LIFECYCLE_READ_MAX))
    except (TypeError, ValueError):
        _limit = _LIFECYCLE_READ_DEFAULT
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")
    with db_lock:
        cur = db.cursor()
        cur.execute(
            f"SELECT id, sandbox_id, provider_uid, event_type, task_id, event_seq, "
            f"detail, created_at FROM {TABLE}{where} "
            "ORDER BY created_at DESC LIMIT ?",
            tuple(params + [_limit]))
        # 有界 LIMIT（≤1000）内逐行取回：持锁时间由 LIMIT 上限决定，与是否一次取全无关。
        rows = []
        while True:
            _r = cur.fetchone()
            if _r is None:
                break
            rows.append(_r)
    return [_row_to_dict(r) for r in rows]


def sandbox_eviction_evidence(*, task_id: str = "", sandbox_id: str = "") -> dict | None:
    """返回构成驱逐证据的最新事件；无证据返回 None。

    优先按 sandbox_id 精确匹配（跨仓对账的最小键），否则按 task_id 反查；只看
    evicted / oom_killed / host_shutdown，created 不算驱逐。
    """
    if not sandbox_id and not task_id:
        return None
    rows = query_sandbox_lifecycle_events(
        sandbox_id=sandbox_id, task_id="" if sandbox_id else task_id)
    for row in rows:
        if row.get("event_type") in EVICTION_EVENT_TYPES:
            return row
    return None
