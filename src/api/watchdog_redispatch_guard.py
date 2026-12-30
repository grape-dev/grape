from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS
from src.kernel.issue_ident import is_native_issue_ident, normalize_issue_ident
from src.domains.runtime.engine.provider_check import MANAGED_RUNTIME_TYPES
from src.api.pipeline_constants import (
    PAUSED_ISSUE_STATUSES,
    QA_INFRA_ERROR_RETRY_REASON,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    TERMINAL_ISSUE_STAGES,
    TERMINAL_TASK_STATUSES,
)

PIPELINE_TERMINAL_REASON = "watchdog_redispatch_terminal"
DELIVERY_TERMINAL_REASON = "watchdog_redispatch_delivered"
REDISPATCH_LIMIT_REASON = "watchdog_redispatch_limit"
CONTEXT_EMPTY_REASON = "redispatch_context_empty"

EXTERNAL_BLOCK_MARKERS = ("external-block", "external_block", "externalblock")

REDISPATCH_MARKERS = ("redispatch", "redispatch_of", "redispatch_mode", "_reissue",
                      "watchdog_redispatch")
REDISPATCH_CONTEXT_MARKERS = ("compensated_by=patrol", "watchdog_redispatch")

WATCHDOG_REDISPATCH_MODES = ("watchdog", "auto_redispatch", "patrol")
WATCHDOG_MARKER_KEYS = ("watchdog_redispatch", "_reissue")

DEFAULT_REDISPATCH_LIMIT = int(os.environ.get("WATCHDOG_REDISPATCH_LIMIT", "3"))
DEFAULT_REDISPATCH_WINDOW_SECONDS = int(
    os.environ.get("WATCHDOG_REDISPATCH_WINDOW_SECONDS", "1800"))


_REDISPATCH_PAYLOAD_QUERY_LIMIT = 50

_TERMINAL_STATUSES = set(TERMINAL_TASK_STATUSES) | set(PAUSED_ISSUE_STATUSES)
_TERMINAL_STAGES = set(TERMINAL_ISSUE_STAGES) | set(PAUSED_ISSUE_STATUSES)


def _norm_marker(raw) -> str:
    return str(raw or "").strip().lower().replace("_", "-")


def _marker_hit(value) -> bool:
    norm = _norm_marker(value)
    return bool(norm) and norm in {_norm_marker(m) for m in EXTERNAL_BLOCK_MARKERS}


def _labels_external_block(labels) -> str:
    if not labels:
        return ""
    from src.api.a2a_terminal_guard import normalize_labels
    for item in normalize_labels(labels):
        if _marker_hit(item):
            return item
    return ""


def detect_external_block(payload=None, carried_context=None, labels=()) -> dict:
    label = _labels_external_block(labels)
    if label:
        return {"hit": True, "source": "issue.label", "marker": label}
    for container, source in ((payload, "payload"), (carried_context, "carried_context")):
        if not isinstance(container, dict):
            continue
        for key in ("external_block", "external-block", "blocked_by_external",
                    "external_status", "external_blocked"):
            if key not in container:
                continue
            raw = container.get(key)
            if raw is True:
                return {"hit": True, "source": f"{source}.{key}", "marker": "true"}
            if _marker_hit(raw) or str(raw or "").strip().lower() in (
                    "1", "true", "yes", "on", "blocked", "external-block"):
                return {"hit": True, "source": f"{source}.{key}",
                        "marker": str(raw).strip()}
    return {"hit": False, "source": "", "marker": ""}


def is_redispatch_payload(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    for key in REDISPATCH_MARKERS:
        if payload.get(key):
            return True
    compensated_by = str(payload.get("compensated_by") or "").lower()
    if "patrol" in compensated_by or "watchdog" in compensated_by:
        return True
    context = str(payload.get("context") or "").lower()
    return any(marker in context for marker in REDISPATCH_CONTEXT_MARKERS)


def is_watchdog_redispatch_payload(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    mode = _norm_marker(payload.get("redispatch_mode"))
    if mode:
        return mode in {_norm_marker(m) for m in WATCHDOG_REDISPATCH_MODES}
    if any(payload.get(key) for key in WATCHDOG_MARKER_KEYS):
        return True
    compensated_by = str(payload.get("compensated_by") or "").lower()
    if "patrol" in compensated_by or "watchdog" in compensated_by:
        return True
    context = str(payload.get("context") or "").lower()
    return any(marker in context for marker in REDISPATCH_CONTEXT_MARKERS)


def _parse_ts(value):
    from src.api.a2a_dispatch_guard import _parse_ts as _shared_parse_ts
    return _shared_parse_ts(value)


def _event_issue_ref(issue_number) -> str:
    num = normalize_issue_ident(issue_number)
    return f"#{num}" if num else ""


def _resolve_scene_key(repo_key: str, issue_number):
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return None
    try:
        from src.domains.runtime.qa_gate import _issue_scene_key
        return _issue_scene_key(repo_key, num)
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] scene resolve failed "
                  f"repo={repo_key} issue=#{num}: {exc}")
        return None


