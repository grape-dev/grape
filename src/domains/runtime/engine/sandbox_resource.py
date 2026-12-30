from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS

STATS_CODE = "SANDBOX_RESOURCE_STATS"
CORRECTED_CODE = "SANDBOX_RESOURCE_CORRECTED"
FAILURE_CATEGORY = "sandbox_resource"

REASON_THROTTLED = "throttled"
REASON_NO_MORE_RESOURCE = "no_more_resource"
REASON_PLATFORM_RESOURCE = "platform_resource"
REASON_SANDBOX_EVICT = "sandbox_evict"


def _evict_retry_limit() -> int:
    try:
        return max(1, int(os.environ.get("SANDBOX_EVICT_RETRY_LIMIT", "2")))
    except (TypeError, ValueError):
        return 2

_KILLED_ERROR_TYPES = ("ProcessKilled", "SandboxEvicted")

_RESOURCE_MARKERS = (
    (REASON_PLATFORM_RESOURCE, re.compile(r"\b130597\b", re.I)),
    (REASON_NO_MORE_RESOURCE, re.compile(r"no\s*more\s*resource|out\s*of\s*resource", re.I)),
    (REASON_THROTTLED, re.compile(r"\bthrottl(?:e|ed|ing)\b", re.I)),
)

try:
    PROBE_EVIDENCE_TTL_SECONDS = int(os.environ.get("SANDBOX_PROBE_EVIDENCE_TTL_SECONDS", "600"))
except (TypeError, ValueError):
    PROBE_EVIDENCE_TTL_SECONDS = 600
    logging.getLogger("devops-bot").warning(
        "SANDBOX_PROBE_EVIDENCE_TTL_SECONDS bad value %r, fallback to 600",
        os.environ.get("SANDBOX_PROBE_EVIDENCE_TTL_SECONDS"))
PROBE_EVIDENCE_REFRESH_SECONDS = 300


def probe_evidence_refresh_seconds() -> int:
    try:
        _raw = int(os.environ.get("PROBE_EVIDENCE_REFRESH_INTERVAL",
                                  str(PROBE_EVIDENCE_REFRESH_SECONDS)))
    except (TypeError, ValueError):
        _raw = PROBE_EVIDENCE_REFRESH_SECONDS
    return max(30, min(_raw, PROBE_EVIDENCE_REFRESH_SECONDS))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _marker(text: Any) -> str:
    _txt = str(text or "")
    for reason, rx in _RESOURCE_MARKERS:
        if rx.search(_txt):
            return reason
    return ""


def _has_cloud_sandbox_record(task_id: Any) -> bool:
    tid = str(task_id or "").strip()
    if not tid:
        return False
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT 1 FROM grape_t_cloud_sandboxes WHERE task_id=? LIMIT 1",
                (tid,)).fetchone()
        return bool(row)
    except DB_ERRORS as e:
        log.warning(f"sandbox_resource: cloud sandbox record lookup failed "
                    f"task={tid}: {type(e).__name__}: {e}")
        return False


def classify_failure(failure_info: Optional[dict] = None, *,
                     error: Any = "", exit_code: Any = None,
                     task: Optional[dict] = None, sandbox_record: Any = None) -> Dict[str, Any]:
    info = failure_info if isinstance(failure_info, dict) else {}
    _et = str(info.get("error_type") or "")
    _msg = str(info.get("message") or "")
    _reason = _marker(_msg) or _marker(error)
    if not _reason:
        try:
            from src.api.watchdog_redispatch_guard import classify_infra_failure
            _ev = classify_infra_failure(info, exit_code=exit_code, result=str(error or ""),
                                        task=task, sandbox_record=sandbox_record)
        except Exception:
            _ev = {"infra": False}
        if _ev.get("infra"):
            return {"infra": True, "reason": REASON_SANDBOX_EVICT,
                    "matched": _ev.get("cause") or REASON_SANDBOX_EVICT, "error_type": _et,
                    "evict_evidence": _ev.get("evidence") or ""}
        return {"infra": False, "reason": "", "matched": "", "error_type": _et}
    try:
        _code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        _code = None
    _killed = _et in _KILLED_ERROR_TYPES or (_code is not None and _code < 0)
    if _reason in (REASON_PLATFORM_RESOURCE, REASON_NO_MORE_RESOURCE) or _killed:
        return {"infra": True, "reason": _reason, "matched": _reason, "error_type": _et}
    return {"infra": False, "reason": _reason, "matched": "missing_terminated_context",
            "error_type": _et}


