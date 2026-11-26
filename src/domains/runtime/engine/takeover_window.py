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
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.owner_db import db_pair

db, db_lock = db_pair("runtime")

PLACEHOLDER_EVENT_TYPE = "__takeover_placeholder__"
# 独立来源标记：不复用 engine_select.POOL_SOURCE_AUTO，避免 placeholder 混入
# _check_stale_queued_tasks 的 auto→degraded 放行分支（清空白名单后被任意引擎认领）。
TAKEOVER_PLACEHOLDER_POOL_SOURCE = "takeover"

ALLOW_QUEUE_ENV = "GRAPE_ALLOW_QUEUE_TAKEOVER"
HOLD_WINDOW_ENV = "GRAPE_TAKEOVER_HOLD_WINDOW_SECONDS"
HOLD_WINDOW_DEFAULT_SECONDS = 60
HOLD_WINDOW_MIN_SECONDS = 10

# A13 观测接入（Issue #4360 架构守护 Informational#3 补齐）：窗口判定结果计数。
# 注册失败降级 None，不阻断判定路径；模式对齐 stale_uid.py / sweep_takeover_lease.py
# （同层唯一注册点，tests 直接 import 本模块）。
_takeover_window_outcome_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _takeover_window_outcome_total = _PC(
        "grape_runtime_takeover_window_outcome_total",
        "takeover window outcomes (hold_running / window_passed / claimed)",
        ["outcome"], registry=_obs_public.prometheus_registry())