def _canonical_segment_row(row) -> tuple:
    r = tuple(row or ())
    n = len(r)
    if n >= 9:
        return r
    if n == 8:
        return r[:7] + (None, r[7])
    if n == 7:
        return r[:4] + (None, r[4], r[5], None, r[6])
    if n >= 5:
        return r[:4] + (None, r[4], None, None, None)
    return r


def _query_segment_rows(repo_key: str, issue_number, scene_id=None,
                        default_scene: bool = False) -> list[tuple]:
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return []
    where = "repo_key=? AND issue_id IN (?, ?) AND event_type=?"
    params: list = [repo_key, f"#{num}", num, "a2a_event"]
    if scene_id is not None:
        if default_scene:
            where += " AND (scene_id=? OR scene_id='' OR scene_id IS NULL)"
        else:
            where += " AND scene_id=?"
        params.append(scene_id)
    _selects = (
        "seq, agent_type, status, result, structured_output, created_at, "
        "exit_code, failure_info, duration",
        "seq, agent_type, status, result, structured_output, created_at, "
        "exit_code, duration",
        "seq, agent_type, status, result, created_at, exit_code, duration",
        "seq, agent_type, status, result, created_at",
    )
    try:
        from src.domains.runtime import public as _runtime_public
        for _select in _selects:
            try:
                _rows = _runtime_public.query_events_any(
                    _select, where=where, params=tuple(params), order_by="seq ASC")
                return [_canonical_segment_row(_row) for _row in _rows]
            except Exception as _qe:
                log.debug(f"[watchdog-redispatch] segment select fallback "
                          f"({_select}): {_qe}")
        return []
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] segment query failed "
                    f"repo={repo_key} issue=#{num} scene={scene_id}: {exc}")
        return []


def load_issue_terminal_inputs(repo_key: str, issue_number) -> dict:
    status = stage = ""
    try:
        from src.api.session_store import get_issue_status
        status = (get_issue_status(repo_key, _event_issue_ref(issue_number)) or "").strip()
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] issue status read failed: {exc}")
    try:
        from src.api.session_store import get_issue_stage
        stage = str((get_issue_stage(repo_key, _event_issue_ref(issue_number)) or {})
                    .get("stage") or "").strip()
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] issue stage read failed: {exc}")
    return {"status": status, "stage": stage}


def evaluate_pipeline_terminal(status: str = "", stage: str = "",
                               segments=None, external_block: dict | None = None) -> dict:
    block = external_block if isinstance(external_block, dict) else {}
    if block.get("hit"):
        return {"terminal": True, "reason": "external_block",
                "criteria_source": block.get("source") or "external_block",
                "external_block": True, "qa_passed": False,
                "matched_marker": block.get("marker") or ""}

    rows = [r for r in (segments or []) if r]
    last = rows[-1] if rows else None
    last_agent = str(last[1] or "").strip().lower() if last is not None else ""
    last_status = str(last[2] or "").strip() if last is not None else ""
    last_verdict = "unknown"
    if last is not None and last_agent == "qa":
        last_result = last[3] if len(last) > 3 else ""
        last_structured = _payload_dict(last[4]) if len(last) > 4 and last[4] else None
        last_exit = last[6] if len(last) > 6 else None
        last_failure = _payload_dict(last[7]) if len(last) > 7 and last[7] else {}
        last_duration = last[8] if len(last) > 8 else None
        try:
            from src.domains.runtime.qa_gate import evaluate_qa_conclusion
            _eval = evaluate_qa_conclusion(
                last_status, last_result or "", structured=last_structured,
                failure_info=last_failure, exit_code=last_exit,
                duration=last_duration)
            last_verdict = _eval.get("verdict") or "unknown"
        except Exception as exc:
            log.warning(f"[watchdog-redispatch] qa conclusion classify failed "
                        f"seq={last[0]}: {exc}")
        if last_verdict == QA_VERDICT_INFRA_ERROR:
            return {"terminal": False, "reason": "",
                    "criteria_source": f"pipeline.segment.seq={last[0]}",
                    "external_block": False, "qa_passed": False,
                    "matched_marker": f"qa:{last_status}",
                    "qa_infra_error": True}

    status = str(status or "").strip()
    stage = str(stage or "").strip()
    if status in _TERMINAL_STATUSES:
        return {"terminal": True, "reason": "completed",
                "criteria_source": "issue.status", "external_block": False,
                "qa_passed": False, "matched_marker": status}
    if stage in _TERMINAL_STAGES:
        return {"terminal": True, "reason": "completed",
                "criteria_source": "issue.stage", "external_block": False,
                "qa_passed": False, "matched_marker": stage}

    if (last is not None and last_agent == "qa"
            and last_verdict in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX)):
        return {"terminal": True, "reason": "qa_passed",
                "criteria_source": f"pipeline.segment.seq={last[0]}",
                "external_block": False, "qa_passed": True,
                "matched_marker": f"qa:{last_status}"}
    return {"terminal": False, "reason": "", "criteria_source": "",
            "external_block": False, "qa_passed": False, "matched_marker": ""}



