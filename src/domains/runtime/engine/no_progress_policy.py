
from __future__ import annotations

import json
import os
import time

from src.kernel.config import log
from src.kernel.task_states import TERMINAL_TASK_STATUSES

TASK_TIER_REASONING = "reasoning"
TASK_TIER_LONG_RUNNING = "long_running"
TASK_TIER_DEFAULT = "default"

_REASONING_AGENTS = frozenset({"coding", "qa", "issue", "vod", "chat"})
_LONG_RUNNING_AGENTS = frozenset({"sre", "iac-sre"})
_LONG_RUNNING_SKILL_TOKENS = ("iac", "sre")

DEFAULT_NO_PROGRESS_TIMEOUT_SEC = 660.0

NO_PROGRESS_THRESHOLD_BY_TIER: dict[str, float] = {
    TASK_TIER_REASONING: DEFAULT_NO_PROGRESS_TIMEOUT_SEC,
    TASK_TIER_LONG_RUNNING: 2400.0,
    TASK_TIER_DEFAULT: DEFAULT_NO_PROGRESS_TIMEOUT_SEC,
}

LONG_RUNNING_FACTOR = 4.0
LONG_RUNNING_TIER_FACTOR = 1.0


def task_tier(task: dict | None) -> str:
    t = task or {}
    agent = str(t.get("agent_type") or "").strip().lower()
    skill = str(t.get("skill") or "").strip().lower()
    if agent in _LONG_RUNNING_AGENTS or any(tok in skill for tok in _LONG_RUNNING_SKILL_TOKENS):
        return TASK_TIER_LONG_RUNNING
    if agent in _REASONING_AGENTS or any(
            skill.startswith(a) for a in _REASONING_AGENTS):
        return TASK_TIER_REASONING
    return TASK_TIER_DEFAULT


def tier_no_progress_threshold(task: dict | None) -> tuple[float, str]:
    tier = task_tier(task)
    label = "default" if tier == TASK_TIER_DEFAULT else f"tier:{tier}"
    return NO_PROGRESS_THRESHOLD_BY_TIER[tier], label


def long_running_factor(task: dict | None) -> float:
    if task_tier(task) == TASK_TIER_LONG_RUNNING:
        return LONG_RUNNING_TIER_FACTOR
    return LONG_RUNNING_FACTOR


REASONING_ALIASES = frozenset({"reasoning", "thinking", "thought"})


def reasoning_active(diagnostic: dict | None) -> bool:
    return bool((diagnostic or {}).get("reasoning_active"))


DISPOSITION_HOLD = "hold"
DISPOSITION_REDISPATCH = "redispatch"
DISPOSITION_FINALIZE = "finalize"


def stall_disposition(progress: dict | None, *, requeues: int, limit: int) -> str:
    if reasoning_active(progress):
        return DISPOSITION_HOLD
    if int(requeues or 0) >= int(limit or 0):
        return DISPOSITION_FINALIZE
    return DISPOSITION_REDISPATCH


def _parse_engine_ids(task: dict | None) -> list[int]:
    t = task or {}
    raw = t.get("pool_engine_ids")
    if raw in (None, ""):
        raw = t.get("engine_runtime_ids")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for v in raw:
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv > 0:
            out.append(iv)
    return out


def select_switch_engine(task: dict | None, from_runtime_id, attempt: int = 1,
                         claimable=None) -> int:
    ids = _parse_engine_ids(task)
    if not ids:
        return 0
    if claimable is not None:
        ids = [i for i in ids if claimable(i)]
    _from = int(from_runtime_id or 0)
    candidates = [i for i in ids if i != _from]
    if not candidates:
        return 0
    _idx = (int(attempt or 1) - 1) % len(candidates)
    return int(candidates[_idx])


def record_redispatch(*, engine_switched: bool) -> None:
    try:
        from src.domains.insight.public import record_no_progress_redispatch
        record_no_progress_redispatch(bool(engine_switched))
    except Exception as e:
        log.debug(f"no_progress: record_redispatch metric failed: {e}")


_SUCCESS_METRIC_REFRESH_SEC = float(
    os.environ.get("GRAPE_SUCCESS_METRIC_REFRESH_SEC", "300.0")
)
_success_metric_refreshed_at = 0.0


def refresh_redispatch_success_metric(now: float | None = None) -> None:
    global _success_metric_refreshed_at
    now = time.time() if now is None else float(now)
    if now - _success_metric_refreshed_at < _SUCCESS_METRIC_REFRESH_SEC:
        return
    _success_metric_refreshed_at = now
    rate = redispatch_success_stats().get("rate", 0.0)
    try:
        from src.domains.insight.public import (
            set_no_progress_redispatch_success_ratio,
        )
        set_no_progress_redispatch_success_ratio(rate)
    except Exception as e:
        log.debug(f"no_progress: refresh success metric failed: {e}")


def redispatch_success_stats(cursor=None, task_id_prefix: str | None = None) -> dict:
    placeholders = ",".join("?" for _ in TERMINAL_TASK_STATUSES)
    where = f"errors LIKE '%NO_PROGRESS_REQUEUE%' AND status IN ({placeholders})"
    params: list = list(TERMINAL_TASK_STATUSES)
    if task_id_prefix:
        where += " AND id LIKE ?"
        params.append(str(task_id_prefix) + "%")
    sql = ("SELECT "
           "SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END), COUNT(*) "
           f"FROM agent_tasks WHERE {where}")
    try:
        if cursor is None:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                try:
                    row = c.execute(sql, tuple(params)).fetchone()
                finally:
                    c.close()
        else:
            row = cursor.execute(sql, tuple(params)).fetchone()
        succeeded = int((row or (0, 0))[0] or 0)
        total = int((row or (0, 0))[1] or 0)
    except Exception:
        return {"redispatched": 0, "succeeded": 0, "rate": 0.0}
    rate = round(succeeded / total, 4) if total else 0.0
    return {"redispatched": total, "succeeded": succeeded, "rate": rate}
