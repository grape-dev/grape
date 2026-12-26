from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.sandbox_orphan import (
    DESYNC_TASK_STATES,
    desync_grace_ok,
    desync_grace_s,
    orphan_window_s,
    sandbox_orphan_reason,
    stale_running_orphan_reason,
    terminal_lookback_s,
)
from src.kernel.sandbox_states import (
    ABNORMAL_TERMINAL_SANDBOX_STATES,
    ACTIONABLE_TERMINAL_SANDBOX_STATES,
    KILL_RETRY_SANDBOX_STATES,
    LIVE_SANDBOX_STATES,
    RECLAIMABLE_SANDBOX_STATES,
)

_SANDBOX_COLUMNS = ("id", "sandbox_id", "task_id", "state",
                    "last_refresh_at", "provider_id", "created_at")
_TASK_COLUMNS = ("id", "status", "event_seq", "runtime_id")

_DESYNC_TXT = ("中断：沙箱已进入终态但任务未收敛（终态回报丢失，对账 sweeper 兜底回收）")
_IDLE_ORPHAN_TXT = ("中断：沙箱停止续租且任务长时间无执行消息（worker 失联/静默超时，"
                    "对账 sweeper 兜底回收）")

_DEFAULT_MAX_ROWS = 5000
_DEFAULT_KILL_MAX_ATTEMPTS = 10

_LIVE_STATES = tuple(sorted(LIVE_SANDBOX_STATES))
_ACTIONABLE_TERMINAL_STATES = tuple(sorted(ACTIONABLE_TERMINAL_SANDBOX_STATES))

AUDIT_TASK_DESYNC_CONVERGED = "task_state_desync_converged"
AUDIT_SANDBOX_ORPHAN_RECLAIMED = "sandbox_orphan_reclaimed"
AUDIT_SANDBOX_SLOT_LEAKED = "sandbox_slot_leaked"


def _iso_now(now: str = "") -> str:
    return now or datetime.now(timezone.utc).isoformat()


def _cutoff_iso(now_iso: str, lookback_s: int) -> str:
    try:
        dt = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - timedelta(seconds=max(1, int(lookback_s)))).isoformat()


def _max_rows() -> int:
    try:
        return max(1, int(os.environ.get("CLOUD_SANDBOX_ORPHAN_MAX_ROWS",
                                         str(_DEFAULT_MAX_ROWS))))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_ROWS


def _placeholders(n: int) -> str:
    return ",".join(["?"] * int(n))


def _default_kill_fn(row: dict) -> tuple[bool, str]:
    provider_id = str(row.get("provider_id") or "")
    sandbox_id = str(row.get("sandbox_id") or "")
    if not provider_id or not sandbox_id:
        return False, "missing_provider_or_sandbox_id"
    try:
        from src.domains.mgmt import public as _mg
        raw = _mg.sandbox_provider_kill_config(provider_id)
        if not raw:
            return False, "provider_config_missing"
        _cfg_errors = "|".join(raw.get("config_errors") or [])
        from src.domains.runtime.agents.sandbox.backends import get_adapter
        adapter = get_adapter(raw.get("platform") or "")
        if adapter is None:
            return False, "adapter_unavailable"
        _db_row = {
            "platform": raw.get("platform", ""),
            "endpoint": raw.get("endpoint", ""),
            "api_key": raw.get("api_key", ""),
            "provider_id": raw.get("provider_id", provider_id),
            "extra_config": raw.get("extra_config") or {},
        }
        if raw.get("max_sandboxes") is not None:
            _db_row["max_sandboxes"] = raw["max_sandboxes"]
        cfg = adapter.normalize_db_config(_db_row)
        provider = adapter.build_provider(audit=None, credential=None, seccomp=None,
                                          alert_engine=None, config=dict(cfg))
        ok = bool(provider.kill_sandbox(sandbox_id))
        if not ok:
            log.warning(f"orphan sweep: kill sandbox {sandbox_id} returned failure")
            return False, _cfg_errors or "provider_returned_false"
        return True, ""
    except Exception as _e:
        log.warning(f"orphan sweep: kill sandbox {sandbox_id} failed: {_e}")
        return False, f"exception:{type(_e).__name__}"


