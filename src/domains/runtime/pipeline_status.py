
import json as _json
import logging
import re
from datetime import datetime, timezone

from src.kernel.db_registry import DomainUnavailable

from src.api.pipeline_constants import (
    DEFAULT_CONFIRM_MINUTES,
    PAUSED_ISSUE_STATUSES,
    PIPELINE_SEGMENT_EVENT_TYPES,
    TERMINAL_ISSUE_STAGES,
    TERMINAL_TASK_STATUSES,
)

log = logging.getLogger(__name__)

STATUS_PENDING = 0
STATUS_RUNNING = 1
STATUS_COMPLETED = 2
STATUS_FAILED = 3
STATUS_CANCELLED = 4
STATUS_SKIPPED = 5

EVENT_STATUS_MAP = {
    "pending": STATUS_PENDING,
    "running": STATUS_RUNNING,
    "completed": STATUS_COMPLETED,
    "failed": STATUS_FAILED,
    "cancelled": STATUS_CANCELLED,
    "skipped": STATUS_SKIPPED,
    "deduped": STATUS_SKIPPED,
    "takeover": STATUS_RUNNING,
}

DONE_STAGES = ("done", "pending_review")

DEDUP_LEFTOVER_STATUSES = ("skipped", "deduped")

from src.kernel.system_trace_events import (
    SYSTEM_TRACE_EVENT_TYPES,
    TRACE_ACTOR,
    TRACE_KIND_BY_EVENT_TYPE,
    TRACE_SOURCE,
    is_system_trace_event,
)

__all__ = [
    "SYSTEM_TRACE_EVENT_TYPES",
    "TRACE_ACTOR",
    "TRACE_KIND_BY_EVENT_TYPE",
    "TRACE_SOURCE",
    "is_system_trace_event",
    "attach_trace_origins",
    "attach_trace_origins_for",
    "trace_origin_resolver",
]


def _payload_dict(pl) -> dict:
    if isinstance(pl, str):
        try:
            pl = _json.loads(pl) if pl.strip() else {}
        except (TypeError, ValueError):
            return {}
    return pl if isinstance(pl, dict) else {}


def _trace_payload_of(e, extra: dict, seq) -> dict:
    inline = _payload_dict(e.get("payload"))
    raw = _payload_dict(extra.get(seq))
    if not raw:
        return inline
    merged = dict(raw)
    merged.update(inline)
    return merged


def _origin_from_payload(pl: dict) -> int:
    try:
        origin = int(pl.get("event_seq") or 0)
        if not origin and str(pl.get("receipt_kind") or "").strip():
            origin = int(pl.get("failed_event_seq") or 0)
        return origin
    except (TypeError, ValueError):
        return 0


def _trace_origin_seq(e, extra=None) -> int:
    if not isinstance(e, dict):
        return 0
    pl = _trace_payload_of(e, extra or {}, e.get("seq"))
    return _origin_from_payload(pl)


def _trace_receipt_kind(e, extra=None) -> str:
    if not isinstance(e, dict):
        return ""
    pl = _trace_payload_of(e, extra or {}, e.get("seq"))
    return str(pl.get("receipt_kind") or "").strip()


def _trace_task_id(e, extra=None) -> str:
    if not isinstance(e, dict):
        return ""
    pl = _trace_payload_of(e, extra or {}, e.get("seq"))
    return str(pl.get("task_id") or "")


def _mark_trace_rows(traces) -> None:
    for e in traces:
        e["is_trace"] = True
        e["trace_kind"] = TRACE_KIND_BY_EVENT_TYPE.get(
            str(e.get("event_type") or ""), "blocked")


def trace_origin_resolver(db, db_lock, reader=None):
    def _resolve_with_cursor(c, seqs):
        c.execute(
            "SELECT seq, payload FROM events WHERE seq IN ({})".format(
                ",".join("?" * len(seqs))),
            tuple(seqs))
        payloads = {int(r[0]): r[1] for r in c.fetchall()}
        meta, task_ids = {}, {}
        for seq, rp in payloads.items():
            pl = _payload_dict(rp)
            receipt_kind = str(pl.get("receipt_kind") or "")
            origin = _origin_from_payload(pl)
            meta[seq] = {"origin": origin, "receipt_kind": receipt_kind}
            if origin:
                continue
            tid = str(pl.get("task_id") or "")
            if tid:
                task_ids[seq] = tid
        if task_ids:
            ids = sorted(set(task_ids.values()))
            c.execute(
                "SELECT id, event_seq FROM agent_tasks WHERE id IN ({})".format(
                    ",".join("?" * len(ids))),
                tuple(ids))
            by_task = {str(r[0]): int(r[1]) for r in c.fetchall()
                       if r[1] is not None}
            for seq, tid in task_ids.items():
                if by_task.get(tid):
                    meta[seq]["origin"] = by_task[tid]
        return meta

    def _resolve(seqs):
        if not seqs:
            return {}
        if reader is not None:
            with reader() as c:
                return _resolve_with_cursor(c, seqs)
        with db_lock:
            c = db.cursor()
            try:
                return _resolve_with_cursor(c, seqs)
            finally:
                c.close()
    return _resolve


def _origin_meta(item):
    if isinstance(item, dict):
        try:
            origin = int(item.get("origin") or 0)
        except (TypeError, ValueError):
            origin = 0
        return origin, str(item.get("receipt_kind") or "").strip()
    try:
        return int(item or 0), ""
    except (TypeError, ValueError):
        return 0, ""