UNCONSUMED_ARTIFACT_REASON = "unconsumed_artifacts"
UNREVIEWED_HEAD_REASON = "unreviewed_new_head"
UNPROCESSED_REVIEW_REASON = "unprocessed_review"

INFRA_EVICT_CAUSE = "sandbox_evict"
_INFRA_EVICTION_ERROR_TYPES = frozenset({"sandboxevicted"})
_AMBIGUOUS_EVICTION_ERROR_TYPES = frozenset({"unknowntermination", "daemonshutdown"})
_INFRA_EVICTION_MARKS = (
    "sandbox_evict", "sandbox evict", "sandboxevicted", "sandbox evicted",
    "suspected oom", "oom-killer", "oom_reaper", "oom_killed", "oom killed",
    "out of memory", "killed by sigkill", "cause=sandbox_evict",
)
_AMBIGUOUS_EVICTION_MARKS = (
    "cause=unknown_termination", "host shutdown", "host_shutdown",
)
_LOCAL_SANDBOX_MARKS = frozenset({"", "bwrap", "local", "none", "disabled"})
# NOTE (QA F2, PR #5283): runtime_type values are a closed vocabulary shared
# with provider_check.normalize_runtime_type(); import the single source of
# truth instead of duplicating the set. `provider` / `sandbox_provider` is a
# different, open-ended vocabulary (e.g. cubesandbox, s2, 88-sandbox, ...), so
# it intentionally stays a local-mark blacklist: any unknown provider name is
# treated as cloud evidence rather than silently falling back to local.
_OOM_WORD_RE = re.compile(r"(?<![a-z])oom(?![a-z])")


def _task_sandbox_evidence(task) -> bool:
    t = task if isinstance(task, dict) else {}
    provider = str(t.get("sandbox_provider") or t.get("provider") or "").strip().lower()
    if provider not in _LOCAL_SANDBOX_MARKS:
        return True
    runtime_type = str(t.get("runtime_type") or "").strip().lower()
    if runtime_type in MANAGED_RUNTIME_TYPES:
        return True
    raw = t.get("runtime_info")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            log.debug(f"[watchdog-redispatch] runtime_info parse failed task={t.get('id')}: "
                      f"{type(e).__name__}: {e}")
            raw = {}
    return isinstance(raw, dict) and any(
        raw.get(k) for k in ("provider_id", "platform", "template_id"))


def _has_sandbox_evidence(failure_info, task=None, sandbox_record=None) -> bool:
    info = failure_info if isinstance(failure_info, dict) else {}
    sid = str(info.get("sandbox_id") or "").strip()
    if sid and sid.lower() not in ("null", "none"):
        return True
    if _task_sandbox_evidence(task):
        return True
    if callable(sandbox_record):
        try:
            return bool(sandbox_record())
        except DB_ERRORS as e:
            _tid = (task or {}).get("id") if isinstance(task, dict) else ""
            log.warning(f"[watchdog-redispatch] sandbox record evidence lookup failed "
                        f"task={_tid}: {type(e).__name__}: {e}")
            return False
    # Non-callable truthy values are a caller mistake, not evidence (QA F3).
    return False