def _fetch_rows(cursor_factory, sql: str, params=()) -> list[tuple]:
    with cursor_factory() as c:
        c.execute(sql, params)
        return list(c.fetchall() or [])


def _load_tasks(cursor_factory, task_ids: list[str]) -> dict[str, dict]:
    if not task_ids:
        return {}
    ph = _placeholders(len(task_ids))
    traw = _fetch_rows(cursor_factory,
                       f"SELECT id, status, event_seq, runtime_id FROM agent_tasks "
                       f"WHERE id IN ({ph})", tuple(task_ids))
    tasks = {str(t[0]): {"status": str(t[1] or ""), "event_seq": t[2],
                         "runtime_id": t[3] or 0,
                         "last_activity_at": ""}
             for t in traw}
    mraw = _fetch_rows(cursor_factory,
                       f"SELECT task_id, MAX(created_at) FROM task_messages "
                       f"WHERE task_id IN ({ph}) GROUP BY task_id", tuple(task_ids))
    for _tid, _last in mraw:
        if str(_tid) in tasks:
            tasks[str(_tid)]["last_activity_at"] = str(_last or "")
    return tasks


def _collect_rows(cursor_factory, max_rows: int, now_iso: str,
                  lookback_s: int) -> list[dict]:
    raw: list[tuple] = []
    raw.extend(_fetch_rows(
        cursor_factory,
        "SELECT id, sandbox_id, task_id, state, last_refresh_at, provider_id, created_at "
        "FROM grape_t_cloud_sandboxes "
        "WHERE task_id IS NOT NULL AND task_id <> '' "
        f"AND state IN ({_placeholders(len(_LIVE_STATES))}) "
        "ORDER BY created_at ASC LIMIT " + str(int(max_rows)),
        _LIVE_STATES))
    raw.extend(_fetch_rows(
        cursor_factory,
        "SELECT id, sandbox_id, task_id, state, last_refresh_at, provider_id, created_at "
        "FROM grape_t_cloud_sandboxes "
        "WHERE task_id IS NOT NULL AND task_id <> '' "
        f"AND state IN ({_placeholders(len(_ACTIONABLE_TERMINAL_STATES))}) "
        "AND last_refresh_at >= ? "
        "ORDER BY last_refresh_at DESC LIMIT " + str(int(max_rows)),
        _ACTIONABLE_TERMINAL_STATES + (_cutoff_iso(now_iso, lookback_s),)))
    raw.extend(_fetch_rows(
        cursor_factory,
        "SELECT id, sandbox_id, task_id, state, last_refresh_at, provider_id, created_at "
        "FROM grape_t_cloud_sandboxes "
        "WHERE task_id IS NOT NULL AND task_id <> '' "
        f"AND state IN ({_placeholders(len(KILL_RETRY_SANDBOX_STATES))}) "
        "AND last_refresh_at < ? "
        "ORDER BY last_refresh_at ASC LIMIT " + str(int(max_rows)),
        tuple(sorted(KILL_RETRY_SANDBOX_STATES)) + (_cutoff_iso(now_iso, lookback_s),)))
    seen: set = set()
    out: list[dict] = []
    for r in raw:
        rec = dict(zip(_SANDBOX_COLUMNS, r))
        key = rec.get("id")
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


def _runtime_info_anchors(cursor_factory, runtime_ids: list[int]) -> dict[int, tuple[str, str]]:
    if not runtime_ids:
        return {}
    from src.domains.runtime.public import runtime_info_platform, runtime_info_provider_id

    ph = _placeholders(len(runtime_ids))
    try:
        raw = _fetch_rows(cursor_factory,
                          f"SELECT id, runtime_info FROM agent_runtimes WHERE id IN ({ph})",
                          tuple(runtime_ids))
    except Exception as _e:
        log.warning(f"orphan sweep: runtime_info anchors read failed: {_e}")
        return {}
    out: dict[int, tuple[str, str]] = {}
    for rid, rinfo in raw:
        out[int(rid)] = (runtime_info_provider_id(rinfo), runtime_info_platform(rinfo))
    return out


