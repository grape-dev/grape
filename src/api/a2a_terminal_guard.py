from __future__ import annotations

import os
import re
import time
from collections import OrderedDict

from src.api.pipeline_constants import PAUSED_ISSUE_STATUSES
from src.kernel.config import log
from src.domains.runtime.engine.takeover_window import (
    HOLD_RUNNING_GUIDANCE,
    HOLD_RUNNING_REASON,
    WINDOW_PASSED_REASON,
)

TERMINAL_ISSUE_LABELS = ("needs-human",)
TERMINAL_PR_MARKER = "needs-human-terminal"
CONFLICT_SCOPE_INTERSECT = "intersect"
MANUAL_ISSUE_STATUS = PAUSED_ISSUE_STATUSES[0]
TERMINAL_SKIP_REASON = "needs_human_terminal"


def window_passed_response(agent_name: str, *, event_status: str = "",
                           window_seconds: int = 0, detail: str = "") -> dict:
    return {
        "status": "skipped",
        "skipped": WINDOW_PASSED_REASON,
        "reason": f"{WINDOW_PASSED_REASON}:{detail or event_status or 'node terminal'}",
        "agent": agent_name,
        "window_seconds": int(window_seconds or 0),
        "event_status": str(event_status or ""),
        "retriable": False,
    }


def hold_running_response(agent_name: str, *, placeholder_task_id: str = "",
                          window_seconds: int = 0) -> dict:
    return {
        "status": "held",
        "reason": HOLD_RUNNING_REASON,
        "agent": agent_name,
        "placeholder_task_id": str(placeholder_task_id or ""),
        "window_seconds": int(window_seconds or 0),
        "guidance": HOLD_RUNNING_GUIDANCE,
        "retriable": False,
    }

_CACHE_TTL_SECONDS = int(os.environ.get("A2A_TERMINAL_GUARD_TTL", "60"))
_FETCH_TIMEOUT_SECONDS = int(os.environ.get("A2A_TERMINAL_GUARD_TIMEOUT", "5"))
_FETCH_BUDGET_SECONDS = int(os.environ.get("A2A_TERMINAL_GUARD_BUDGET", "20"))
_MAX_COMMENT_PAGES = int(os.environ.get("A2A_TERMINAL_GUARD_MAX_COMMENT_PAGES", "2"))
_MAX_CARRIER_PRS = int(os.environ.get("A2A_TERMINAL_GUARD_MAX_CARRIER_PRS", "2"))
_MAX_CACHE_ENTRIES = int(os.environ.get("A2A_TERMINAL_GUARD_MAX_CACHE", "2048"))

_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()

_CARRIER_RE = re.compile(
    r"(?:载体|carrier)\s*(?:PR|pr|pull\s*request)\s*#?\s*(\d+)",
    re.IGNORECASE)
_CONFLICT_SCOPE_RE = re.compile(r"CONFLICT_SCOPE\s*=\s*([A-Za-z0-9_-]+)", re.IGNORECASE)


def _env_enabled() -> bool:
    raw = str(os.environ.get("A2A_TERMINAL_GUARD", "1") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def normalize_labels(raw) -> list[str]:
    out: list[str] = []
    if not raw:
        return out
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, dict):
        items = [raw]
    else:
        items = list(raw)
    for item in items:
        if isinstance(item, dict):
            item = item.get("name") or item.get("title") or ""
        name = str(item or "").strip().lower()
        if name and name not in out:
            out.append(name)
    return out


def parse_terminal_marker(text) -> dict:
    body = str(text or "")
    _lower = body.lower()
    _token = TERMINAL_PR_MARKER
    if _token not in _lower and _token.replace("-", "_") not in _lower:
        return {}
    for line in body.splitlines():
        _line_lower = line.lower()
        if _token not in _line_lower and _token.replace("-", "_") not in _line_lower:
            continue
        scope = ""
        m = _CONFLICT_SCOPE_RE.search(line)
        if m:
            scope = m.group(1).strip().lower()
        else:
            _all = _CONFLICT_SCOPE_RE.findall(body)
            if _all:
                scope = str(_all[-1]).strip().lower()
        return {"marker": TERMINAL_PR_MARKER, "conflict_scope": scope,
                "line": line.strip()[:500]}
    return {}


