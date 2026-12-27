from __future__ import annotations

import asyncio
import os

from src.domains.runtime.awaiting_input import (
    AWAITING_INPUT_SLA_HOURS,
    AWAITING_INPUT_STATUS,
    AWAITING_INPUT_WARN_HOURS,
    has_live_task,
    has_live_tasks_bulk,
    issue_event_ref,
    native_issue_key,
    read_state,
    read_states_bulk,
)
from src.kernel.config import log
from src.kernel.owner_db import db_pair
from src.kernel.repo_key import um_column_for_repo

_BG_TASKS: set = set()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


def _auto_advance_enabled() -> bool:
    return str(os.environ.get("GRAPE_AWAITING_INPUT_AUTO_ADVANCE", "1")).strip().lower() not in (
        "0", "false", "off")


def _has_live_task(repo_key: str, issue_number: int | str) -> bool:
    return has_live_task(repo_key, issue_number)


def _notify_uids(state: dict, assignee: str, created_by: str, repo_key: str) -> list:
    uids: list = []

    def _add(value) -> None:
        s = str(value or "").strip()
        if s and s not in ("0", "None") and s not in uids:
            uids.append(s)

    _add(state.get("user_id"))
    logins = [str(x or "").strip() for x in (assignee, created_by)]
    um_column = um_column_for_repo(repo_key)
    if not any(logins) or not um_column:
        return uids
    try:
        from src.domains.mgmt.public import mapped_user_id
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] user mapping unavailable: {e}")
        mapped_user_id = None
    for login in logins:
        if not login or mapped_user_id is None:
            continue
        try:
            _add(mapped_user_id(login, um_column=um_column))
        except Exception as e:  # noqa: BLE001
            log.warning(f"[awaiting-input] map user {login} failed: {e}")
    return uids


def _notify(uids, repo_key: str, issue_number: int | str, text: str,
            event_key: str) -> None:
    try:
        from src.domains.runtime.im.notify import enqueue_user_notify
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] notify channel unavailable: {e}")
        return
    for uid in uids:
        try:
            enqueue_user_notify(uid, "stalled", text, repo_key=repo_key,
                                issue_number=issue_number,
                                event_key=f"{event_key}:{uid}")
        except Exception as e:  # noqa: BLE001
            log.warning(f"[awaiting-input] notify failed {repo_key}/#{issue_number}: {e}")


def _cancel_stale(repo_key: str, issue_number: int | str, reason: str) -> bool:
    try:
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE issue SET status='cancelled', completed_reason=?, "
                "completed_at=datetime('now') WHERE repo_key=? AND issue_number=? "
                "AND status=?",
                (reason, repo_key, issue_number, AWAITING_INPUT_STATUS))
            changed = c.rowcount > 0
            db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] cancel stale failed {repo_key}/#{issue_number}: {e}")
        return False
    if not changed:
        return False
    try:
        from src.domains.runtime.event_store import append_event
        append_event(repo_key, "awaiting_input_stale_cancelled",
                     title="等待输入超时收敛", issue_id=issue_event_ref(issue_number),
                     agent_type="", source="grape", summary=reason[:200],
                     payload={"reason": reason, "sla_hours": AWAITING_INPUT_SLA_HOURS},
                     status="completed", entity_type="issue")
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] cancel event failed {repo_key}/#{issue_number}: {e}")
    return True