def _resolve_empty_provider_ids(rows: list[dict], tasks: dict,
                                cursor_factory) -> list[dict]:
    unresolved = [r for r in rows if not str(r.get("provider_id") or "")]
    if not unresolved:
        return []
    runtime_ids = {int(tasks.get(str(r.get("task_id") or ""), {}).get("runtime_id") or 0)
                   for r in unresolved}
    runtime_ids.discard(0)
    anchors = _runtime_info_anchors(cursor_factory, sorted(runtime_ids))
    platform_cache: dict[str, str] = {}
    resolved: list[dict] = []
    for r in unresolved:
        tid = str(r.get("task_id") or "")
        rid = int(tasks.get(tid, {}).get("runtime_id") or 0)
        pid, platform = anchors.get(rid, ("", ""))
        if not pid and platform:
            if platform not in platform_cache:
                try:
                    from src.domains.mgmt import public as _mgmt
                    platform_cache[platform] = _mgmt.sandbox_provider_id_by_platform(platform)
                except Exception as _e:
                    log.warning(
                        f"orphan sweep: platform provider lookup failed ({platform}): {_e}")
                    platform_cache[platform] = ""
            pid = platform_cache[platform]
        if not pid:
            continue
        r["provider_id"] = pid
        r["_provider_backfilled"] = True
        resolved.append(r)
    if resolved:
        log.info(f"orphan sweep: resolved provider_id for {len(resolved)} ledger row(s)")
    return resolved


def _decide(rows: list[dict], tasks: dict, now_iso: str, window_s: int,
            grace_s: int | None = None) -> list[dict]:
    live_box_tasks = {str(r.get("task_id") or "") for r in rows
                      if str(r.get("state") or "").strip().lower() in LIVE_SANDBOX_STATES
                      and r.get("task_id")}
    _grace = desync_grace_s(window_s) if grace_s is None else max(1, int(grace_s))

    plan: list[dict] = []
    for r in rows:
        tid = str(r.get("task_id") or "")
        state = str(r.get("state") or "").strip().lower()
        tstatus = tasks.get(tid, {}).get("status", "")
        if state in ABNORMAL_TERMINAL_SANDBOX_STATES:
            if (tid and tstatus in DESYNC_TASK_STATES
                    and tid not in live_box_tasks
                    and desync_grace_ok(
                        last_refresh_at=r.get("last_refresh_at"),
                        last_activity_at=tasks.get(tid, {}).get("last_activity_at", ""),
                        now_iso=now_iso, grace_s=_grace)):
                plan.append({"kind": "desync", "row": r, "task_status": tstatus,
                             "reason": "sandbox_terminal_task_nonterminal"})
            continue
        if state in KILL_RETRY_SANDBOX_STATES:
            if str(r.get("sandbox_id") or ""):
                plan.append({"kind": "kill_retry", "row": r, "task_status": tstatus,
                             "reason": "kill_failed"})
            continue
        if state in LIVE_SANDBOX_STATES:
            reason = sandbox_orphan_reason(
                state=state, task_status=tstatus,
                last_refresh_at=r.get("last_refresh_at"), now_iso=now_iso,
                window_s=window_s)
            if reason:
                plan.append({"kind": "orphan", "row": r, "task_status": tstatus,
                             "reason": reason})
                continue
            idle_reason = stale_running_orphan_reason(
                task_status=tstatus,
                last_refresh_at=r.get("last_refresh_at"),
                last_activity_at=tasks.get(tid, {}).get("last_activity_at", ""),
                now_iso=now_iso, window_s=window_s)
            if idle_reason:
                plan.append({"kind": "orphan_task", "row": r, "task_status": tstatus,
                             "reason": idle_reason})
    return plan