def _resolve_origins(traces, extra, origin_loader):
    resolved, receipt_kinds, missing = {}, {}, []
    for e in traces:
        origin = _trace_origin_seq(e, extra)
        if origin:
            resolved[id(e)] = origin
        else:
            missing.append(e)
        kind = _trace_receipt_kind(e, extra)
        if kind:
            receipt_kinds[id(e)] = kind
    if missing and origin_loader is not None:
        try:
            extra_meta = origin_loader([int(e["seq"]) for e in missing
                                        if e.get("seq") is not None]) or {}
        except (TypeError, ValueError, KeyError) as exc:
            log.debug(f"trace origins: lookup degraded: {exc!r}")
            extra_meta = {}
        except DomainUnavailable:
            raise
        except Exception as exc:
            log.warning(f"trace origins: lookup failed: {exc!r}")
            extra_meta = {}
        for e in missing:
            origin, kind = _origin_meta(extra_meta.get(int(e.get("seq") or 0)))
            if origin:
                resolved[id(e)] = origin
            if kind:
                receipt_kinds[id(e)] = kind
    return resolved, receipt_kinds


def _aggregate_trace_marks(traces, resolved, by_seq) -> None:
    marks = {}
    for e in traces:
        origin = resolved.get(id(e))
        if not origin:
            continue
        e["origin_event_seq"] = origin
        if e.get("receipt_kind"):
            continue
        kind = str(e.get("trace_kind") or "")
        bucket = marks.setdefault(origin, {})
        bucket[kind] = bucket.get(kind, 0) + 1
    for origin, counts in marks.items():
        target = by_seq.get(origin)
        if target is None:
            continue
        target["trace_marks"] = counts
        if counts.get("retry"):
            target["retry_count"] = counts["retry"]


def attach_trace_origins(events, origin_loader=None) -> None:
    if not events:
        return
    by_seq = {}
    for e in events:
        if not isinstance(e, dict) or e.get("seq") is None:
            continue
        try:
            by_seq[int(e["seq"])] = e
        except (TypeError, ValueError):
            continue
    traces = [e for e in by_seq.values() if is_system_trace_event(e)]
    if not traces:
        return
    _mark_trace_rows(traces)
    resolved, receipt_kinds = _resolve_origins(traces, {}, origin_loader)
    for e in traces:
        kind = receipt_kinds.get(id(e))
        if kind:
            e["receipt_kind"] = kind
    _aggregate_trace_marks(traces, resolved, by_seq)


def attach_trace_origins_for(db, db_lock, events, reader=None) -> None:
    attach_trace_origins(
        events, origin_loader=trace_origin_resolver(db, db_lock, reader=reader))


def is_dedup_leftover_event(e) -> bool:
    return isinstance(e, dict) and str(e.get("status") or "") in DEDUP_LEFTOVER_STATUSES


def extract_failed_node(nodes, statuses=None):
    for i, node in enumerate(nodes or []):
        if statuses is not None:
            status = statuses[i] if i < len(statuses) else None
        else:
            status = node.get("node_status")
        if status != STATUS_FAILED:
            continue
        failed_node = node.get("failed_node") or node.get("id", "") or node.get("tag", "")
        failed_node_name = node.get("failed_node_name") or node.get("name") or failed_node
        return failed_node, failed_node_name
    return "", ""


def compute_node_statuses(nodes, issue_events, current_stage,
                          repo_key="", issue_id=""):
    nodes = [dict(n) for n in nodes]
    is_done = current_stage in DONE_STAGES

    takeover_agent = ""
    if repo_key and issue_id:
        try:
            from src.domains.runtime.engine.takeover import active_takeover_for
            _tko = active_takeover_for(repo_key, issue_id, readonly=True)
            if _tko:
                takeover_agent = str(_tko.get("agent_type") or "")
        except Exception as e:
            log.warning(f"compute_node_statuses: takeover lookup failed: {e}")

    events_by_agent = {}
    for e in sorted(issue_events, key=lambda x: x.get("seq") or 0):
        at = e.get("agent_type", "")
        if (at and str(e.get("status") or "") != "skipped_takeover"
                and not is_dedup_leftover_event(e)
                and not is_system_trace_event(e)):
            events_by_agent[at] = e

    statuses = []
    for n in nodes:
        nid = n.get("id", "")
        latest_event = events_by_agent.get(nid)
        if not latest_event:
            _tag = str(n.get("tag") or "").strip()
            if _tag and _tag != nid:
                latest_event = events_by_agent.get(_tag)

        if latest_event:
            evt_status = latest_event.get("status", "pending")
            status = EVENT_STATUS_MAP.get(evt_status, STATUS_PENDING)

            if is_done and status == STATUS_CANCELLED:
                status = STATUS_COMPLETED
        else:
            if is_done:
                status = STATUS_SKIPPED
            else:
                status = STATUS_PENDING

        if takeover_agent and nid == takeover_agent:
            status = STATUS_RUNNING
            n["takeover"] = True

        n["node_status"] = status
        n["latest_event"] = latest_event
        if status == STATUS_FAILED:
            _fn = (latest_event or {}).get("failed_node") or nid
            n["failed_node"] = _fn
            n["failed_node_name"] = n.get("name") or _fn
        else:
            n["failed_node"] = ""
            n["failed_node_name"] = ""
        statuses.append(status)

    return nodes, statuses