except Exception as _e:  # noqa: BLE001
    _takeover_window_outcome_total = None
    log.warning(f"takeover window counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_inc(outcome: str) -> None:
    """结果计数（labels: hold_running / window_passed / claimed）；计数器不可用时静默。"""
    try:
        if _takeover_window_outcome_total is not None:
            _takeover_window_outcome_total.labels(outcome=outcome).inc()
    except Exception:  # noqa: BLE001 - 观测失败不影响判定主路径
        pass

WINDOW_PASSED_REASON = "window_passed"
HOLD_RUNNING_REASON = "hold_running"

# 事件终态（不再允许任何接管/重复派发）。
# 口径对齐 src/api/pipeline_constants.REPLAY_BLOCKING_EVENT_STATUSES：
# 仅 completed/cancelled 不可重放；failed/timeout 保持既有失败重试语义。
TERMINAL_EVENT_STATUSES = ("completed", "cancelled")
# placeholder 视为仍占用节点的活跃态
PLACEHOLDER_ACTIVE_STATUSES = ("running", "dispatched", "pending_self_report")
# 创建端去重口径 = queued + 活跃态：service.enqueue_task 直接复用，避免 SQL 与常量漂移。
PLACEHOLDER_OCCUPYING_STATUSES = ("queued",) + PLACEHOLDER_ACTIVE_STATUSES

# 占位行 SELECT 列清单（find_placeholders 与 service._takeover_placeholder_row 共用，
# 避免两处各写一份 11 列清单产生漂移）。
PLACEHOLDER_COLUMN_NAMES = (
    "id", "status", "event_type", "created_at", "repo_key", "issue_id",
    "agent_type", "event_seq", "runtime_id", "pool_engine_ids", "result_text",
)
PLACEHOLDER_SELECT_SQL = ", ".join(PLACEHOLDER_COLUMN_NAMES)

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


def request_allow_queue(explicit=None, payload=None):
    """请求级 allow_queue 三态解析：显式 true/false 优先，未传返回 None（交给 env）。

    webhook / run_a2a_dispatch 共用，避免「显式 false」被收敛成 None 后又回落 env=1，
    导致请求级关闭失效。
    """
    if explicit is not None:
        return bool(explicit)
    if isinstance(payload, dict) and "allow_queue" in payload:
        return bool(payload.get("allow_queue"))
    return None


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
            sql = (f"SELECT {PLACEHOLDER_SELECT_SQL} "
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


def _row_status(row: dict | None) -> str:
    return str((row or {}).get("status") or "").strip().lower()


def placeholder_expired(row: dict, window_seconds: int | None = None,
                        now: datetime | None = None) -> bool:
    created = _parse_dt((row or {}).get("created_at"))
    if created is None:
        return True
    window = hold_window_seconds(window_seconds)
    current = now or _utc_now()
    return (current - created).total_seconds() >= window


_CANCEL_PLACEHOLDER_SQL = (
    "UPDATE agent_tasks SET status='cancelled', result_text=?, completed_at=? "
    "WHERE id=? AND status='queued' AND event_type=?"
)


def cancel_placeholder_with_cursor(cursor, task_id: str,
                                   reason: str = WINDOW_PASSED_REASON) -> bool:
    """在调用方事务内原子清理 placeholder（CAS），返回是否由本次调用完成。

    单源 SQL：service 认领事务与 takeover_window 自带连接共用，避免两处漂移。
    """
    cursor.execute(
        _CANCEL_PLACEHOLDER_SQL,
        (str(reason or WINDOW_PASSED_REASON)[:200],
         _utc_now().isoformat(), task_id, PLACEHOLDER_EVENT_TYPE))
    return bool(cursor.rowcount)


def mark_placeholder_cancelled(task_id: str, reason: str = WINDOW_PASSED_REASON) -> bool:
    """原子清理过期/不可接管的 placeholder；返回是否由本次调用完成 CAS。"""
    if not task_id:
        return False
    try:
        with db_lock:
            c = db.cursor()
            changed = cancel_placeholder_with_cursor(c, task_id, reason)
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


def _reload_placeholder(repo_key: str, event_seq: int, agent_type: str,
                        task_id: str) -> dict | None:
    for row in find_placeholders(repo_key, event_seq, agent_type):
        if str(row.get("id") or "") == str(task_id or ""):
            return row
    return None


def _has_competing_placeholder(rows: list[dict], task_id: str) -> bool:
    """同事件是否存在「更早的非 cancelled 占位」。

    ``rows`` 已按 created_at/id 升序：只看排在自身之前的行——更早的占位无论
    queued/running/completed 都视为已占用节点。这样即便创建端并发落了重复占位，
    后建者永远无法认领（首个占位完成后也不会被第二个重复执行），先到先得。
    """
    for row in rows:
        if str(row.get("id") or "") == str(task_id or ""):
            return False
        if _row_status(row) != "cancelled":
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
    # current stage 不可判定（无 issue 卡片 / 读取失败返回空串）→ fail-closed，
    # 拒绝接管，避免跨 stage 或过期占位被认领。
    if not stage or not agent_type:
        return False, "stage_unknown"
    if stage != agent_type:
        return False, "stage_advanced"
    if placeholder_expired(row, window_seconds, now=now):
        if cancel_expired:
            mark_placeholder_cancelled(str(row.get("id") or ""), WINDOW_PASSED_REASON)
        _metrics_inc("window_passed")
        return False, WINDOW_PASSED_REASON
    rows = find_placeholders(str(row.get("repo_key") or ""),
                             int(row.get("event_seq") or 0), agent_type)
    if _has_competing_placeholder(rows, str(row.get("id") or "")):
        _metrics_inc("hold_running")
        return False, HOLD_RUNNING_REASON
    _metrics_inc("claimed")
    return True, ""


def hold_response(repo_key: str, event_seq: int, issue_id, agent_type: str,
                  placeholder_task_id: str, runtime_id: int, *,
                  window_seconds: int | None = None, created_at=None,
                  action: str = "held", notice: str = "") -> dict:
    """统一构造 held 响应（pre-dispatch hold 与 placeholder 新建共用）。

    ``created_at`` 为空时以当前时间计算 hold_until；窗口起点取 placeholder.created_at。
    """
    window = hold_window_seconds(window_seconds)
    created = _parse_dt(created_at) or _utc_now()
    expires = (created.replace(microsecond=0) + timedelta(seconds=window)).isoformat()
    payload = {
        "action": action,
        "status": "held",
        "reason": "pre_dispatch_window",
        "active_key": active_key(repo_key, issue_id, agent_type, event_seq),
        "placeholder_task_id": str(placeholder_task_id or ""),
        "window_seconds": window,
        "hold_until": expires,
        "runtime_id": int(runtime_id or 0),
    }
    if notice:
        payload["notice"] = notice
    return payload


def _hold_running_payload(active_key_value: str, placeholder_task_id,
                          window: int) -> dict:
    return {
        "action": HOLD_RUNNING_REASON,
        "status": "held",
        "reason": HOLD_RUNNING_REASON,
        "active_key": active_key_value,
        "placeholder_task_id": str(placeholder_task_id or ""),
        "window_seconds": window,
        "guidance": HOLD_RUNNING_GUIDANCE,
    }


def pre_dispatch_plan(repo_key: str, event_seq: int, issue_id, agent_type: str,
                      node_engine_ids, local_ids, *,
                      allow_queue=None, window_seconds=None,
                      now: datetime | None = None) -> dict:
    """派发前 hold 决策（不创建 task）。

    返回 action：
    - ``proceed``：不 hold，按原路径派发；
    - ``needs_hold``：需要调用方创建 placeholder；
    - ``already_held``：窗口内已有 queued placeholder（幂等，不重复创建）；
    - ``hold_running``：同节点已有接管任务在跑（含过期清理 CAS 落败于 claim）；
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
        # 活跃 placeholder 优先（running/dispatched/... 即已接管）。
        for row in rows:
            if _row_status(row) in PLACEHOLDER_ACTIVE_STATUSES:
                return _hold_running_payload(active_key_value, row.get("id"), window)
        # 单通道边界：先清理「全部」过期 queued，再对剩余窗口内 queued 决策。
        # 若只处理最早一条并清理后立即放行，其后仍在窗口内的占位不再被
        # _has_competing_placeholder 阻断 → 可被 claimer 执行，形成双通道。
        surviving: list[dict] = []
        for row in rows:
            if _row_status(row) != "queued":
                continue
            if not placeholder_expired(row, window, now=now):
                surviving.append(row)
                continue
            _tid = str(row.get("id") or "")
            if mark_placeholder_cancelled(_tid, WINDOW_PASSED_REASON):
                continue
            # CAS 落败：并发清理已完成（cancelled/已消失）→ 视作已清理；
            # claimer 抢先 queued→running（或其它仍占用节点）→ 必须 hold_running，
            # 否则占位执行 + 云端派发会形成双通道。
            _latest = _reload_placeholder(
                str(row.get("repo_key") or ""), int(row.get("event_seq") or 0),
                str(row.get("agent_type") or ""), _tid)
            _latest_status = _row_status(_latest)
            if _latest_status in PLACEHOLDER_OCCUPYING_STATUSES + ("completed",):
                return _hold_running_payload(active_key_value, _tid, window)
        if surviving:
            row = surviving[0]
            return hold_response(
                str(row.get("repo_key") or ""), int(row.get("event_seq") or 0),
                str(row.get("issue_id") or ""), str(row.get("agent_type") or ""),
                str(row.get("id") or ""), int(row.get("runtime_id") or 0),
                window_seconds=window, created_at=row.get("created_at"),
                action="already_held")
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