def _still_current(row: dict, cursor_factory) -> bool:
    raw = _fetch_rows(cursor_factory,
                      "SELECT state, last_refresh_at FROM grape_t_cloud_sandboxes "
                      "WHERE id=?", (row.get("id"),))
    if not raw:
        return False
    latest = (str(raw[0][0] or "").strip().lower(), str(raw[0][1] or ""))
    snapshot = (str(row.get("state") or "").strip().lower(),
                str(row.get("last_refresh_at") or ""))
    return latest == snapshot


class _KillOutcome:

    __slots__ = ("destroyed", "reason")

    def __init__(self, destroyed: bool | None, reason: str = ""):
        self.destroyed = destroyed
        self.reason = reason


def _split_kill_result(result) -> tuple[bool, str]:
    if isinstance(result, tuple):
        return bool(result[0]), str(result[1] or "")
    return bool(result), ""


def _kill_plan(plan: list[dict], kill_fn,
               cursor_factory) -> tuple[dict[int, _KillOutcome], int, int]:
    out: dict[int, _KillOutcome] = {}
    skipped = 0
    recheck_failures = 0
    for idx, item in enumerate(plan):
        if item["kind"] == "desync":
            continue
        row = item["row"]
        if not str(row.get("sandbox_id") or ""):
            out[idx] = _KillOutcome(False, "missing_sandbox_id")
            continue
        try:
            current = _still_current(row, cursor_factory)
        except Exception as _re:
            log.warning(f"orphan sweep: recheck {row.get('sandbox_id')} failed: {_re}")
            out[idx] = _KillOutcome(None)
            recheck_failures += 1
            continue
        if not current:
            out[idx] = _KillOutcome(None)
            skipped += 1
            continue
        try:
            destroyed, reason = _split_kill_result(kill_fn(row))
            out[idx] = _KillOutcome(destroyed, reason)
        except Exception as _ke:
            log.warning(f"orphan sweep: kill_fn raised for {row.get('sandbox_id')}: {_ke}")
            out[idx] = _KillOutcome(False, f"exception:{type(_ke).__name__}")
    return out, skipped, recheck_failures


def _write_audits(entries: list[tuple[str, dict]]) -> None:
    for event, detail in entries:
        try:
            from src.domains.mgmt import public as _mgmt
            _mgmt.log_audit(event, user_id="0", operator_id="0", detail=detail)
        except Exception as _e:
            log.warning(f"orphan sweep: audit {event} failed: {_e}")


def _new_stats() -> dict:
    return {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0,
            "renewed_skipped": 0, "failed": {}}


def _finish(stats: dict, row_count: int = 0, planned: int = 0, killed: int = 0) -> dict:
    log.info(f"orphan sweep: round rows={row_count} planned={planned} killed={killed} "
             f"renewed_skipped={stats['renewed_skipped']} "
             f"failed={stats['failed'] or '-'} stats={stats}")
    return stats


def _fail(stats: dict, segment: str, err, row_count: int = 0,
          planned: int = 0) -> dict:
    from src.kernel import sandbox_orphan_metrics as _metrics

    stats["failed"][segment] = stats["failed"].get(segment, 0) + 1
    _metrics.record_sweep_failure(segment)
    log.warning(f"orphan sweep: {segment} segment failed: {err}")
    return _finish(stats, row_count, planned)


def _record_recheck_failures(stats: dict, recheck_failures: int) -> None:
    if not recheck_failures:
        return
    from src.kernel import sandbox_orphan_metrics as _metrics

    stats["failed"]["recheck"] = stats["failed"].get("recheck", 0) + recheck_failures
    for _ in range(recheck_failures):
        _metrics.record_sweep_failure("recheck")


def _release_task_slots(c, tid: str, tasks: dict) -> None:
    rid = int(tasks.get(tid, {}).get("runtime_id") or 0)
    if not rid:
        return
    try:
        from src.domains.runtime.engine.service import release_busy_slot
        release_busy_slot(rid, cursor=c)
    except Exception as _le:
        log.warning(f"orphan sweep: release busy slot {tid} failed: {_le}")
    try:
        from src.domains.runtime.engine.session_guard import note_claim_outcome
        note_claim_outcome(c, rid, "failed")
    except Exception as _se:
        log.warning(f"orphan sweep: note claim outcome {tid} failed: {_se}")


