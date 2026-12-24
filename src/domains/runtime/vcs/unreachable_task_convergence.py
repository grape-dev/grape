"""上游不可达仓的任务兜底收敛（Issue #7405）。

订阅侧把不可达仓写入仓级台账（``issue_poll_breaker`` 的 ``vcs_unreachable`` /
``vcs_missing``）后，已经派发出去的任务不会自己结束——它既读不到上游，也不会收到
终态回报，于是整条流水线停在 running 直到人工发现。

本模块按 ``started_at`` 阈值挑出「任务超时 ∧ 所属仓在不可达台账」的行：

- warn 档（默认）：只按仓汇总告警，不改任何状态，可灰度观察误判面；
- enforce 档：经 ``fail_task`` 置 failed（复用既有终态收敛与幂等保护），读回任务
  状态确认已进 ``failed`` 后才计数并对归属人发一次失败通知 + 事件时间线留一条可见回执。

选行只取 ``dispatched`` / ``running``：``queued`` 是待执行状态，``fail_task`` 对其
早退（回炉任务不得被判死），选中它只会得到「计数已加、状态未变」的假终态。
已终态的任务不再匹配，因此重复执行幂等。
阈值只认平台仓储凭据写入的仓级台账：调用方凭据看不到仓库不构成这里的判据。
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from src.kernel.config import log

#: 任务超时阈值（小时）：低于此值不收敛，避免把刚派发的任务误杀。
DEFAULT_FAIL_HOURS = 24.0

ENV_FAIL_HOURS = "GRAPE_UNREACHABLE_TASK_FAIL_HOURS"
ENV_ENFORCE = "GRAPE_UNREACHABLE_TASK_ENFORCE"

_ACTIVE_TASK_STATUSES = ("dispatched", "running")


def fail_hours() -> float:
    raw = (os.environ.get(ENV_FAIL_HOURS) or "").strip()
    if not raw:
        return DEFAULT_FAIL_HOURS
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FAIL_HOURS
    return val if val > 0 else DEFAULT_FAIL_HOURS


def enforce_enabled() -> bool:
    """enforce 档开关（默认关闭 = 只告警）。"""
    return (os.environ.get(ENV_ENFORCE) or "").strip().lower() in (
        "1", "true", "yes", "on")


def _age_hours(raw, now_ts: float) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (now_ts - dt.timestamp()) / 3600.0)


def _reason_of(state: dict) -> str:
    from src.domains.runtime.vcs import issue_poll_breaker as breaker
    return breaker.unreachable_reason(state) or "repo_unreachable"


def sweep_unreachable_repo_tasks_once(*, now: float | None = None,
                                      enforce: bool | None = None,
                                      limit: int = 500) -> dict:
    """一轮收敛：返回 ``{candidates, failed, warned, enforce, repos}``。

    调用方（sweeper）只需把返回值计入本轮清理量；异常一律上抛给 sweeper 记录，
    本函数不吞异常，避免「收敛没跑」被静默当成「没有可收敛任务」。
    """
    from src.domains.runtime.vcs import issue_poll_breaker as breaker
    from src.kernel.owner_db import db_pair

    now_ts = time.time() if now is None else float(now)
    hours = fail_hours()
    _enforce = enforce_enabled() if enforce is None else bool(enforce)
    out = {"candidates": 0, "failed": 0, "warned": 0,
           "enforce": _enforce, "repos": []}

    db, db_lock = db_pair("runtime")
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, repo_key, issue_id, agent_type, event_seq, status, "
            "started_at, created_at FROM agent_tasks "
            f"WHERE status IN ({','.join('?' * len(_ACTIVE_TASK_STATUSES))})",
            _ACTIVE_TASK_STATUSES)
        rows = c.fetchall() or []

    candidates: list[tuple] = []
    seen_repos: dict[str, int] = {}
    for tid, repo_key, issue_id, agent_type, event_seq, status, started_at, created_at in rows:
        age = _age_hours(started_at, now_ts)
        if age is None:
            age = _age_hours(created_at, now_ts)
        if age is None or age < hours:
            continue
        try:
            if not breaker.repo_unreachable(repo_key):
                continue
        except Exception as exc:  # noqa: BLE001 - 台账读失败不放行收敛
            log.debug(f"unreachable-convergence: ledger read failed for {repo_key}: {exc}")
            continue
        candidates.append((tid, repo_key, issue_id, agent_type, event_seq, status, age))
        seen_repos[repo_key] = seen_repos.get(repo_key, 0) + 1
        if len(candidates) >= max(1, int(limit)):
            break

    out["candidates"] = len(candidates)
    out["repos"] = sorted(seen_repos)
    if not candidates:
        return out

    if not _enforce:
        for repo_key, count in sorted(seen_repos.items()):
            st = breaker.state(repo_key)
            log.warning(
                f"unreachable-convergence: {count} task(s) on unreachable repo "
                f"{repo_key} older than {hours:g}h would be failed "
                f"(reason={_reason_of(st)}, warn mode — no status change; "
                f"set {ENV_ENFORCE}=1 to enforce)")
        out["warned"] = len(candidates)
        return out

    from src.domains.runtime.engine.service import fail_task, get_task
    from src.domains.runtime.pipeline_failure_notify import (
        notify_node_failure, record_terminal_receipt)
    for tid, repo_key, issue_id, agent_type, event_seq, status, age in candidates:
        st = breaker.state(repo_key)
        reason = (f"上游仓库不可达（{_reason_of(st)}）：任务已在 {status} 停留 "
                  f"{age:.1f}h，超过 {hours:g}h 阈值，平台收敛为 failed")
        try:
            fail_task(tid, reason, exit_code=-1, error_code="REPO_UNREACHABLE")
        except Exception as exc:  # noqa: BLE001 - 单任务失败不阻断整轮
            log.warning(f"unreachable-convergence: fail_task {tid} failed: {exc}")
            continue
        # 只有真正进入 failed 的任务才计数并通知：fail_task 对已回队/已取消/已被
        # 接管的任务早退，此时通知会对外呈现一个并不存在的终态。
        try:
            after = (get_task(tid) or {}).get("status")
        except Exception as exc:  # noqa: BLE001 - 读回失败按未确认处理
            log.warning(f"unreachable-convergence: task {tid} status unverified: {exc}")
            continue
        if after != "failed":
            log.info(f"unreachable-convergence: task {tid} not failed "
                     f"(status={after or '?'}), skipped")
            continue
        out["failed"] += 1
        try:
            record_terminal_receipt(repo_key, issue_id, agent_type,
                                    seq=int(event_seq or 0), kind="failed",
                                    reason=reason)
            notify_node_failure(repo_key, issue_id, agent_type,
                                seq=int(event_seq or 0), reason=reason)
        except Exception as exc:  # noqa: BLE001 - 通知失败不回滚已落终态
            log.warning(f"unreachable-convergence: notify {repo_key}/{issue_id} failed: {exc}")
    log.error(
        f"unreachable-convergence: failed {out['failed']} task(s) on unreachable "
        f"repo(s) {', '.join(sorted(seen_repos))} (threshold {hours:g}h, enforce)")
    return out