def carrier_terminal_marker(comments) -> dict:
    hit: dict = {}
    for item in comments or []:
        body = item.get("body") if isinstance(item, dict) else item
        marker = parse_terminal_marker(body)
        if marker:
            hit = dict(marker)
            if isinstance(item, dict):
                hit["comment_id"] = item.get("id") or item.get("note_id") or ""
                hit["created_at"] = item.get("created_at") or ""
    return hit


def extract_carrier_pr_numbers(*texts) -> list[int]:
    out: list[int] = []
    for text in texts:
        for m in _CARRIER_RE.finditer(str(text or "")):
            try:
                num = int(m.group(1))
            except (TypeError, ValueError):
                log.debug(f"a2a-terminal-guard: carrier PR number parse skipped: {m.group(0)!r}")
                continue
            if num > 0 and num not in out:
                out.append(num)
    return out


def evaluate_terminal_state(labels, issue_texts=(), carrier_comments=None,
                            explicit_pr: int = 0, manual_override=None) -> dict:
    norm_labels = normalize_labels(labels)

    prs: list[int] = []
    explicit = 0
    if explicit_pr:
        try:
            explicit = int(explicit_pr)
        except (TypeError, ValueError):
            explicit = 0
    text_prs = extract_carrier_pr_numbers(*issue_texts)
    if explicit > 0:
        prs.append(explicit)
    else:
        prs.extend(text_prs)

    override = manual_override if isinstance(manual_override, dict) else {}
    override_action = str(override.get("action") or "").strip().lower()
    try:
        override_pr = int(override.get("carrier_pr") or 0)
    except (TypeError, ValueError):
        override_pr = 0
    explicit_is_old = explicit > 0 and bool(text_prs) and explicit == text_prs[0]
    if override_action in ("new_carrier", "reassign"):
        if explicit <= 0:
            label_exempt = True
        elif override_pr > 0 and override_pr != explicit:
            label_exempt = False
        else:
            label_exempt = True
    else:
        label_exempt = explicit > 0 and not explicit_is_old
    label_hit = any(lb in TERMINAL_ISSUE_LABELS for lb in norm_labels) and not label_exempt

    marker: dict = {}
    marker_pr = 0
    comments_map: dict = {}
    if isinstance(carrier_comments, dict):
        comments_map = {int(k): v for k, v in carrier_comments.items() if str(k).isdigit()}
    elif carrier_comments is not None:
        comments_map = {prs[0]: carrier_comments} if prs else {}
    if not prs:
        prs = sorted(comments_map)
    for pr in prs:
        hit = carrier_terminal_marker(comments_map.get(pr))
        if hit:
            marker = hit
            marker_pr = pr
            break

    triggers: list[str] = []
    if label_hit:
        triggers.append("issue_label_needs_human")
    if marker:
        triggers.append("carrier_pr_needs_human_terminal")

    conflict_scope = (marker.get("conflict_scope") or "").strip().lower()
    folded = bool(explicit) or bool(text_prs) or bool(override_action)
    return {
        "terminal": bool(triggers),
        "triggers": triggers,
        "labels": norm_labels,
        "folded": folded,
        "carrier_pr": marker_pr or (prs[0] if prs else 0),
        "carrier_prs": prs,
        "marker": marker,
        "conflict_scope": conflict_scope,
        "intersect": conflict_scope == CONFLICT_SCOPE_INTERSECT,
        "manual_required": bool(triggers),
        "manual_status": MANUAL_ISSUE_STATUS,
        "manual_override": override_action if label_exempt else "",
        "label_exempted": label_exempt,
    }


def _remaining_timeout(deadline: float) -> int:
    return max(1, min(_FETCH_TIMEOUT_SECONDS, int(deadline - time.monotonic())))


def _effective_carrier_pr(repo_key: str, issue_number, explicit_pr: int = 0) -> int:
    try:
        from src.api.terminal_disposition import get_carrier_override
        meta_pr = get_carrier_override(repo_key, issue_number)
    except Exception as e:
        log.debug(f"A2A terminal guard: carrier override read failed ({e})")
        meta_pr = 0
    for cand in (explicit_pr, meta_pr):
        try:
            cand = int(cand or 0)
        except (TypeError, ValueError):
            cand = 0
        if cand > 0:
            return cand
    return 0