def _converge_task(c, item: dict, tasks: dict, now_iso: str,
                   stats: dict, audits: list[tuple[str, dict]]) -> None:
    from src.kernel import sandbox_orphan_metrics as _metrics

    row = item["row"]
    kind = item["kind"]
    tid = str(row.get("task_id") or "")
    _txt = _DESYNC_TXT if kind == "desync" else _IDLE_ORPHAN_TXT
    c.execute(
        "UPDATE agent_tasks SET status='failed', exit_code=-1, "
        "completed_at=?, errors=?, result_text=? WHERE id=? "
        f"AND status IN ({_placeholders(len(DESYNC_TASK_STATES))})",
        (now_iso, _txt, _txt, tid) + tuple(sorted(DESYNC_TASK_STATES)))
    if int(getattr(c, "rowcount", 0) or 0) <= 0:
        return
    ev = tasks.get(tid, {}).get("event_seq")
    if ev:
        try:
            c.execute(
                "UPDATE events SET status='failed', exit_code=-1, "
                "completed_at=?, result=? WHERE seq=? "
                "AND status IN ('pending','running')",
                (now_iso, _txt, ev))
        except Exception as _ee:
            log.warning(f"orphan sweep: event {ev} converge failed: {_ee}")
    stats["task_desync"] += 1
    _metrics.record_task_state_desync(item["reason"])
    audits.append((AUDIT_TASK_DESYNC_CONVERGED, {
        "source": "sandbox_orphan_sweep",
        "task_id": tid,
        "event_seq": ev or 0,
        "sandbox_row_id": row.get("id"),
        "sandbox_id": str(row.get("sandbox_id") or ""),
        "reason": item["reason"],
        "from": str(item["task_status"] or ""),
        "to": "failed",
    }))
    _release_task_slots(c, tid, tasks)


def _write_ledger(c, item: dict, outcome: _KillOutcome, now_iso: str,
                  stats: dict, audits: list[tuple[str, dict]]) -> None:
    from src.kernel import sandbox_orphan_metrics as _metrics

    row = item["row"]
    kind = item["kind"]
    reason = item["reason"]
    if row.get("_provider_backfilled"):
        c.execute("UPDATE grape_t_cloud_sandboxes SET provider_id=? "
                  "WHERE id=? AND (provider_id IS NULL OR provider_id='')",
                  (str(row.get("provider_id") or ""), row.get("id")))
    _detail_base = {
        "source": "sandbox_orphan_sweep",
        "sandbox_row_id": row.get("id"),
        "sandbox_id": str(row.get("sandbox_id") or ""),
        "task_id": str(row.get("task_id") or ""),
        "reason": reason,
        "from": str(row.get("state") or ""),
    }
    _reclaim_states = tuple(sorted(RECLAIMABLE_SANDBOX_STATES))
    _ph_state = _placeholders(len(_reclaim_states))
    if outcome.destroyed:
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET state='killed', "
            "last_refresh_at=?, last_error=?, "
            "kill_attempts=COALESCE(kill_attempts,0)+1 WHERE id=? "
            f"AND state IN ({_ph_state})",
            (now_iso, f"reclaimed by orphan sweep ({reason})",
             row.get("id")) + _reclaim_states)
        if int(getattr(c, "rowcount", 0) or 0) <= 0:
            return
        if kind in ("orphan", "orphan_task"):
            stats["orphan_sandbox"] += 1
            _metrics.record_orphan_sandbox_running(reason)
        audits.append((AUDIT_SANDBOX_ORPHAN_RECLAIMED, {**_detail_base, "to": "killed"}))
        return
    _kill_reason = outcome.reason or "kill_failed"
    try:
        _kill_max = max(1, int(os.environ.get("SANDBOX_KILL_MAX_ATTEMPTS", "10")))
    except Exception:
        _kill_max = _DEFAULT_KILL_MAX_ATTEMPTS
    _new_err = f"kill failed: {reason} ({_kill_reason})"[:500]
    c.execute(
        "UPDATE grape_t_cloud_sandboxes SET state=CASE WHEN "
        "COALESCE(kill_attempts,0)+1 >= ? THEN 'lost' ELSE 'kill_failed' END, "
        "last_error=?, kill_attempts=COALESCE(kill_attempts,0)+1 WHERE id=? "
        f"AND state IN ({_ph_state})",
        (_kill_max, _new_err, row.get("id")) + _reclaim_states)
    if int(getattr(c, "rowcount", 0) or 0) <= 0:
        return
    if kind in ("orphan", "orphan_task"):
        stats["orphan_sandbox"] += 1
        _metrics.record_orphan_sandbox_running(reason)
    stats["slot_leaked"] += 1
    _metrics.record_sandbox_slot_leaked(_kill_reason)
    if kind != "kill_retry":
        audits.append((AUDIT_SANDBOX_SLOT_LEAKED,
                       {**_detail_base, "to": "kill_failed", "kill_reason": _kill_reason}))