def parse_errors(raw: Any) -> List[Any]:
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return [str(raw)]
    return value if isinstance(value, list) else [str(value)]


def _append_stats(task_id: str, *, reason: str, provider: str, error: str = "",
                  requeued: bool = False, active: Any = None, maximum: Any = None,
                  cursor=None) -> Dict[str, int]:
    from src.kernel.db_registry import transaction_for

    now = _now_iso()
    out = {"throttled_count": 0, "resource_count": 0, "requeue_count": 0,
           "evict_count": 0}
    try:
        import contextlib
        with (contextlib.nullcontext(cursor) if cursor is not None
              else transaction_for("runtime")) as c:
            for _attempt in range(3):
                row = c.execute("SELECT errors FROM agent_tasks WHERE id=?",
                                (task_id,)).fetchone()
                if not row:
                    return out
                entries = parse_errors(row[0])
                prior: Dict[str, Any] = {}
                kept: List[Any] = []
                for entry in entries:
                    if isinstance(entry, dict) and entry.get("error_code") == STATS_CODE:
                        prior = entry
                    else:
                        kept.append(entry)
                out = {
                    "throttled_count": int(prior.get("throttled_count") or 0),
                    "resource_count": int(prior.get("resource_count") or 0),
                    "requeue_count": int(prior.get("requeue_count") or 0),
                    "evict_count": int(prior.get("evict_count") or 0),
                }
                if reason == REASON_THROTTLED:
                    out["throttled_count"] += 1
                elif reason == REASON_SANDBOX_EVICT:
                    out["evict_count"] += 1
                else:
                    out["resource_count"] += 1
                if requeued:
                    out["requeue_count"] += 1
                entry = {
                    "error_code": STATS_CODE,
                    "reason": reason,
                    "provider": provider or "",
                    "throttled_count": out["throttled_count"],
                    "resource_count": out["resource_count"],
                    "requeue_count": out["requeue_count"],
                    "evict_count": out["evict_count"],
                    "first_seen_at": prior.get("first_seen_at") or now,
                    "last_seen_at": now,
                    "last_error": str(error or "")[:300],
                }
                if active is not None:
                    entry["active_count"] = int(active)
                if maximum is not None:
                    entry["max_sandboxes"] = int(maximum)
                kept.append(entry)
                c.execute(
                    "UPDATE agent_tasks SET errors=? "
                    "WHERE id=? AND COALESCE(errors,'')=COALESCE(?,'')",
                    (json.dumps(kept, ensure_ascii=False), task_id, row[0]))
                if int(getattr(c, "rowcount", 0) or 0):
                    return out
            log.warning(f"sandbox_resource: stats CAS retry exhausted for {task_id} "
                        f"(concurrent writers); dropping this metric increment")
        return out
    except Exception as e:
        log.warning(f"sandbox_resource: record stats failed for {task_id}: {e}")
        return out


def _provider_of(task: Optional[dict]) -> str:
    task = task or {}
    try:
        return str(task.get("sandbox_provider") or "")
    except Exception:
        return ""