def _open_issue(repo_key: str, issue_number, timeout: float):
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        token = get_repo_token_with_refresh(repo_key) or ""
    except Exception as e:
        log.debug(f"A2A terminal guard: repo token resolve failed ({e})")
        return None, None, 0
    if not token:
        return None, None, 0
    try:
        from src.domains.runtime.vcs.api_client import create_client, _native_issue_number
        client = create_client(repo_key, token)
        num = _native_issue_number(str(issue_number).lstrip("#"))
        issue = client.get_issue(num, timeout=timeout)
    except Exception as e:
        log.warning(f"A2A terminal guard: VCS read failed repo={repo_key} "
                    f"issue={issue_number}: {e}")
        return None, None, 0
    if not isinstance(issue, dict) or issue.get("error"):
        return None, None, 0
    return client, issue, num


def fetch_issue_for_guard(repo_key: str, issue_number, timeout: float = 10.0) -> dict | None:
    _client, issue, _num = _open_issue(repo_key, issue_number, timeout)
    return issue


def _fetch_vcs_state(repo_key: str, issue_number, explicit_pr: int = 0) -> dict:
    deadline = time.monotonic() + _FETCH_BUDGET_SECONDS
    client, issue, num = _open_issue(
        repo_key, issue_number, _remaining_timeout(deadline))
    if issue is None:
        return {"available": False}
    labels = issue.get("labels")
    texts = [issue.get("title") or "", issue.get("body") or ""]
    issue_comments: list = []
    try:
        issue_comments = client.list_issue_comments(
            num, max_pages=_MAX_COMMENT_PAGES, timeout=_remaining_timeout(deadline)) or []
    except Exception as e:
        log.debug(f"A2A terminal guard: issue comments read failed "
                  f"repo={repo_key} issue={issue_number}: {e}")
    texts += [str((c or {}).get("body") or "") for c in issue_comments
              if isinstance(c, dict)]
    try:
        from src.api.terminal_disposition import get_manual_override
        manual_override = get_manual_override(repo_key, issue_number)
    except Exception as e:
        log.debug(f"A2A terminal guard: manual override read failed ({e})")
        manual_override = {}
    effective_pr = _effective_carrier_pr(repo_key, issue_number, explicit_pr)
    prs = [effective_pr] if effective_pr else extract_carrier_pr_numbers(*texts)
    carrier_comments: dict = {}
    for pr in prs[:_MAX_CARRIER_PRS]:
        if time.monotonic() >= deadline:
            log.info(f"A2A terminal guard: VCS budget exhausted "
                     f"repo={repo_key} issue={issue_number}; partial carrier reads")
            break
        try:
            carrier_comments[pr] = client.list_pr_comments(
                pr, max_pages=_MAX_COMMENT_PAGES,
                timeout=_remaining_timeout(deadline)) or []
        except Exception as e:
            log.debug(f"A2A terminal guard: PR comments read failed pr=#{pr}: {e}")
            carrier_comments[pr] = []
    return {"available": True, "labels": labels, "issue_texts": texts,
            "carrier_comments": carrier_comments, "effective_pr": effective_pr,
            "manual_override": manual_override}


def resolve_terminal_state(repo_key: str, issue_number, explicit_pr: int = 0) -> dict:
    key = (repo_key, str(issue_number), int(explicit_pr or 0))
    now = time.time()
    cached = _CACHE.get(key)
    if cached and now - cached[0] <= _CACHE_TTL_SECONDS:
        _CACHE.move_to_end(key)
        return dict(cached[1])
    raw = _fetch_vcs_state(repo_key, issue_number, explicit_pr)
    if not raw.get("available"):
        state: dict = {}
    else:
        state = evaluate_terminal_state(
            raw.get("labels"), raw.get("issue_texts") or (),
            raw.get("carrier_comments") or {}, raw.get("effective_pr") or 0,
            raw.get("manual_override") or {})
    _CACHE[key] = (now, state)
    _CACHE.move_to_end(key)
    while len(_CACHE) > _MAX_CACHE_ENTRIES:
        _CACHE.popitem(last=False)
    return dict(state)