def classify_infra_failure(failure_info=None, exit_code=None, result="",
                           task=None, sandbox_record=None) -> dict:
    info = failure_info if isinstance(failure_info, dict) else {}
    error_type = str(info.get("error_type") or "").strip().lower()
    message = str(info.get("message") or "")
    cause_text = str(info.get("cause") or "")
    text = " ".join((message, cause_text, str(result or ""))).lower()

    if "cause=task_timeout" in text or error_type == "timeouterror":
        return {"infra": False, "cause": "", "evidence": ""}
    if error_type in _INFRA_EVICTION_ERROR_TYPES or _OOM_WORD_RE.search(text) \
            or "out of memory" in text:
        if _OOM_WORD_RE.search(text) or "out of memory" in text:
            return {"infra": True, "cause": "oom", "evidence": "text:oom"}
        return {"infra": True, "cause": INFRA_EVICT_CAUSE,
                "evidence": f"error_type={info.get('error_type')}"}
    if error_type in _AMBIGUOUS_EVICTION_ERROR_TYPES and _has_sandbox_evidence(
            info, task=task, sandbox_record=sandbox_record):
        return {"infra": True, "cause": INFRA_EVICT_CAUSE,
                "evidence": f"error_type={info.get('error_type')}"}
    for mark in _INFRA_EVICTION_MARKS:
        if mark in text:
            cause = "oom" if "oom" in mark or "out of memory" in mark else INFRA_EVICT_CAUSE
            return {"infra": True, "cause": cause, "evidence": f"text:{mark}"}
    for mark in _AMBIGUOUS_EVICTION_MARKS:
        if mark in text and _has_sandbox_evidence(
                info, task=task, sandbox_record=sandbox_record):
            return {"infra": True, "cause": INFRA_EVICT_CAUSE, "evidence": f"text:{mark}"}

    code = exit_code
    if code is None:
        try:
            code = int(info.get("exit_code"))
        except (TypeError, ValueError):
            code = None
    if code == -9:
        return {"infra": True, "cause": "sigkill", "evidence": "exit_code=-9"}
    return {"infra": False, "cause": "", "evidence": ""}


def _qa_segment_verdict(row) -> str:
    try:
        from src.domains.runtime.qa_gate import evaluate_qa_conclusion
        structured = _payload_dict(row[4]) if len(row) > 4 and row[4] else None
        exit_code = row[6] if len(row) > 6 else None
        failure_info = _payload_dict(row[7]) if len(row) > 7 and row[7] else {}
        duration = row[8] if len(row) > 8 else None
        return str(evaluate_qa_conclusion(
            row[2], row[3] if len(row) > 3 else "", structured=structured,
            failure_info=failure_info, exit_code=exit_code,
            duration=duration).get("verdict") or "")
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] qa verdict classify failed seq={row[0]}: {exc}")
        return ""


def detect_unconsumed_artifacts(repo_key: str, issue_number,
                                status: str = "", stage: str = "") -> dict:
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return {"hit": False, "reason": "", "detail": ""}
    status = str(status or "").strip()
    stage = str(stage or "").strip()
    if status == "pending_review" or stage == "pending_review":
        return {"hit": True, "reason": UNPROCESSED_REVIEW_REASON,
                "detail": f"status={status or '-'} stage={stage or '-'}"}
    scene_key = _resolve_scene_key(repo_key, num)
    if scene_key is None:
        return {"hit": False, "reason": "", "detail": ""}
    segments = _query_segment_rows(
        repo_key, num, scene_key,
        default_scene=(scene_key in ("", "default")))
    last_coding = 0
    last_qa_pass = 0
    saw_qa = False
    for row in segments:
        if not row:
            continue
        agent = str(row[1] or "").strip().lower()
        seg_status = str(row[2] or "").strip()
        try:
            seq = int(row[0] or 0)
        except (TypeError, ValueError):
            seq = 0
        if agent == "coding" and seg_status == "completed":
            last_coding = max(last_coding, seq)
        elif agent == "qa":
            saw_qa = True
            if (seg_status == "completed"
                    and _qa_segment_verdict(row) in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX)):
                last_qa_pass = max(last_qa_pass, seq)
    if saw_qa and last_coding and last_coding > last_qa_pass:
        return {"hit": True, "reason": UNREVIEWED_HEAD_REASON,
                "detail": f"coding_seq={last_coding} last_qa_pass_seq={last_qa_pass}"}
    return {"hit": False, "reason": "", "detail": ""}