def _requeue_for_infra(task_id: str, *, reason: str, provider: str, error: str = "",
                       active: Any = None, maximum: Any = None) -> bool:
    from src.kernel.db_registry import transaction_for

    ok = False
    try:
        with transaction_for("runtime") as c:
            row = c.execute(
                "SELECT runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, status "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                return False
            runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, status = row
            if (status or "") == "queued":
                _append_stats(task_id, reason=reason, provider=provider, error=error,
                              requeued=False, active=active, maximum=maximum, cursor=c)
                return True
            if (status or "") not in ("running", "dispatched"):
                return False
            _tag = pool_tag or (agent_type or "")
            _pool_agent_type = pool_agent_type or (agent_type or "")
            now = _now_iso()
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, "
                "stream_ended=0, self_reported=0, exit_code=NULL, result_text='', "
                "pool_tag=?, pool_agent_type=?, created_at=? "
                "WHERE id=? AND status IN ('running','dispatched')",
                (_tag, _pool_agent_type, now, task_id))
            ok = c.rowcount > 0
            if ok:
                if runtime_id:
                    try:
                        from src.domains.runtime.engine.service import release_busy_slot
                        release_busy_slot(runtime_id, cursor=c)
                    except Exception as e:
                        log.warning(f"sandbox_resource: release_busy_slot {runtime_id} failed: {e}")
                if event_seq:
                    try:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            ("沙箱平台限流/资源不足，任务已自动回队重试（非引擎失败）"
                             f" [queue_reason={reason}]", event_seq))
                    except Exception as e:
                        log.warning(f"sandbox_resource: sync event pending failed for {task_id}: {e}")
            _append_stats(task_id, reason=reason, provider=provider, error=error,
                          requeued=ok, active=active, maximum=maximum, cursor=c)
    except Exception as e:
        log.warning(f"sandbox_resource: requeue failed for {task_id}: {e}", exc_info=True)
        return False
    if ok:
        try:
            from src.domains.runtime.engine.service import report_messages
            report_messages(task_id, [{
                "type": "task:retry",
                "data": "沙箱平台限流/资源不足，任务已自动回队（非引擎失败，不计健康分）",
            }])
        except Exception as e:
            log.debug(f"sandbox_resource: notify retry failed for {task_id}: {e}")
    return ok


def _evict_attempts(task_id: str) -> int:
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        for entry in parse_errors(row[0] if row else None):
            if isinstance(entry, dict) and entry.get("error_code") == STATS_CODE:
                return int(entry.get("evict_count") or 0)
    except Exception as e:
        log.debug(f"sandbox_resource: read evict attempts failed for {task_id}: {e}")
    return 0


def handle_task_failure(task_id: str, task: Optional[dict], *, failure_info: Optional[dict] = None,
                        error: Any = "", exit_code: Any = None) -> Optional[str]:
    cls = classify_failure(failure_info, error=error, exit_code=exit_code,
                           task=task,
                           sandbox_record=lambda: _has_cloud_sandbox_record(task_id))
    if not cls.get("infra"):
        return None
    status = str((task or {}).get("status") or "")
    if status and status not in ("running", "dispatched", "queued"):
        return None
    provider = _provider_of(task)
    if status == "queued":
        _append_stats(task_id, reason=cls["reason"], provider=provider, error=error,
                      requeued=False)
        log.info(f"sandbox_resource: task {task_id} already queued, skip late failed "
                 f"(reason={cls['reason']})")
        return "already_requeued"
    if cls["reason"] == REASON_SANDBOX_EVICT:
        _limit = _evict_retry_limit()
        if _evict_attempts(task_id) >= _limit:
            _append_stats(task_id, reason=cls["reason"], provider=provider, error=error,
                          requeued=False)
            log.warning(f"sandbox_resource: task {task_id} evict retry exhausted "
                        f"(attempts>={_limit}), continue fail path")
            return "exhausted"
    ok = _requeue_for_infra(task_id, reason=cls["reason"], provider=provider, error=error)
    if ok:
        log.info(f"sandbox_resource: task {task_id} requeued (reason={cls['reason']}, "
                 f"provider={provider or '-'}) — skip fail_task")
        return "requeued"
    return None