def _write_plan(plan: list[dict], tasks: dict, kills: dict[int, _KillOutcome],
                cursor_factory, commit, now_iso: str) -> tuple[dict, list[tuple[str, dict]]]:
    stats = {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    audits: list[tuple[str, dict]] = []
    with cursor_factory() as c:
        for idx, item in enumerate(plan):
            kind = item["kind"]
            if kind == "desync":
                _converge_task(c, item, tasks, now_iso, stats, audits)
                continue
            outcome = kills.get(idx)
            if outcome is None or outcome.destroyed is None:
                continue
            if kind == "orphan_task":
                _converge_task(c, item, tasks, now_iso, stats, audits)
            _write_ledger(c, item, outcome, now_iso, stats, audits)
        commit()
    return stats, audits


def sweep_sandbox_orphans_once(*, cursor_factory, commit, kill_fn=None,
                               window_s: int | None = None, now: str = "",
                               max_rows: int | None = None,
                               lookback_s: int | None = None,
                               grace_s: int | None = None) -> dict:
    stats = _new_stats()
    now_iso = _iso_now(now)
    _window = orphan_window_s() if window_s is None else int(window_s)
    _lookback = terminal_lookback_s() if lookback_s is None else int(lookback_s)
    if max_rows is None:
        max_rows = _max_rows()
    if kill_fn is None:
        kill_fn = _default_kill_fn

    try:
        rows = _collect_rows(cursor_factory, max_rows, now_iso, _lookback)
    except Exception as _e:
        return _fail(stats, "sandbox_read", _e)
    if not rows:
        return _finish(stats)
    task_ids = sorted({str(r.get("task_id") or "") for r in rows if r.get("task_id")})
    try:
        tasks = _load_tasks(cursor_factory, task_ids)
    except Exception as _e:
        return _fail(stats, "task_read", _e, len(rows))

    _resolve_empty_provider_ids(rows, tasks, cursor_factory)

    plan = _decide(rows, tasks, now_iso, _window, grace_s=grace_s)
    if not plan:
        return _finish(stats, len(rows), 0)

    try:
        kills, stats["renewed_skipped"], _recheck_failures = _kill_plan(
            plan, kill_fn, cursor_factory)
    except Exception as _e:
        return _fail(stats, "recheck", _e, len(rows), len(plan))
    _record_recheck_failures(stats, _recheck_failures)

    try:
        _wstats, audits = _write_plan(plan, tasks, kills, cursor_factory, commit, now_iso)
    except Exception as _e:
        return _fail(stats, "write", _e, len(rows), len(plan))
    for _key, _val in _wstats.items():
        stats[_key] += _val

    _write_audits(audits)
    return _finish(stats, len(rows), len(plan),
                   sum(1 for _o in kills.values() if _o.destroyed))