def resolve_pipeline_terminal_state(repo_key: str, issue_number, payload=None,
                                    labels=()) -> dict:
    inputs = load_issue_terminal_inputs(repo_key, issue_number)
    carried = payload.get("carried_context") if isinstance(payload, dict) else None
    block = detect_external_block(payload=payload, carried_context=carried, labels=labels)
    scene_key = _resolve_scene_key(repo_key, issue_number)
    if scene_key is None:
        segments: list = []
    else:
        segments = _query_segment_rows(
            repo_key, issue_number, scene_key,
            default_scene=(scene_key in ("", "default")))
    return evaluate_pipeline_terminal(
        status=inputs.get("status"), stage=inputs.get("stage"),
        segments=segments, external_block=block)


def load_issue_labels(repo_key: str, issue_number) -> list[str]:
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return []
    try:
        from src.api.a2a_terminal_guard import (
            fetch_issue_for_guard, normalize_labels, _FETCH_BUDGET_SECONDS)
        issue = fetch_issue_for_guard(
            repo_key, num, timeout=_FETCH_BUDGET_SECONDS)
        if not issue:
            return []
        return normalize_labels(issue.get("labels"))
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] issue labels read failed "
                  f"repo={repo_key} issue=#{num}: {exc}")
        return []


def _query_recent_dispatch_payloads(repo_key: str, issue_number,
                                    target_agent: str,
                                    exclude_seq: int = 0) -> list[tuple]:
    if not repo_key or not is_native_issue_ident(issue_number):
        return []
    where = "repo_key=? AND issue_id=? AND event_type=? AND agent_type=?"
    params: list = [repo_key, _event_issue_ref(issue_number), "a2a_event",
                    str(target_agent or "").strip()]
    if int(exclude_seq or 0) > 0:
        where += " AND seq<>?"
        params.append(int(exclude_seq))
    try:
        from src.domains.runtime import public as _runtime_public
        return _runtime_public.query_events_any(
            "seq, created_at, payload", where=where, params=tuple(params),
            order_by="seq DESC", limit=_REDISPATCH_PAYLOAD_QUERY_LIMIT)
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] dispatch payload query failed "
                    f"repo={repo_key} issue={issue_number}: {exc}")
        return []


def _payload_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def count_recent_redispatches(repo_key: str, issue_number, target_agent: str,
                              window_seconds: int | None = None,
                              exclude_seq: int = 0) -> int:
    window = (DEFAULT_REDISPATCH_WINDOW_SECONDS if window_seconds is None
              else int(window_seconds))
    if window <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=window)
    count = 0
    for _seq, created_at, payload_raw in _query_recent_dispatch_payloads(
            repo_key, issue_number, target_agent, exclude_seq=exclude_seq):
        if not is_watchdog_redispatch_payload(_payload_dict(payload_raw)):
            continue
        dt = _parse_ts(created_at)
        if dt is None or dt < cutoff:
            continue
        count += 1
    return count


def redispatch_limit_state(repo_key: str, issue_number, target_agent: str,
                           limit: int | None = None,
                           window_seconds: int | None = None,
                           exclude_seq: int = 0) -> dict:
    cap = DEFAULT_REDISPATCH_LIMIT if limit is None else int(limit)
    if cap <= 0:
        return {"hit": False, "count": 0, "limit": cap, "window": 0}
    window = (DEFAULT_REDISPATCH_WINDOW_SECONDS if window_seconds is None
              else int(window_seconds))
    count = count_recent_redispatches(
        repo_key, issue_number, target_agent, window, exclude_seq=exclude_seq)
    return {"hit": count >= cap, "count": count, "limit": cap, "window": window}


def resolve_original_context(repo_key: str, issue_number, target_agent: str,
                             payload=None) -> str:
    seqs: list[int] = []
    if isinstance(payload, dict):
        for key in ("source_event_seq", "source_seq", "ref_seq", "redispatch_of",
                    "original_event_seq", "exclude_event_seq"):
            raw = payload.get(key)
            try:
                num = int(raw or 0)
            except (TypeError, ValueError):
                num = 0
            if num > 0 and num not in seqs:
                seqs.append(num)
    if seqs:
        try:
            from src.domains.runtime import public as _runtime_public
            for seq in seqs:
                ctx = str((_runtime_public.event_payload(seq) or {}).get("context") or "").strip()
                if ctx:
                    return ctx
        except Exception as exc:
            log.debug(f"[watchdog-redispatch] original context read failed: {exc}")
    for _seq, _created_at, payload_raw in _query_recent_dispatch_payloads(
            repo_key, issue_number, target_agent):
        ctx = str(_payload_dict(payload_raw).get("context") or "").strip()
        if ctx:
            return ctx
    return ""