STALL_STATE_RUNNING = "running"
STALL_STATE_COMPLETED = "completed"
STALL_STATE_PAUSED = "paused"
STALL_STATE_GRACE = "grace"
STALL_STATE_STALLED = "stalled"
STALL_STATE_UNKNOWN = "unknown"

from src.api.a2a_dispatch_idempotency import (
    CLOSED_ISSUE_STATES as TERMINAL_ISSUE_STATES,
    is_issue_closed_state,
)


def is_issue_terminal(*, stage="", task_status="", issue_state="") -> bool:
    if is_issue_closed_state(issue_state):
        return True
    return (str(stage or "").strip() in TERMINAL_ISSUE_STAGES
            or str(task_status or "").strip() in TERMINAL_TASK_STATUSES)


def resolve_stall_verdict(verdict, *, terminal=False):
    if not isinstance(verdict, dict) or not terminal:
        return verdict
    verdict["stalled"] = False
    if str(verdict.get("stall_state") or "") == STALL_STATE_STALLED:
        verdict["stall_state"] = STALL_STATE_COMPLETED
    return verdict


def _pipeline_segments(issue_events):
    typed = [e for e in issue_events if str(e.get("event_type") or "").strip()]
    if typed:
        return [e for e in typed
                if str(e.get("event_type") or "").strip() in PIPELINE_SEGMENT_EVENT_TYPES]
    return list(issue_events)


def _parse_stall_ts(value):
    if not value:
        return None
    try:
        from src.api.patrol import _parse_dt
        return _parse_dt(str(value))
    except Exception:
        return None


