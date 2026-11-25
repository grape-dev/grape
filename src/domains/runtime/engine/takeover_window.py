"""接管窗口（Issue #4360）：allow_queue 接管 + F11 分钟级窗口治理。

职责（纯 utility，不反向依赖 pipeline / service，避免 R5 模块环）：

* `allow_queue` 开关解析（默认关闭，显式请求/环境变量才启用）；
* hold 窗口阈值解析（可配置，带下限）；
* `active_key` 确定性派生（repo|issue|agent|event_seq）；
* placeholder task 的查询 / 窗口判定 / 原子状态 CAS；
* 派发前 hold 决策 `pre_dispatch_plan`（不创建 task；创建由调用方经
  `_enqueue_pipeline_task(takeover_placeholder=True)` 完成）。

数据模型不新增表/列：placeholder 复用 `agent_tasks` 行，通过
`event_type='__takeover_placeholder__'` 标识；窗口起点为行 `created_at`，
单通道由「claim 与过期清理两条 `WHERE status='queued'` 原子 UPDATE」互斥保证。
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.owner_db import db_pair

db, db_lock = db_pair("runtime")

PLACEHOLDER_EVENT_TYPE = "__takeover_placeholder__"
TAKEOVER_PLACEHOLDER_POOL_SOURCE = "auto"

ALLOW_QUEUE_ENV = "GRAPE_ALLOW_QUEUE_TAKEOVER"
HOLD_WINDOW_ENV = "GRAPE_TAKEOVER_HOLD_WINDOW_SECONDS"
HOLD_WINDOW_DEFAULT_SECONDS = 60
HOLD_WINDOW_MIN_SECONDS = 10

WINDOW_PASSED_REASON = "window_passed"
HOLD_RUNNING_REASON = "hold_running"

# 事件终态（不再允许任何接管/重复派发）
TERMINAL_EVENT_STATUSES = (
    "completed", "failed", "cancelled", "timeout",
    "skipped_takeover", "superseded",
)
# placeholder 视为仍占用节点的活跃态
PLACEHOLDER_ACTIVE_STATUSES = ("running", "dispatched", "pending_self_report")

HOLD_RUNNING_GUIDANCE = (
    "节点已有接管任务在运行（hold running）：请勿重复派发，等待该任务终态后再推进；"
    "若确需重派，先终止旧任务或走人工处置入口（force）。"
)


def _truthy(raw) -> bool:
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def allow_queue_enabled(requested=None) -> bool:
    """解析 allow_queue 开关：显式请求优先，否则读环境变量（默认关闭）。"""
    if requested is not None:
        return bool(requested)
    return _truthy(os.environ.get(ALLOW_QUEUE_ENV, "0"))


def hold_window_seconds(requested=None) -> int:
    """解析 hold 窗口秒数：显式值 > 环境变量 > 默认值，并夹到下限。"""
    raw = requested
    if raw is None:
        raw = os.environ.get(HOLD_WINDOW_ENV, HOLD_WINDOW_DEFAULT_SECONDS)
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        value = HOLD_WINDOW_DEFAULT_SECONDS
    return max(value, HOLD_WINDOW_MIN_SECONDS)


def active_key(repo_key: str, issue_id, agent_type: str, event_seq: int) -> str:
    raw = f"{repo_key or ''}|{issue_id or ''}|{agent_type or ''}|{int(event_seq or 0)}"
    return "tkwin:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def normalize_engine_ids(raw) -> list[int]:
    """场景 node.engine_runtime_ids / 本机引擎列表统一为 int 列表。"""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[int] = []
    for item in items:
        if item is None or item == "":
            continue
        try:
            num = int(item)
        except (TypeError, ValueError):
            continue
        if num and num not in out:
            out.append(num)
    return out


def local_engine_ids() -> list[int]:
    """本机 direct 引擎（credential_id=0 + global + online）。

    与 local_claimer._local_direct_engine_ids 同口径；此处独立查询，避免
    takeover_window → local_claimer → service → takeover_window 的模块环。
    """
    try:
        with db_lock:
            c = db.cursor()
            rows = c.execute(
                "SELECT id FROM agent_runtimes "
                "WHERE status='online' AND credential_id=0 AND scope='global'"
            ).fetchall()
        return [int(r[0]) for r in rows if r and r[0]]
    except Exception as exc:  # noqa: BLE001 - 发现失败不得阻断主链路
        log.warning(f"takeover_window: local engine discovery failed: {exc}")
        return []


def directed_local_engine(node_engine_ids, local_ids) -> int:
    """节点绑定引擎与本机 direct 引擎的交集，返回首个命中 id（0=未命中）。"""
    bound = normalize_engine_ids(node_engine_ids)
    if not bound:
        return 0
    local = set(normalize_engine_ids(local_ids))
    for rid in bound:
        if rid in local:
            return rid
    return 0


def _parse_dt(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def event_status(event_seq: int) -> str:
    if not event_seq:
        return ""
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status FROM events WHERE seq=?", (int(event_seq),)).fetchone()
        return str(row[0] or "") if row else ""
    except Exception as exc:  # noqa: BLE001
        log.warning(f"takeover_window: read event status failed seq={event_seq}: {exc}")
        return ""


def event_terminal(event_seq: int) -> bool:
    return event_status(event_seq).strip().lower() in TERMINAL_EVENT_STATUSES


def _row_dict(cursor, row) -> dict | None:
    if row is None:
        return None
    cols = [d[0] for d in (cursor.description or [])]
    return dict(zip(cols, row))


def find_placeholders(repo_key: str, event_seq: int, agent_type: str = "") -> list[dict]:
    """同一事件的全部 placeholder 行（按创建时间升序）。

    同时返回已终态行（cancelled/failed），调用方据 status 决策；单通道校验只看活跃态。
    """
    if not repo_key or not event_seq:
        return []
    try:
        with db_lock:
            c = db.cursor()
            sql = ("SELECT id, status, event_type, created_at, repo_key, issue_id, "
                   "agent_type, event_seq, runtime_id, pool_engine_ids, result_text "
                   "FROM agent_tasks WHERE repo_key=? AND event_seq=? AND event_type=?")
            params: list = [repo_key, int(event_seq), PLACEHOLDER_EVENT_TYPE]
            if agent_type:
                sql += " AND agent_type=?"
                params.append(agent_type)
            sql += " ORDER BY created_at ASC, id ASC"
            c.execute(sql, tuple(params))
            return [_row_dict(c, row) for row in (c.fetchall() or [])]
    except Exception as exc:  # noqa: BLE001
        log.warning(f"takeover_window: query placeholder failed seq={event_seq}: {exc}")
        return []


def is_placeholder(row: dict | None) -> bool:
    return bool(row) and str(row.get("event_type") or "") == PLACEHOLDER_EVENT_TYPE


def placeholder_expired(row: dict, window_seconds: int | None = None,
                        now: datetime | None = None) -> bool:
    created = _parse_dt((row or {}).get("created_at"))
    if created is None:
        return True
    window = hold_window_seconds(window_seconds)
    current = now or _utc_now()
    return (current - created).total_seconds() >= window


def mark_placeholder_cancelled(task_id: str, reason: str = WINDOW_PASSED_REASON) -> bool:
    """原子清理过期/不可接管的 placeholder；返回是否由本次调用完成 CAS。"""
    if not task_id:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE agent_tasks SET status='cancelled', result_text=?, completed_at=? "
                "WHERE id=? AND status='queued' AND event_type=?",
                (str(reason or WINDOW_PASSED_REASON)[:200],
                 _utc_now().isoformat(), task_id, PLACEHOLDER_EVENT_TYPE))
            changed = bool(c.rowcount)
            db.commit()
        if changed:
            log.info(f"takeover_window: placeholder cancelled task={task_id} reason={reason}")
        return changed
    except Exception as exc:  # noqa: BLE001
        log.warning(f"takeover_window: cancel placeholder failed task={task_id}: {exc}")
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def mark_placeholder_claimed(task_id: str) -> None:
    """认领成功后留痕（best-effort，不改状态——状态由 claim 的原子 UPDATE 负责）。"""
    if not task_id:
        return
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE agent_tasks SET result_text=? "
                "WHERE id=? AND event_type=? AND status='running'",
                ("takeover claimed", task_id, PLACEHOLDER_EVENT_TYPE))
            db.commit()
    except Exception as exc:  # noqa: BLE001
        log.debug(f"takeover_window: mark claimed failed task={task_id}: {exc}")


def _has_competing_placeholder(rows: list[dict], task_id: str) -> bool:
    for row in rows:
        if str(row.get("id") or "") == str(task_id or ""):
            continue
        if str(row.get("status") or "").strip().lower() in PLACEHOLDER_ACTIVE_STATUSES:
            return True
    return False


def placeholder_claimable(row: dict, *, allow_queue: bool,
                          current_stage: str,
                          window_seconds: int | None = None,
                          now: datetime | None = None,
                          cancel_expired: bool = True) -> tuple[bool, str]:
    """claim 前校验 placeholder 是否可接管。

    返回 ``(ok, reason)``；reason 可读，供响应/日志与测试断言。
    ``cancel_expired=False`` 供调用方在同一事务内用自身 cursor 完成过期清理
    （避免跨连接 commit 打断外层的原子认领事务）。
    """
    if not is_placeholder(row):
        return True, ""
    if not allow_queue:
        return False, "allow_queue_off"
    agent_type = str(row.get("agent_type") or "").strip()
    stage = str(current_stage or "").strip()
    if stage and agent_type and stage != agent_type:
        return False, "stage_advanced"
    if placeholder_expired(row, window_seconds, now=now):
        if cancel_expired:
            mark_placeholder_cancelled(str(row.get("id") or ""), WINDOW_PASSED_REASON)
        return False, WINDOW_PASSED_REASON
    rows = find_placeholders(str(row.get("repo_key") or ""),
                             int(row.get("event_seq") or 0), agent_type)
    if _has_competing_placeholder(rows, str(row.get("id") or "")):
        return False, HOLD_RUNNING_REASON
    return True, ""


def _hold_result(row: dict, window_seconds: int, action: str = "held") -> dict:
    created = _parse_dt((row or {}).get("created_at"))
    expires = ""
    if created is not None:
        expires = (created.replace(microsecond=0)
                   + _delta(window_seconds)).isoformat()
    return {
        "action": action,
        "status": "held",
        "reason": "pre_dispatch_window",
        "active_key": active_key(str(row.get("repo_key") or ""),
                                 str(row.get("issue_id") or ""),
                                 str(row.get("agent_type") or ""),
                                 int(row.get("event_seq") or 0)),
        "placeholder_task_id": str(row.get("id") or ""),
        "window_seconds": window_seconds,
        "hold_until": expires,
        "runtime_id": int(row.get("runtime_id") or 0),
    }


def _delta(seconds: int):
    from datetime import timedelta
    return timedelta(seconds=int(seconds or 0))


def pre_dispatch_plan(repo_key: str, event_seq: int, issue_id, agent_type: str,
                      node_engine_ids, local_ids, *,
                      allow_queue=None, window_seconds=None,
                      now: datetime | None = None) -> dict:
    """派发前 hold 决策（不创建 task）。

    返回 action：
    - ``proceed``：不 hold，按原路径派发；
    - ``needs_hold``：需要调用方创建 placeholder；
    - ``held`` / ``already_held``：窗口内已 hold（幂等）；
    - ``hold_running``：同节点已有接管任务在跑；
    - ``window_passed``：节点已终态，窗口已过，不再派发。
    """
    if not allow_queue_enabled(allow_queue):
        return {"action": "proceed", "reason": "allow_queue_off"}
    local_rid = directed_local_engine(node_engine_ids, local_ids)
    if not local_rid:
        return {"action": "proceed", "reason": "no_local_binding"}
    if event_terminal(event_seq):
        return {"action": WINDOW_PASSED_REASON, "status": "skipped",
                "reason": WINDOW_PASSED_REASON, "event_status": event_status(event_seq),
                "window_seconds": hold_window_seconds(window_seconds)}
    active_key_value = active_key(repo_key, issue_id, agent_type, event_seq)
    window = hold_window_seconds(window_seconds)
    rows = find_placeholders(repo_key, int(event_seq or 0), agent_type)
    if rows:
        # 活跃 placeholder 优先（running 即已接管）；否则看窗口内 queued。
        for row in rows:
            st = str(row.get("status") or "").strip().lower()
            if st in PLACEHOLDER_ACTIVE_STATUSES:
                return {
                    "action": HOLD_RUNNING_REASON,
                    "status": "held",
                    "reason": HOLD_RUNNING_REASON,
                    "active_key": active_key_value,
                    "placeholder_task_id": str(row.get("id") or ""),
                    "window_seconds": window,
                    "guidance": HOLD_RUNNING_GUIDANCE,
                }
        for row in rows:
            if str(row.get("status") or "").strip().lower() != "queued":
                continue
            if placeholder_expired(row, window, now=now):
                mark_placeholder_cancelled(str(row.get("id") or ""), WINDOW_PASSED_REASON)
                return {"action": "proceed", "reason": WINDOW_PASSED_REASON,
                        "window_seconds": window}
            return _hold_result(row, window, action="already_held")
        # 存在已终态占位（cancelled/failed）→ 窗口已过，不再新建，按原路径派发。
        return {"action": "proceed", "reason": WINDOW_PASSED_REASON,
                "window_seconds": window}
    return {
        "action": "needs_hold",
        "status": "held",
        "reason": "pre_dispatch_window",
        "active_key": active_key_value,
        "window_seconds": window,
        "runtime_id": local_rid,
        "node_engine_ids": normalize_engine_ids(node_engine_ids),
    }


def hold_created(repo_key: str, event_seq: int, issue_id, agent_type: str,
                 placeholder_task_id: str, runtime_id: int,
                 window_seconds: int | None = None) -> dict:
    """placeholder 创建成功后的 held 响应（含预派发通知字段）。"""
    window = hold_window_seconds(window_seconds)
    from datetime import timedelta
    expires = (_utc_now().replace(microsecond=0) + timedelta(seconds=window)).isoformat()
    return {
        "action": "held",
        "status": "held",
        "reason": "pre_dispatch_window",
        "active_key": active_key(repo_key, issue_id, agent_type, event_seq),
        "placeholder_task_id": str(placeholder_task_id or ""),
        "window_seconds": window,
        "hold_until": expires,
        "runtime_id": int(runtime_id or 0),
        "notice": "pre-dispatch hold created for local bound engine takeover",
    }