def record_redispatch_skip(repo_key: str, issue_number, target_agent: str,
                           reason: str, detail: str = "") -> str:
    num = normalize_issue_ident(issue_number)
    try:
        from src.api.a2a_dispatch_guard import record_skip
        record_skip(repo_key, num, target_agent, reason, detail=detail)
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] record skip failed: {exc}")
    log.info(f"[watchdog-redispatch] skip repo={repo_key} issue=#{num} "
             f"target={target_agent} reason={reason} {detail}")
    return detail


def _classify_delivery(repo_key: str, issue_number, payload) -> dict:
    from src.domains.runtime.issue_closed_autoclose import (
        classify_issue_delivery,
        resolve_delivery_baseline_branch,
        DELIVERY_STATUS_UNKNOWN,
    )

    baseline = resolve_delivery_baseline_branch(
        repo_key, issue_number, payload=payload)
    if not baseline:
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "no_baseline"}
    try:
        return classify_issue_delivery(repo_key, issue_number, baseline)
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] delivery classify failed "
                  f"repo={repo_key} issue=#{issue_number}: {exc}")
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "classify_error"}


def guard_watchdog_redispatch(repo_key: str, issue_number, target_agent: str,
                              payload=None, labels=(), exclude_seq: int = 0) -> dict:
    from src.domains.runtime.issue_closed_autoclose import DELIVERY_STATUS_DELIVERED

    if not repo_key or not issue_number:
        return {}
    if str(target_agent or "").strip().lower() != "coding":
        return {}
    payload = payload if isinstance(payload, dict) else {}
    if not is_watchdog_redispatch_payload(payload):
        return {}

    terminal = resolve_pipeline_terminal_state(repo_key, issue_number, payload, labels)
    if terminal.get("terminal"):
        detail = (f"target=coding criteria={terminal.get('criteria_source')} "
                  f"reason={terminal.get('reason')} "
                  f"marker={terminal.get('matched_marker') or ''}")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               PIPELINE_TERMINAL_REASON, detail)
        out = dict(terminal)
        out.update({"reason": PIPELINE_TERMINAL_REASON, "detail": detail})
        return out

    delivery = _classify_delivery(repo_key, issue_number, payload)
    if delivery.get("status") == DELIVERY_STATUS_DELIVERED:
        detail = (f"target=coding criteria=delivery.merged_in_baseline "
                  f"reason=delivered prs={len(delivery.get('prs') or [])}")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               DELIVERY_TERMINAL_REASON, detail)
        return {"terminal": True, "reason": DELIVERY_TERMINAL_REASON,
                "detail": detail, "criteria_source": "delivery.merged_in_baseline",
                "external_block": False, "qa_passed": False,
                "delivery_status": DELIVERY_STATUS_DELIVERED}

    if terminal.get("qa_infra_error"):
        detail = (f"target=coding criteria={terminal.get('criteria_source')} "
                  f"reason=qa_infra_error retry_agent=qa")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               QA_INFRA_ERROR_RETRY_REASON, detail)
        return {"terminal": False, "reason": QA_INFRA_ERROR_RETRY_REASON,
                "detail": detail,
                "criteria_source": terminal.get("criteria_source") or "",
                "external_block": False, "qa_passed": False,
                "qa_infra_error": True, "retry_agent": "qa"}

    if not str(payload.get("context") or "").strip():
        original = resolve_original_context(repo_key, issue_number, target_agent, payload)
        if original:
            payload["context"] = original
            log.info(f"[watchdog-redispatch] backfilled original context "
                     f"repo={repo_key} issue=#{issue_number} len={len(original)}")
        else:
            detail = "target=coding criteria=payload.context empty and no original context"
            record_redispatch_skip(repo_key, issue_number, target_agent,
                                   CONTEXT_EMPTY_REASON, detail)
            return {"terminal": False, "reason": CONTEXT_EMPTY_REASON,
                    "detail": detail, "criteria_source": "payload.context",
                    "external_block": False, "qa_passed": False}
    limit = redispatch_limit_state(
        repo_key, issue_number, target_agent, exclude_seq=exclude_seq)
    if limit.get("hit"):
        detail = (f"target=coding count={limit['count']} limit={limit['limit']} "
                  f"window={limit['window']}s")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               REDISPATCH_LIMIT_REASON, detail)
        return {"terminal": False, "reason": REDISPATCH_LIMIT_REASON,
                "detail": detail, "criteria_source": "redispatch.count",
                "external_block": False, "qa_passed": False,
                "count": limit["count"], "limit": limit["limit"]}
    return {}