def compute_stall_state(issue_events, stage, task_status="", confirm_minutes=None,
                        issue_state=""):
    stage = (stage or "").strip()
    task_status = (task_status or "").strip()
    out = {"stall_state": STALL_STATE_UNKNOWN, "stalled": False, "stalled_minutes": 0}
    events = [e for e in (issue_events or []) if isinstance(e, dict)]
    if task_status in PAUSED_ISSUE_STATUSES:
        out["stall_state"] = STALL_STATE_PAUSED
        return out
    if not events:
        return out
    events.sort(key=lambda e: e.get("seq") or 0)
    segments = _pipeline_segments(events)
    if not segments:
        return out
    last = segments[-1]
    last_status = str(last.get("status") or "").strip()
    if last_status in ("running", "dispatched", "queued", "pending"):
        out["stall_state"] = STALL_STATE_RUNNING
        return out
    terminal = is_issue_terminal(
        stage=stage, task_status=task_status, issue_state=issue_state)
    if last_status != "completed":
        out["stall_state"] = (STALL_STATE_COMPLETED if terminal
                              else STALL_STATE_UNKNOWN)
        return out
    ts = _parse_stall_ts(last.get("completed_at") or "")
    if ts is None:
        if terminal:
            out["stall_state"] = STALL_STATE_COMPLETED
        return out
    minutes = max(0, int((datetime.now(timezone.utc) - ts).total_seconds() // 60))
    if confirm_minutes is None:
        try:
            from src.api.patrol import patrol_runtime_config
            confirm_minutes = patrol_runtime_config().get(
                "confirm_minutes", DEFAULT_CONFIRM_MINUTES)
        except Exception:
            confirm_minutes = DEFAULT_CONFIRM_MINUTES
    try:
        confirm_minutes = int(confirm_minutes)
    except (TypeError, ValueError):
        confirm_minutes = DEFAULT_CONFIRM_MINUTES
    out["stalled_minutes"] = minutes
    if terminal:
        out["stall_state"] = STALL_STATE_COMPLETED
        return out
    if minutes >= max(confirm_minutes, 0):
        out["stall_state"] = STALL_STATE_STALLED
        out["stalled"] = True
    else:
        out["stall_state"] = STALL_STATE_GRACE
    return out


def attach_stall_state(target, issue_events, stage, task_status="", confirm_minutes=None,
                       issue_state=""):
    if not isinstance(target, dict):
        return target
    target.update(compute_stall_state(issue_events, stage, task_status, confirm_minutes,
                                      issue_state=issue_state))
    return target



REVIEW_STATUS_PENDING_REVIEW = "pending_review"
REVIEW_STATUS_COMPLETED = "completed"
REVIEW_STATUS_CANCELLED = "cancelled"
REVIEW_STATUS_AWAITING_INPUT = "awaiting_input"
REVIEW_STATUS_IN_PROGRESS = "in_progress"
REVIEW_STATUS_BLOCKED = "blocked"
REVIEW_STATUS_UNKNOWN = "unknown"

RESULT_REF_AVAILABLE = "available"
RESULT_REF_PENDING = "pending"
RESULT_REF_UNAVAILABLE = "unavailable"

_TASK_RUNNING_STATUSES = ("queued", "dispatched", "running")
_RESULT_SUMMARY_LIMIT = 240

_SENSITIVE_TOKEN_RES = (
    re.compile(r"(?:tk_|grape_|rta_|gh[pousr]_|AK|SK)[A-Za-z0-9_\-]{10,}"),
)
_UNAVAILABLE_TASK_REF = {"task_id": None, "task_status": "unavailable", "query_path": ""}
_UNAVAILABLE_RESULT_REF = {"status": RESULT_REF_UNAVAILABLE}


def derive_review_status(stage, task_status):
    stage = (stage or "").strip()
    task_status = (task_status or "").strip()
    if task_status == "pending_review":
        return REVIEW_STATUS_PENDING_REVIEW
    if task_status == "cancelled":
        return REVIEW_STATUS_CANCELLED
    if task_status == "blocked":
        return REVIEW_STATUS_BLOCKED
    if task_status == "completed" or stage == "done":
        return REVIEW_STATUS_COMPLETED
    if task_status == "awaiting_input":
        return REVIEW_STATUS_AWAITING_INPUT
    if task_status in ("active", "processing") or stage:
        return REVIEW_STATUS_IN_PROGRESS
    return REVIEW_STATUS_UNKNOWN


def redact_sensitive(text):
    if not text:
        return ""
    out = str(text)
    for rx in _SENSITIVE_TOKEN_RES:
        out = rx.sub(lambda m: m.group(0)[:3] + "[REDACTED]", out)
    return out


def extract_result_summary(result_text, limit=_RESULT_SUMMARY_LIMIT):
    if not result_text:
        return ""
    raw = str(result_text).strip()
    if not raw:
        return ""
    degrade_prefix = ""
    if raw.startswith("[degraded]"):
        head, _sep, rest = raw.partition("\n")
        degrade_prefix = head.strip()
        raw = rest.strip()
    if not raw:
        picked = degrade_prefix
    else:
        picked = raw
        try:
            obj = _json.loads(raw)
            if isinstance(obj, dict):
                for k in ("conclusion", "issue_summary", "result_text"):
                    v = obj.get(k)
                    if isinstance(v, str) and v.strip():
                        picked = v.strip()
                        break
        except Exception:
            pass
    picked = redact_sensitive(picked)
    picked = re.sub(r"\s+", " ", picked).strip()
    if degrade_prefix and degrade_prefix not in picked:
        picked = f"{degrade_prefix} {picked}".strip()
    if len(picked) > limit:
        picked = picked[:limit] + "..."
    return picked


def build_task_ref(task_id, task_status, exit_code=None, errors=None, result_text=""):
    from src.domains.runtime.public import terminal_fields
    ref = {
        "task_id": task_id,
        "task_status": task_status or "",
        "query_path": f"/api/runtime/tasks/{task_id}/status",
    }
    ref.update(terminal_fields(status=task_status, exit_code=exit_code,
                               errors=errors, result=result_text))
    return ref


def build_result_ref(task_status, result_text, exit_code=None, errors=None):
    from src.domains.runtime.public import terminal_fields
    terms = terminal_fields(status=task_status, exit_code=exit_code,
                            errors=errors, result=result_text)
    if (task_status or "") in _TASK_RUNNING_STATUSES:
        return {"status": RESULT_REF_PENDING, **terms}
    summary = extract_result_summary(result_text)
    if not summary:
        return {**dict(_UNAVAILABLE_RESULT_REF), **terms}
    return {"status": RESULT_REF_AVAILABLE, "summary": summary, **terms}


def load_issue_business_status(repo_keys, number):
    stage, task_status = "", ""
    if not repo_keys:
        return stage, task_status
    from src.domains.runtime import public as _rt_public
    try:
        stage, task_status = _rt_public.issue_business_stage_status_any(repo_keys, str(number))
        if not stage:
            stage = _rt_public.issue_state_stage_any(repo_keys, f"#{number}") or ""
    except Exception as exc:
        log.debug(f"load_issue_business_status: business status unavailable: {exc}")
    return stage, task_status


def load_segment_task_refs(repo_keys, seqs=None):
    out = {}
    if not repo_keys:
        return out
    if seqs is not None and not any(seqs):
        return out
    from src.domains.runtime import public as _rt_public
    try:
        rows = _rt_public.segment_task_rows_any(repo_keys, seqs)
    except Exception as exc:
        log.debug(f"load_segment_task_refs: task refs unavailable: {exc}")
        return out
    for tid, seq, st, rt, exit_code, errors in rows:
        try:
            seq_i = int(seq)
        except (TypeError, ValueError):
            continue
        out[seq_i] = (
            build_task_ref(tid, st, exit_code=exit_code, errors=errors, result_text=rt),
            build_result_ref(st, rt, exit_code=exit_code, errors=errors),
        )
    return out


def _pipeline_segment_seqs(pipeline):
    seqs = []
    for seg in (pipeline.get("segments") or []) if isinstance(pipeline, dict) else []:
        if isinstance(seg, dict) and seg.get("seq"):
            seqs.append(seg.get("seq"))
    return seqs


_DELIVERY_AGENTS = ("coding", "sre")
_DELIVERY_PATTERNS = (
    re.compile(r"\b(?:pulls?|merge_requests?)/\d+\b", re.I),
    re.compile(r"\b(?:pull\s*request|merge\s*request|pr|mr)\s*[#:]?\s*\d+\b", re.I),
    re.compile(r"\bcommit(?:_sha)?\s*[:=#]?\s*[0-9a-f]{7,40}\b", re.I),
    re.compile(r"\b(?:sha|revision)\s*[:=#]?\s*[0-9a-f]{7,40}\b", re.I),
)

_BRANCH_CONTEXT_RE = re.compile(
    r"\bbranch\s*[:=]\s*(?P<value>[A-Za-z0-9._/-]{2,})", re.I)
_BRANCH_CONTEXT_CN_RE = re.compile(
    r"分支\s*[:：]?\s*(?P<value>[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)")
_NEGATIVE_BRANCH_HEADS = frozenset(
    {"none", "null", "nil", "na", "n/a", "no", "not", "tbd", "unknown",
     "rejected", "aborted", "failed", "missing", "absent", "unset", "deleted"})
_BRANCH_TOKEN_RE = re.compile(
    r"(?<![\w/.@-])(?:feature|feat|fix|hotfix|release|chore)/"
    r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*(?![\w/.-])",
    re.I)
_FILE_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")


def _is_negative_branch(value) -> bool:
    text = str(value or "").strip().lower()
    if not text:
        return True
    tokens = re.split(r"[-_/\s]+", text)
    tokens = [t for t in tokens if t]
    if not tokens:
        return True
    head = tokens[0]
    return text in _NEGATIVE_BRANCH_HEADS or head in _NEGATIVE_BRANCH_HEADS


def _has_branch_evidence(text: str) -> bool:
    context_negative = False
    for pattern in (_BRANCH_CONTEXT_RE, _BRANCH_CONTEXT_CN_RE):
        for match in pattern.finditer(text):
            if not _is_negative_branch(match.group("value")):
                return True
            context_negative = True
    if context_negative:
        return False
    for match in _BRANCH_TOKEN_RE.finditer(text):
        if not _FILE_EXT_RE.search(match.group(0)):
            return True
    return False


def _delivery_text_of(value) -> str:
    from src.domains.runtime.public import terminal_text_of
    return terminal_text_of(value)


_NON_DELIVERY_SEGMENT_STATUSES = frozenset({"skipped", "cancelled", "canceled"})


def _pipeline_has_delivery(pipeline) -> bool:
    for seg in (pipeline.get("segments") or []) if isinstance(pipeline, dict) else []:
        if not isinstance(seg, dict):
            continue
        if str(seg.get("agent") or "").lower() not in _DELIVERY_AGENTS:
            continue
        if str(seg.get("status") or "").strip().lower() in _NON_DELIVERY_SEGMENT_STATUSES:
            continue
        out = seg.get("output") or {}
        if not isinstance(out, dict):
            continue
        parts = [_delivery_text_of(out.get(k)) for k in
                 ("artifacts", "actions", "conclusion", "issue_summary", "next_step")]
        text = " ".join(p for p in parts if p)
        if any(pat.search(text) for pat in _DELIVERY_PATTERNS):
            return True
        if _has_branch_evidence(text):
            return True
    return False


def _pipeline_has_delivery_stage(pipeline) -> bool:
    return any(
        str(seg.get("agent") or "").lower() in _DELIVERY_AGENTS
        and str(seg.get("status") or "").strip().lower()
        not in _NON_DELIVERY_SEGMENT_STATUSES
        for seg in (pipeline.get("segments") or [])
        if isinstance(seg, dict))


def attach_completion_mismatch(pipeline, stage, task_status, issue_state=""):
    if not isinstance(pipeline, dict):
        return pipeline
    from src.domains.runtime.public import completion_mismatch
    review = pipeline.get("review_status") or derive_review_status(stage, task_status)
    terminal = is_issue_terminal(
        stage=stage, task_status=task_status, issue_state=issue_state)
    verdict = completion_mismatch(
        pipeline_status=pipeline.get("status") or "",
        review_status=review,
        has_delivery=_pipeline_has_delivery(pipeline),
        delivery_stage_present=_pipeline_has_delivery_stage(pipeline),
        suppressed=review in (
            REVIEW_STATUS_PENDING_REVIEW,
            REVIEW_STATUS_CANCELLED,
            REVIEW_STATUS_AWAITING_INPUT,
        ),
        terminal=terminal,
    )
    pipeline["mismatch"] = bool(verdict["mismatch"])
    pipeline["mismatch_reasons"] = list(verdict["mismatch_reasons"])
    return pipeline


def attach_seq_domain_mismatch(pipeline, latest_event=None):
    if not isinstance(pipeline, dict):
        return pipeline
    sources = pipeline.get("seq_sources")
    if sources is None:
        _src = pipeline.get("seq_source")
        sources = [_src] if _src else []
    sources = {str(s) for s in sources if s}
    latest_source = str((latest_event or {}).get("seq_source") or "live")
    reasons = []
    live_present = pipeline.get("live_latest_seq") is not None
    if live_present and "live" not in sources:
        if "archive" in sources and latest_source == "live":
            reasons.append("archive_read_domain_excludes_live_events")
        else:
            reasons.append("read_domain_excludes_live_events")
    pipeline["seq_domain_mismatch"] = bool(reasons)
    pipeline["seq_domain_mismatch_reasons"] = reasons
    return pipeline


def enrich_pipeline_business_status(pipeline, stage, task_status, task_refs=None,
                                    issue_state=""):
    if not isinstance(pipeline, dict):
        return pipeline
    pipeline["issue_stage"] = (stage or "").strip()
    pipeline["issue_task_status"] = (task_status or "").strip()
    pipeline["review_status"] = derive_review_status(stage, task_status)
    refs = task_refs if task_refs is not None else {}
    for seg in pipeline.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        out = seg.get("output")
        if not isinstance(out, dict):
            out = {}
            seg["output"] = out
        try:
            seq_i = int(seg.get("seq") or 0)
        except (TypeError, ValueError):
            seq_i = 0
        pair = refs.get(seq_i)
        if pair:
            out["task_ref"] = pair[0]
            out["result_ref"] = pair[1]
            if pair[0].get("stalled") and not seg.get("stalled"):
                seg["stalled"] = True
                out["stalled"] = True
        else:
            out["task_ref"] = dict(_UNAVAILABLE_TASK_REF)
            if not isinstance(out.get("result_ref"), dict):
                out["result_ref"] = dict(_UNAVAILABLE_RESULT_REF)
    attach_stall_state(pipeline, pipeline.get("segments") or [], stage, task_status,
                       issue_state=issue_state)
    attach_completion_mismatch(pipeline, stage, task_status, issue_state=issue_state)
    return pipeline





def extract_blocked_reason(errors) -> dict:
    from src.domains.runtime.public import blocked_error_codes
    try:
        errs = _json.loads(errors) if isinstance(errors, str) else errors
    except Exception:
        return {}
    if not isinstance(errs, list):
        return {}
    for entry in errs:
        if not isinstance(entry, dict):
            continue
        reason = entry.get("blocked_reason")
        if isinstance(reason, dict) and reason:
            return reason
        if str(entry.get("error_code") or "") in blocked_error_codes():
            return {"kind": entry.get("error_code"), "message": entry.get("message") or ""}
    return {}


def load_pipeline_observability(repo_keys, events, terminal=False):
    out = {"available": False, "blocked": False, "blocked_reason": {},
           "stalled": False, "progress": {}}
    if not repo_keys or not events:
        return out
    seqs = [e.get("seq") for e in (events or []) if isinstance(e, dict) and e.get("seq")]
    if not seqs:
        return out
    from src.domains.runtime import public as _rt_public
    try:
        rows = _rt_public.latest_task_progress_rows_any(repo_keys, seqs)
    except Exception as exc:
        log.debug(f"load_pipeline_observability: task rows unavailable: {exc}")
        return out
    latest = {}
    for tid, seq, st, errors, started_at, completed_at, runtime_id in rows or []:
        latest[seq] = {"id": tid, "status": st, "errors": errors,
                       "started_at": started_at, "runtime_id": runtime_id}
    if not latest:
        return out
    last_seq = max(latest)
    task = latest[last_seq]
    task["event_seq"] = last_seq
    reason = extract_blocked_reason(task.get("errors"))
    if reason:
        out["blocked"] = True
        out["blocked_reason"] = reason
    try:
        from src.domains.runtime.public import (
            stall_compute_progress_snapshot as compute_progress_snapshot,
            stall_evaluate as evaluate_stall,
            stall_effective_threshold as effective_threshold,
            stall_threshold_sec, stall_observe_enabled,
        )
        snapshot = {}
        if stall_observe_enabled():
            messages = _rt_public.latest_task_messages(task.get("id") or "")
            snapshot = compute_progress_snapshot(
                task, messages, _rt_public.runtime_snapshot(task.get("runtime_id")))
            threshold, _src = stall_threshold_sec({
                "id": task.get("id"), "repo_key": (repo_keys[0] if repo_keys else ""),
                "skill": ""})
            stall = evaluate_stall(snapshot, threshold_sec=effective_threshold(snapshot, threshold))
            stall = resolve_stall_verdict(stall, terminal=terminal)
            out["stalled"] = bool(stall.get("stalled"))
            out["progress"] = snapshot
            out["stall"] = stall
    except Exception as exc:
        log.debug(f"load_pipeline_observability: progress snapshot unavailable: {exc}")
    out["available"] = True
    return out


def attach_observability(target, repo_keys, events, issue_state="", stage="",
                         task_status=""):
    if not isinstance(target, dict):
        return target
    terminal = is_issue_terminal(
        stage=stage, task_status=task_status, issue_state=issue_state)
    obs = load_pipeline_observability(repo_keys, events, terminal=terminal)
    target["observability"] = obs
    if obs.get("blocked"):
        holders = [target]
        _pipeline = target.get("pipeline")
        if isinstance(_pipeline, dict):
            holders.append(_pipeline)
        for holder in holders:
            if holder.get("review_status") in (None, "", REVIEW_STATUS_IN_PROGRESS,
                                               REVIEW_STATUS_UNKNOWN):
                holder["review_status"] = REVIEW_STATUS_BLOCKED
    return target


_SUMMARY_PROGRESS_LIMIT = _RESULT_SUMMARY_LIMIT
_SUMMARY_FIELD_GROUPS = ("events", "segments")
_EVENT_VIEW_FIELDS = frozenset({
    "seq", "issue_id", "event_type", "agent_type", "title", "actor", "summary",
    "status", "created_at", "runtime", "skill", "completed_at", "started_at",
    "result", "exit_code", "duration", "failed_node", "failure_info",
    "finish_reason", "terminal", "stalled", "cascade", "result_kind",
    "is_agent_conclusion", "seq_source", "task_status", "status_source",
    "status_updated_at", "status_conflict", "files", "guard_impact",
    "payload_omitted", "output", "logs", "output_truncated", "logs_truncated",
    "is_trace", "trace_kind", "receipt_kind", "origin_event_seq", "trace_marks",
    "retry_count", "conclusion",
})
_SEGMENT_VIEW_FIELDS = frozenset({
    "seq", "agent", "event_type", "status", "created_at", "completed_at",
    "runtime", "skill", "output", "logs", "finish_reason", "terminal",
    "stalled", "cascade", "result_kind", "is_agent_conclusion", "seq_source",
    "failed_node", "summary", "conclusion", "failure_info", "task_ref",
    "result_ref",
})
_OUTPUT_VIEW_FIELDS = frozenset({
    "conclusion", "next_step", "actions", "artifacts", "issue_summary",
    "task_ref", "result_ref", "failure_info", "progress", "finish_reason",
    "terminal", "stalled", "test_evidence",
})
_FAILURE_INFO_VIEW_FIELDS = frozenset({
    "error_code", "error_type", "phase", "phase_label", "message", "runtime",
    "agent", "error_kind", "error_source", "upstream_error_type", "cause",
    "progress", "finish_reason", "stalled", "failure_category",
    "failure_layer", "request_id", "failed_at", "recovery", "reason",
    "termination_signal", "termination_source", "gateway_name", "session_id",
    "resume_outcome", "root_cause", "disconnect_reason", "recoverable",
    "repo_state_fault", "module", "port", "first_frame", "error_class",
    "retryable", "suggested_action", "action_label", "exit_code", "sandbox_id",
    "upstream_message", "task_complete_calls", "last_agent_message",
    "manual_redispatch_required", "compensation_attempted",
    "compensation_exhausted", "suggested_command", "worker_context",
    "worktree_archive", "started_at", "completed_at", "elapsed_sec",
    "timeout_sec",
})
_TASK_REF_VIEW_FIELDS = frozenset({
    "task_id", "task_status", "query_path", "finish_reason", "terminal",
    "stalled",
})
_RESULT_REF_VIEW_FIELDS = frozenset({
    "status", "summary", "finish_reason", "terminal", "stalled",
})
_CASCADE_VIEW_FIELDS = frozenset({
    "system_cascade", "report_missing", "cascade_reason",
    "cascade_triggered_by", "cascade_task_status", "cascade_prev_event_status",
    "cascade_label", "result_kind", "is_agent_conclusion",
})


class IssueViewFieldError(ValueError):
    def __init__(self, invalid, allowed):
        self.invalid = list(invalid)
        self.allowed = sorted(allowed)
        super().__init__(
            "invalid fields: " + ", ".join(self.invalid)
            + " (use events.<field> or segments.<field>; e.g. "
              "events.seq,events.status,segments.output.conclusion)")


def _selector_valid(group, path):
    allowed = _EVENT_VIEW_FIELDS if group == "events" else _SEGMENT_VIEW_FIELDS
    parts = path.split(".")
    root = parts[0]
    if root not in allowed:
        return False
    if len(parts) == 1:
        return True
    rest = parts[1:]
    if root == "failure_info":
        return len(rest) == 1 and rest[0] in _FAILURE_INFO_VIEW_FIELDS
    if root == "output":
        if rest[0] not in _OUTPUT_VIEW_FIELDS:
            return False
        if len(rest) == 1:
            return True
        sub = rest[0]
        if len(rest) != 2:
            return False
        if sub == "failure_info":
            return rest[1] in _FAILURE_INFO_VIEW_FIELDS
        if sub == "task_ref":
            return rest[1] in _TASK_REF_VIEW_FIELDS
        if sub == "result_ref":
            return rest[1] in _RESULT_REF_VIEW_FIELDS
        return False
    if root == "cascade":
        return len(rest) == 1 and rest[0] in _CASCADE_VIEW_FIELDS
    if root == "trace_marks":
        return len(rest) == 1
    return False


def parse_issue_view_fields(raw_fields):
    text = str(raw_fields or "").strip()
    if not text:
        return None
    groups = {}
    invalid = []
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        if token in _SUMMARY_FIELD_GROUPS:
            groups[token] = ["*"]
            continue
        if "." not in token:
            invalid.append(token)
            continue
        group, path = token.split(".", 1)
        if group not in _SUMMARY_FIELD_GROUPS or not path or not _selector_valid(group, path):
            invalid.append(token)
            continue
        if "*" not in groups.get(group, []):
            groups.setdefault(group, []).append(path)
    if invalid:
        allowed = [f"events.{f}" for f in _EVENT_VIEW_FIELDS]
        allowed += [f"segments.{f}" for f in _SEGMENT_VIEW_FIELDS]
        raise IssueViewFieldError(invalid, allowed)
    return groups or None


def _clone_value(value):
    if isinstance(value, dict):
        return {k: _clone_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_value(v) for v in value]
    return value


def _project_by_paths(source, paths):
    if not isinstance(source, dict):
        return source
    out = {}
    for path in paths:
        if path == "*":
            return _clone_value(source)
        parts = path.split(".")
        current = source
        found = True
        for part in parts:
            if not isinstance(current, dict) or part not in current:
                found = False
                break
            current = current[part]
        if not found:
            continue
        target = out
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = _clone_value(current)
    return out


def _clip_progress_value(value):
    if isinstance(value, str):
        if len(value) <= _SUMMARY_PROGRESS_LIMIT:
            return value
        return value[:_SUMMARY_PROGRESS_LIMIT] + "..."
    if isinstance(value, dict):
        return {k: _clip_progress_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip_progress_value(v) for v in value]
    return value


def _trim_progress_tree(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key == "progress":
                out[key] = _clip_progress_value(item)
            else:
                out[key] = _trim_progress_tree(item)
        return out
    if isinstance(value, list):
        return [_trim_progress_tree(item) for item in value]
    return value


def _event_conclusion(event):
    value = event.get("conclusion")
    if isinstance(value, str) and value.strip():
        return extract_result_summary(value)
    output = event.get("output")
    if isinstance(output, dict):
        for key in ("conclusion", "issue_summary"):
            value = output.get(key)
            if isinstance(value, str) and value.strip():
                return extract_result_summary(value)
    result = event.get("result")
    if result:
        conclusion = extract_result_summary(str(result))
        if conclusion:
            return conclusion
    summary = event.get("summary") or event.get("title") or ""
    if isinstance(summary, str) and summary.strip():
        return extract_result_summary(summary)
    return ""


def _summary_event(event):
    if not isinstance(event, dict):
        return event
    out = {
        "seq": event.get("seq"),
        "event_type": event.get("event_type"),
        "status": event.get("status"),
        "conclusion": _event_conclusion(event),
    }
    failure_info = event.get("failure_info")
    if isinstance(failure_info, dict) and failure_info.get("error_code") not in (None, ""):
        out["failure_info"] = {"error_code": failure_info.get("error_code")}
    return out


def _project_event(event, summary, paths):
    if not isinstance(event, dict):
        return event
    if not summary and paths is None:
        return event
    base = _summary_event(event) if summary else _clone_value(event)
    if paths is None or "*" in paths:
        return base
    return _project_by_paths(base, paths)


def _segment_conclusion(segment):
    output = segment.get("output")
    if isinstance(output, dict):
        for key in ("conclusion", "issue_summary"):
            value = output.get(key)
            if isinstance(value, str) and value.strip():
                return extract_result_summary(value)
    for key in ("summary", "conclusion"):
        value = segment.get(key)
        if isinstance(value, str) and value.strip():
            return extract_result_summary(value)
    return ""


def _summary_segment(segment):
    if not isinstance(segment, dict):
        return segment
    out = {}
    for key in ("seq", "agent", "event_type", "status", "seq_source",
                "finish_reason", "terminal", "stalled"):
        if key in segment:
            out[key] = segment[key]
    output = segment.get("output") if isinstance(segment.get("output"), dict) else {}
    conclusion = _segment_conclusion(segment)
    summary_text = ""
    raw_summary = output.get("issue_summary")
    if isinstance(raw_summary, str) and raw_summary.strip():
        summary_text = extract_result_summary(raw_summary)
    projected_output = {"conclusion": conclusion}
    if summary_text and summary_text != conclusion:
        projected_output["issue_summary"] = summary_text
    task_ref = output.get("task_ref")
    if isinstance(task_ref, dict):
        projected_output["task_ref"] = _clone_value(task_ref)
    result_ref = output.get("result_ref")
    if isinstance(result_ref, dict):
        projected_output["result_ref"] = _clone_value(result_ref)
    failure_info = output.get("failure_info")
    if isinstance(failure_info, dict) and failure_info.get("error_code") not in (None, ""):
        projected_output["failure_info"] = {"error_code": failure_info.get("error_code")}
    out["output"] = projected_output
    return out


def _project_segment(segment, summary, paths):
    if not isinstance(segment, dict):
        return segment
    if not summary and paths is None:
        return segment
    base = _summary_segment(segment) if summary else _clone_value(segment)
    if paths is None or "*" in paths:
        return base
    return _project_by_paths(base, paths)


def _project_pipeline(pipeline, summary, event_paths, segment_paths):
    if not isinstance(pipeline, dict):
        return pipeline
    out = dict(pipeline)
    segments = out.get("segments")
    if isinstance(segments, list) and (summary or segment_paths is not None):
        out["segments"] = [_project_segment(seg, summary, segment_paths) for seg in segments]
    if isinstance(out.get("events"), list) and (summary or event_paths is not None):
        out["events"] = [_project_event(ev, summary, event_paths) for ev in out["events"]]
    if isinstance(out.get("latest_event"), dict) and (summary or event_paths is not None):
        out["latest_event"] = _project_event(out["latest_event"], summary, event_paths)
    if summary and isinstance(out.get("observability"), dict):
        out["observability"] = _trim_progress_tree(out["observability"])
    return out


def project_issue_view(payload, summary=False, fields=None):
    if not isinstance(payload, dict):
        return payload
    event_paths = fields.get("events") if isinstance(fields, dict) else None
    segment_paths = fields.get("segments") if isinstance(fields, dict) else None
    active_events = bool(summary) or event_paths is not None
    active_segments = bool(summary) or segment_paths is not None
    if not active_events and not active_segments:
        return payload
    out = dict(payload)
    if isinstance(out.get("pipeline"), dict):
        out["pipeline"] = _project_pipeline(
            out["pipeline"], summary, event_paths, segment_paths)
    if isinstance(out.get("segments"), list) and active_segments:
        out = _project_pipeline(out, summary, event_paths, segment_paths)
    if isinstance(out.get("events"), list) and active_events:
        projected_events = [_project_event(ev, summary, event_paths) for ev in out["events"]]
        out["events"] = projected_events
    else:
        projected_events = out.get("events") if isinstance(out.get("events"), list) else []
    if isinstance(out.get("latest_event"), dict) and active_events:
        out["latest_event"] = _project_event(out["latest_event"], summary, event_paths)
    if isinstance(out.get("nodes"), list) and active_events:
        by_seq = {}
        for ev in projected_events:
            if isinstance(ev, dict) and ev.get("seq") is not None:
                by_seq[ev.get("seq")] = ev
        projected_nodes = []
        for node in out["nodes"]:
            if not isinstance(node, dict):
                projected_nodes.append(node)
                continue
            node_copy = dict(node)
            latest = node_copy.get("latest_event")
            if isinstance(latest, dict):
                seq = latest.get("seq")
                node_copy["latest_event"] = (
                    by_seq.get(seq) if seq in by_seq
                    else _project_event(latest, summary, event_paths))
            projected_nodes.append(node_copy)
        out["nodes"] = projected_nodes
    if summary and isinstance(out.get("observability"), dict):
        out["observability"] = _trim_progress_tree(out["observability"])
    return out