def correct_failed_tasks(runtime_ids: Optional[List[int]] = None, dry_run: bool = False) -> Dict[str, Any]:
    from src.kernel.db_registry import cursor_for

    rids = [int(r) for r in (runtime_ids or []) if r]
    where = "status='failed' AND COALESCE(failure_category,'')=''"
    params: List[Any] = []
    if rids:
        where += " AND runtime_id IN (" + ",".join("?" for _ in rids) + ")"
        params.extend(rids)
    scanned = 0
    ids: List[str] = []
    affected: set = set()
    rows: List[Any] = []
    with cursor_for("runtime") as c:
        rows = list(c.execute(
            f"SELECT id, event_seq, errors, runtime_id FROM agent_tasks WHERE {where}", tuple(params)
        ).fetchall() or [])
    scanned = len(rows)
    infos: Dict[Any, dict] = {}
    _seqs: List[int] = []
    _skipped_seq = 0
    for _t, s, _e, _r in rows:
        if not s:
            continue
        try:
            _seqs.append(int(s))
        except (TypeError, ValueError):
            _skipped_seq += 1
    if _skipped_seq:
        log.warning(f"sandbox_resource: correct_failed_tasks skipped "
                    f"{_skipped_seq} row(s) with non-numeric event_seq "
                    f"(correction coverage gap — inspect agent_tasks.event_seq)")
    _seqs = sorted(set(_seqs))
    from src.domains.runtime.agents.failure_info import parse_failure_info
    for _i in range(0, len(_seqs), 500):
        _chunk = _seqs[_i:_i + 500]
        with cursor_for("runtime") as c:
            _q = ("SELECT seq, failure_info FROM events WHERE seq IN ("
                  + ",".join("?" for _ in _chunk) + ")")
            for _seq, _fi in (c.execute(_q, tuple(_chunk)).fetchall() or []):
                if not _fi:
                    continue
                try:
                    infos[_seq] = parse_failure_info(_fi)
                except Exception as _pe:
                    log.debug(f"sandbox_resource: parse failure_info failed "
                              f"seq={_seq}: {_pe}")

    cloud_ids: set = set()
    _tids = [str(tid) for tid, _s, _e, _r in rows if str(tid or "").strip()]
    for _i in range(0, len(_tids), 500):
        _chunk = _tids[_i:_i + 500]
        try:
            with cursor_for("runtime") as c:
                _q = ("SELECT DISTINCT task_id FROM grape_t_cloud_sandboxes "
                      "WHERE task_id IN (" + ",".join("?" for _ in _chunk) + ")")
                for (_tid,) in (c.execute(_q, tuple(_chunk)).fetchall() or []):
                    cloud_ids.add(str(_tid or "").strip())
        except DB_ERRORS as e:
            # Degrade in the same direction as _has_cloud_sandbox_record():
            # a DB failure must not abort the whole correction batch; the
            # affected chunk simply contributes no cloud-sandbox evidence.
            log.warning(
                f"sandbox_resource: batch cloud sandbox lookup failed "
                f"chunk={_i // 500} size={len(_chunk)}: {type(e).__name__}: {e}")
            continue

    pending: List[tuple] = []
    for tid, event_seq, errors_raw, row_rid in rows:
        info = infos.get(event_seq) or {}
        cls = classify_failure(info, error="", exit_code=info.get("exit_code"),
                               sandbox_record=lambda _tid=tid: str(_tid or "").strip() in cloud_ids)
        if not cls.get("infra"):
            continue
        ids.append(tid)
        try:
            if int(row_rid or 0) > 0:
                affected.add(int(row_rid))
        except (TypeError, ValueError):
            pass
        if dry_run:
            continue
        entries = parse_errors(errors_raw)
        entries = [e for e in entries
                   if not (isinstance(e, dict) and e.get("error_code") == CORRECTED_CODE)]
        entries.append({
            "error_code": CORRECTED_CODE,
            "failure_category": FAILURE_CATEGORY,
            "reason": cls["reason"],
            "corrected_at": _now_iso(),
            "note": "historical correction for Issue #4888; original status/errors preserved",
        })
        pending.append((tid, json.dumps(entries, ensure_ascii=False)))
    if pending:
        from src.kernel.db_registry import transaction_for
        with transaction_for("runtime") as c:
            for tid, payload in pending:
                c.execute(
                    "UPDATE agent_tasks SET failure_category=?, errors=? WHERE id=?",
                    (FAILURE_CATEGORY, payload, tid))
    if not dry_run and affected:
        _recompute_health_for(sorted(affected))
    log.info(f"sandbox_resource: correct_failed_tasks scanned={scanned} corrected={len(ids)} "
             f"dry_run={dry_run} runtimes={sorted(affected)} ids={ids[:20]}")
    return {"scanned": scanned, "corrected": len(ids), "ids": ids, "dry_run": dry_run,
            "runtimes": sorted(affected)}


def _recompute_health_for(runtime_ids: List[int]) -> None:
    if not runtime_ids:
        return
    try:
        from src.domains.runtime.engine import health_scorer
    except Exception as e:
        log.warning(f"sandbox_resource: health_scorer unavailable for recompute: {e}")
        return
    for rid in runtime_ids:
        try:
            health_scorer.invalidate_cache(int(rid))
            health_scorer.get_health_score(int(rid), force_refresh=True)
        except Exception as e:
            log.warning(f"sandbox_resource: recompute health for runtime {rid} failed: {e}")