def sweep_once(limit: int = 500) -> dict:
    stats = {"scanned": 0, "warned": 0, "advanced": 0, "escalated": 0,
             "cancelled": 0, "skipped_live": 0}
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.issue_awaiting_input_rows(limit)
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] sweep scan failed: {e}")
        return stats
    auto = _auto_advance_enabled()
    pairs = [(str(r[0] or "").strip(), native_issue_key(r[1])) for r in rows]
    states = read_states_bulk(pairs)
    live_map = has_live_tasks_bulk(pairs)
    for repo_key, issue_number, row_uid, _updated_at, assignee, created_by in rows:
        repo_key = str(repo_key or "").strip()
        num = native_issue_key(issue_number)
        if not num:
            continue
        stats["scanned"] += 1
        state = states.get((repo_key, num)) or read_state(repo_key, num)
        if state.get("status") != AWAITING_INPUT_STATUS:
            continue
        age = state.get("age_hours")
        if age is None:
            continue
        live = live_map.get((repo_key, num))
        if live is None:
            live = _has_live_task(repo_key, num)
        if live:
            stats["skipped_live"] += 1
            continue
        episode = state.get("episode") or "legacy"
        pending = bool(state.get("pending_question"))
        targets = (_notify_uids({**state, "user_id": state.get("user_id") or row_uid},
                                assignee, created_by, repo_key)
                   if age > AWAITING_INPUT_WARN_HOURS else [])
        if targets:
            _notify(targets, repo_key, num,
                    f"Issue #{num} 已在等待你的输入 {age:.0f} 小时"
                    f"（{'有待答问题' if pending else '无待答问题，仅挂起'}），请跟进。",
                    f"awaiting-stale-warn:{num}:{episode}")
            stats["warned"] += 1
        if age <= AWAITING_INPUT_SLA_HOURS:
            continue
        if pending:
            if targets:
                _notify(targets, repo_key, num,
                        f"Issue #{num} 等待输入已超过 {AWAITING_INPUT_SLA_HOURS} 小时，"
                        f"已升级提醒归属人、指派人/创建人处理。",
                        f"awaiting-stale-critical:{num}:{episode}")
                stats["escalated"] += 1
            continue
        if not auto:
            continue
        outcome = _advance(repo_key, num)
        if outcome == "advanced":
            stats["advanced"] += 1
        elif outcome == "cancelled":
            stats["cancelled"] += 1
    if stats["scanned"]:
        log.info(f"[awaiting-input] sweep done: {stats}")
    return stats


def _advance(repo_key: str, issue_number: int | str) -> str:
    try:
        from src.domains.runtime.issue_resume import issue_resume_core
        out = issue_resume_core(repo_key, issue_number)
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] auto advance failed {repo_key}/#{issue_number}: {e}")
        out = {"dispatch": "failed"}
    if out.get("dispatch") == "ok":
        log.info(f"[awaiting-input] auto advanced {repo_key}/#{issue_number} "
                 f"→ stage={out.get('resume_stage') or '-'}")
        return "advanced"
    if out.get("dispatch") == "skipped":
        reason = (f"awaiting_input 超 {AWAITING_INPUT_SLA_HOURS}h 且无待答问题，"
                  f"无可推进的下一节点")
    else:
        reason = (f"awaiting_input 超 {AWAITING_INPUT_SLA_HOURS}h 且无待答问题，"
                  f"续办派发失败（{out.get('error_status') or 'unknown'}）")
    return "cancelled" if _cancel_stale(repo_key, issue_number, reason) else "failed"


async def awaiting_input_sweep_loop(interval: int) -> None:
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    while True:
        try:
            async with run_with_distributed_lock("awaiting_input_sweep", ttl=600) as acquired:
                if acquired:
                    await asyncio.to_thread(sweep_once)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("[awaiting-input] sweep cycle failed")
        await asyncio.sleep(max(int(interval), 60))


def start_awaiting_input_sweep_scheduler() -> None:
    interval = _int_env("GRAPE_AWAITING_INPUT_SWEEP_INTERVAL", 1800)
    task = asyncio.create_task(awaiting_input_sweep_loop(interval),
                               name="awaiting-input-sweep")
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    log.info(f"awaiting-input sweep scheduler started (interval={interval}s, "
             f"auto_advance={_auto_advance_enabled()})")


async def stop_awaiting_input_sweep_scheduler() -> None:
    for task in _BG_TASKS:
        task.cancel()
    await asyncio.gather(*_BG_TASKS, return_exceptions=True)