def clear_cache(repo_key: str = "", issue_number="") -> None:
    if not repo_key:
        _CACHE.clear()
        return
    prefix = (repo_key, str(issue_number))
    for key in [k for k in _CACHE if k[0] == prefix[0] and k[1] == prefix[1]]:
        _CACHE.pop(key, None)


def mark_issue_manual(repo_key: str, issue_number, reason: str = TERMINAL_SKIP_REASON) -> str:
    try:
        from src.domains.runtime.issues_center import mark_issue_manual_status
        return mark_issue_manual_status(repo_key, issue_number, reason)
    except Exception as e:
        log.warning(f"A2A terminal guard: mark manual failed {repo_key}/#{issue_number}: {e}")
        return ""


def _record_skip(repo_key: str, issue_number, target_agent: str, state: dict) -> str:
    detail = (f"target={target_agent} triggers={','.join(state.get('triggers') or [])} "
              f"carrier_pr={state.get('carrier_pr') or 0} "
              f"conflict_scope={state.get('conflict_scope') or ''}")
    try:
        from src.api.a2a_dispatch_guard import record_skip
        record_skip(repo_key, issue_number, target_agent, TERMINAL_SKIP_REASON, detail=detail)
    except Exception as e:
        log.warning(f"A2A terminal guard: record skip failed: {e}")
    return detail


def guard_terminal_dispatch(repo_key: str, issue_number, target_agent: str,
                            evt_payload: dict | None = None,
                            exclude_seq: int = 0) -> dict:
    if not _env_enabled() or not repo_key or not issue_number:
        return {}
    if str(target_agent or "").strip().lower() != "coding":
        return {}
    payload = evt_payload if isinstance(evt_payload, dict) else {}
    try:
        from src.api.a2a_dispatch_idempotency import (
            A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY,
        )
        _followup = payload.get(A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY)
    except Exception:
        _followup = ""
    if _followup:
        log.info(f"A2A #5260: terminal guard exempted for explicit follow-up "
                 f"repo={repo_key} issue=#{issue_number} target={target_agent} "
                 f"followup={_followup}")
        return {}
    try:
        from src.api.review_format_gate import format_only_review_return

        if format_only_review_return(payload, target_agent):
            log.info(f"A2A #6466: format-only review return exempted from terminal "
                     f"guard repo={repo_key} issue=#{issue_number} "
                     f"target={target_agent}")
            return {}
    except Exception as _fmt_e:
        log.warning(f"A2A #6466: format-only review gate failed repo={repo_key} "
                    f"issue=#{issue_number}: {_fmt_e}")
    explicit_pr = 0
    for key in ("carrier_pr", "pr_number"):
        raw = payload.get(key)
        if str(raw or "").strip().isdigit():
            explicit_pr = int(str(raw).strip())
            break
    state = resolve_terminal_state(repo_key, issue_number, explicit_pr)
    if not state or not state.get("terminal"):
        try:
            from src.api.watchdog_redispatch_guard import guard_watchdog_redispatch
            redo = guard_watchdog_redispatch(
                repo_key, issue_number, target_agent, payload,
                labels=(state or {}).get("labels") or (), exclude_seq=exclude_seq)
        except Exception as exc:
            log.warning(f"A2A #4334: watchdog redispatch guard failed: {exc}")
            redo = {}
        if redo:
            out = dict(state or {})
            out.update(redo)
            out.setdefault("triggers", [redo.get("reason") or ""])
            out.setdefault("carrier_pr", 0)
            out.setdefault("folded", False)
            out.setdefault("conflict_scope", "")
            out.setdefault("manual_status", "")
            out.setdefault("manual_applied", False)
            out.setdefault("manual_required", False)
            return out
        return {}
    reason = TERMINAL_SKIP_REASON
    if state.get("intersect"):
        reason = f"{TERMINAL_SKIP_REASON}_intersect"
    manual_status = mark_issue_manual(repo_key, issue_number, reason)
    detail = _record_skip(repo_key, issue_number, target_agent, state)
    out = dict(state)
    out.update({"reason": reason, "detail": detail,
                "manual_status": manual_status,
                "manual_applied": manual_status == MANUAL_ISSUE_STATUS})
    log.info(f"A2A terminal guard: skip coding dispatch repo={repo_key} "
             f"issue=#{issue_number} {detail}")
    return out
