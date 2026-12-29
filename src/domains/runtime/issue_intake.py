"""Issue intake gates: duplicate/ticket merge, process follow-up attachment and
PR terminal cleanup (Issue #7714)."""
from __future__ import annotations

import re
import os
import sqlite3
import unicodedata

from src.api.pipeline_constants import (
    DEDUP_TERMINAL_ISSUE_STATUSES, FAILED_ISSUE_STATUS,
    RESUMABLE_ISSUE_STATUSES)
from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number
from src.kernel.owner_db import db_pair
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

db, db_lock = db_pair("runtime")

_BEST_EFFORT_ERRORS = (sqlite3.Error, OSError, RuntimeError)
# B2: dedup lookup window — env-driven with five-source rationale.
# Source: 业务要求 — covers ≥95% of active open-issue working set.
# 200 issues ≈ 2 weeks typical cadence (grape-dev/grape: 170–210 open/14d).
# See docs/issue-7714/default-values-rationale.md for full registration.
# Configurable via GRAPE_DEDUP_LOOKUP_WINDOW.
_DEDUP_LOOKUP_WINDOW = int(os.environ.get("GRAPE_DEDUP_LOOKUP_WINDOW", "200"))
_CLOSABLE_PROCESS_STATUSES = tuple(
    s for s in RESUMABLE_ISSUE_STATUSES if s != FAILED_ISSUE_STATUS)

_PUNCT_RE = re.compile(
    r"[`~!@#$%^&*()_\-+=\[\]{}|\\;:'\",.<>/?，。！？；：、"
    r"“”‘’（）【】《》—…·]"
)
_FEEDBACK_REF_RE = re.compile(
    r"(?:反馈\s*(?:id|编号|号|no\.?)?\s*[:：#]?\s*"
    r"|feedback[_\s-]*(?:id|no|number)?\s*[:：#]?\s*"
    r"|fid\s*[:：=]?\s*)(\d{1,12})",
    re.IGNORECASE,
)
_DEMAND_REF_RE = re.compile(
    r"(?:需求\s*(?:id|编号|号|no\.?)?\s*[:：#]?\s*"
    r"|关联\s*(?:需求|需求单)\s*[:：]?\s*#?"
    r"|demand[_\s-]*(?:id|no|number)?\s*[:：#]?\s*"
    r"|source_issue\s*[:：#]?\s*)(\d{1,12})",
    re.IGNORECASE,
)
_TARGET_ISSUE_RE = re.compile(
    r"(?:关联|目标|父|源|原)\s*(?:任务单|需求单|任务|需求|issue|单)\s*"
    r"[:：]?\s*#?(\d{1,12})",
    re.IGNORECASE,
)
_PROCESS_TITLE_RE = re.compile(
    r"(?:PR|MR|pull\s*request|合并请求)\s*[#!：:]?\s*\d*\s*"
    r"(?:失败|故障|告警|超时|重试|异常排查|排查|跟进)"
    r"|过程单|过程跟进|跟进单|异常跟踪|告警跟进|监控告警|巡检告警|巡检任务"
    r"|失败跟进|故障跟进|重试跟进|异常排查单|失败排查单",
    re.IGNORECASE,
)
_PR_REF_PATTERNS = (
    re.compile(r"原\s*PR\s*[:：]?\s*#?(\d{1,12})", re.IGNORECASE),
    re.compile(
        r"(?:PR|MR|pull\s*request|合并请求)\s*[#!：:]?\s*(\d{1,12})",
        re.IGNORECASE,
    ),
    re.compile(r"/(?:pull|pulls|merge_requests)/(\d{1,12})", re.IGNORECASE),
    re.compile(r"!(\d{1,12})(?!\d)"),
)


def normalize_title(title) -> str:
    """Unify width/case/whitespace/punctuation so same-meaning titles compare equal."""
    raw = unicodedata.normalize("NFKC", str(title or ""))
    raw = raw.casefold()
    raw = re.sub(r"[\s\u3000]+", "", raw)
    return _PUNCT_RE.sub("", raw)


def _uniq_ints(nums) -> list[int]:
    out: list[int] = []
    for n in nums:
        try:
            value = int(n)
        except (TypeError, ValueError):
            value = 0
        if value > 0 and value not in out:
            out.append(value)
    return out


def extract_feedback_numbers(title="", body="") -> list[int]:
    text = f"{title or ''}\n{body or ''}"
    return _uniq_ints(m.group(1) for m in _FEEDBACK_REF_RE.finditer(text))


def extract_demand_numbers(title="", body="") -> list[int]:
    text = f"{title or ''}\n{body or ''}"
    return _uniq_ints(m.group(1) for m in _DEMAND_REF_RE.finditer(text))


def extract_target_issue(title="", body="") -> int | None:
    text = f"{title or ''}\n{body or ''}"
    m = _TARGET_ISSUE_RE.search(text)
    if m:
        nums = _uniq_ints([m.group(1)])
        if nums:
            return nums[0]
    m = re.search(r"父任务.{0,30}?#?(\d{1,12})", text, re.IGNORECASE | re.DOTALL)
    if m:
        nums = _uniq_ints([m.group(1)])
        if nums:
            return nums[0]
    return None


def extract_pr_refs(text) -> list[int]:
    raw = str(text or "")
    nums: list[int] = []
    for pattern in _PR_REF_PATTERNS:
        for m in pattern.finditer(raw):
            nums.append(m.group(1))
    return _uniq_ints(nums)


def extract_intake_refs(title="", body="") -> dict:
    return {
        "feedback_numbers": extract_feedback_numbers(title, body),
        "demand_numbers": extract_demand_numbers(title, body),
        "target_issue": extract_target_issue(title, body),
        "pr_numbers": extract_pr_refs(f"{title or ''}\n{body or ''}"),
    }


def classify_process_issue(title="", body="") -> dict:
    """Identify monitoring/process tickets such as 'PR #12 failure follow-up'."""
    title_s = str(title or "")
    body_s = str(body or "")
    pr_numbers = extract_pr_refs(f"{title_s}\n{body_s}")
    is_process = bool(_PROCESS_TITLE_RE.search(title_s))
    target_issue = extract_target_issue(title_s, body_s)
    return {
        "is_process": is_process,
        "target_pr": pr_numbers[0] if pr_numbers else None,
        "pr_numbers": pr_numbers,
        "target_issue": target_issue,
    }


def _issue_refs(title, description) -> dict:
    return {
        "feedback": set(extract_feedback_numbers(title, description)),
        "demand": set(extract_demand_numbers(title, description)),
        "prs": set(extract_pr_refs(f"{title or ''}\n{description or ''}")),
    }


def _match_reason(in_title_norm: str, in_refs: dict, row: dict, row_refs: dict) -> str:
    if in_title_norm and normalize_title(row["title"]) == in_title_norm:
        return "title_normalized"
    if in_refs["feedback"] & row_refs["feedback"]:
        return "feedback"
    if in_refs["demand"] & row_refs["demand"]:
        return "demand"
    demand_nums = in_refs["demand"]
    try:
        row_num = int(str(row["issue_number"]).strip())
    except (TypeError, ValueError):
        row_num = 0
    if demand_nums and row_num in demand_nums:
        return "demand"
    return ""


def find_open_duplicate(repo_key: str, title: str, body: str = "",
                        exclude_number=None, refs: dict | None = None) -> dict | None:
    """Return the newest matching open issue for normalized title or ticket refs."""
    if not repo_key:
        return None
    in_title_norm = normalize_title(title)
    in_refs = refs or extract_intake_refs(title, body)
    in_refs_norm = {
        "feedback": set(in_refs.get("feedback_numbers") or []),
        "demand": set(in_refs.get("demand_numbers") or []),
    }
    exclude = str(exclude_number).lstrip("#").strip() if exclude_number else ""
    status_ph = ",".join("?" for _ in DEDUP_TERMINAL_ISSUE_STATUSES)
    from src.domains.runtime.issues_center import _dedup_issue_row_is_terminal
    try:
        with db_lock:
            c = db.cursor()
            rows = c.execute(
                "SELECT issue_number, title, task_description, status "
                "FROM issue WHERE repo_key=? AND vcs_exists=1 "
                f"AND COALESCE(status,'') NOT IN ({status_ph}) "
                "ORDER BY id DESC LIMIT ?",
                (repo_key, *DEDUP_TERMINAL_ISSUE_STATUSES, _DEDUP_LOOKUP_WINDOW),
            ).fetchall()
            for raw in rows or []:
                num = str(raw[0] or "").strip()
                if exclude and num == exclude:
                    continue
                row = {
                    "issue_number": raw[0],
                    "title": raw[1] or "",
                    "task_description": raw[2] or "",
                    "status": raw[3] or "",
                }
                reason = _match_reason(
                    in_title_norm, in_refs_norm, row,
                    _issue_refs(row["title"], row["task_description"]))
                if not reason:
                    continue
                if _dedup_issue_row_is_terminal(
                        c, repo_key, num, issue_status=row["status"]):
                    continue
                return {
                    "issue_number": row["issue_number"],
                    "title": row["title"],
                    "matched_by": reason,
                }
    except _BEST_EFFORT_ERRORS as e:
        log.warning(f"issue intake: duplicate lookup failed repo={repo_key}: {e}")
    return None


def merge_ticket_into(repo_key: str, existing_number, title: str, body: str = "",
                      refs: dict | None = None, actor: str = "") -> dict:
    """Link an incoming duplicate ticket to an existing open issue.

    No new issue is created; the existing issue receives a merge note comment
    (best-effort, failing VCS calls never block the intake response).
    """
    refs = refs or extract_intake_refs(title, body)
    num = str(native_issue_number(existing_number) or existing_number).strip()
    lines = ["### 并入：重复/同题转交单", "", f"- 来单标题：{title or '-'}"]
    if actor:
        lines.append(f"- 来单操作人：{actor}")
    if refs.get("feedback_numbers"):
        lines.append(f"- 关联反馈号：{', '.join(str(n) for n in refs['feedback_numbers'])}")
    if refs.get("demand_numbers"):
        lines.append(f"- 关联需求号：{', '.join(str(n) for n in refs['demand_numbers'])}")
    if body:
        lines += ["", "<!-- intake -->", str(body)[:1200]]
    comment = "\n".join(lines)
    merge_note_posted = False
    try:
        from src.domains.runtime import public as runtime_public
        merge_note_posted = bool(
            runtime_public.post_issue_comment_public(repo_key, num, comment))
    except _BEST_EFFORT_ERRORS as e:
        log.warning(f"issue intake: merge comment failed repo={repo_key} "
                    f"issue=#{num}: {e}")
    if not merge_note_posted:
        log.warning(f"issue intake: merge comment not written repo={repo_key} "
                    f"issue=#{num}")
    log.info(f"issue intake: merged incoming ticket into #{num} repo={repo_key} "
             f"title={str(title or '')[:80]}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("issue_intake_merged", detail={
            "repo_key": repo_key, "issue_number": num,
            "actor": actor or "", "merge_note_posted": merge_note_posted,
            "title": str(title or "")[:120]})
    except Exception as _ae:  # noqa: BLE001
        log.warning(f"issue intake: audit log failed for merge: {_ae}")
    try:
        from src.kernel.runtime_obs_metrics import record_intake_merge
        record_intake_merge(repo_key)
    except Exception:
        pass
    return {
        "merged": True,
        "issue_number": num,
        "matched_by": "existing",
        "merge_note_posted": merge_note_posted,
    }


def _is_automated_caller(user: dict | None) -> bool:
    from src.api.auth_caps import is_internal, is_worker_session
    return bool(is_worker_session(user) or is_internal(user))


def handle_incoming_ticket(repo_key: str, title: str, body: str = "",
                           user: dict | None = None, *, transfer_markers: bool = False,
                           exclude_number=None, shape: str = "task") -> dict | None:
    """Single intake check: merge a duplicate incoming ticket into an open issue.

    Returns the response dict when merged, None when intake should create a ticket.
    Automated callers (worker session/internal) merge on normalized title alone;
    interactive users still need transfer/ticket markers so ordinary same-title
    creation keeps its existing 409 duplicate contract.
    """
    if not repo_key:
        return None
    refs = extract_intake_refs(title, body)
    proc = classify_process_issue(title, body)
    has_marker = bool(
        transfer_markers
        or proc["is_process"]
        or refs["feedback_numbers"]
        or refs["demand_numbers"]
        or refs["target_issue"]
        or refs["pr_numbers"]
    )
    if not (has_marker or _is_automated_caller(user)):
        return None
    # A13: trace + profile for intake dedup + merge path
    with feature_span("issue_intake.dedup_merge",
                      {"repo_key": str(repo_key)[:60]}), \
         feature_profile({"feature": "issue_intake", "operation": "dedup_merge"}):
        dup = find_open_duplicate(
            repo_key, title, body, exclude_number=exclude_number, refs=refs)
        if not dup:
            return None
        actor = str(
            (user or {}).get("username")
            or (user or {}).get("agent_type")
            or "")
        merge_res = merge_ticket_into(
            repo_key, dup["issue_number"], title, body, refs=refs, actor=actor)
    merge_note_posted = bool(merge_res.get("merge_note_posted"))
    message = f"同题/同源来单已并入既有需求 #{dup['issue_number']}，未新建"
    if not merge_note_posted:
        message += "（合并说明回写失败，已记录）"
    out = {
        "created": False,
        "merged": True,
        "issue_number": dup["issue_number"],
        "merged_into": dup["issue_number"],
        "matched_by": dup.get("matched_by", ""),
        "merge_note_posted": merge_note_posted,
        "message": message,
    }
    if shape == "issue":
        out.update({"number": dup["issue_number"], "title": dup["title"]})
    else:
        out.update({"ok": True, "existing": True})
    return out


def _registered_targets(repo_key: str, pr_num: int) -> list[int]:
    from src.domains.runtime.pr_issue_auto_close import registered_issue_numbers
    try:
        return _uniq_ints(registered_issue_numbers(repo_key, pr_num))
    except _BEST_EFFORT_ERRORS as e:
        log.warning(f"issue intake: target issues lookup failed repo={repo_key} "
                    f"pr=#{pr_num}: {e}")
        return []


def _resolve_issue_for_pr(repo_key: str, pr_number) -> int | None:
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return None
    if pr_num <= 0 or not repo_key:
        return None
    nums = _registered_targets(repo_key, pr_num)
    return int(nums[-1]) if nums else None


def attach_process_followup(repo_key: str, issue_number, title: str = "",
                            body: str = "") -> dict:
    """Attach a process/monitoring ticket to its target issue (parent link)."""
    # A13: trace + profile for process followup attachment path.
    with feature_span("issue_intake.attach_process_followup",
                      {"repo_key": str(repo_key)[:60]}), \
         feature_profile({"feature": "issue_intake",
                          "operation": "attach_process_followup"}):
        info = classify_process_issue(title, body)
        if not info["is_process"]:
            return {"attached": False, "is_process": False}
        target = info.get("target_issue")
        if not target and info.get("target_pr"):
            target = _resolve_issue_for_pr(repo_key, info["target_pr"])
        own = str(native_issue_number(issue_number) or issue_number).strip()
        attached = False
        if target and str(target) != own:
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute(
                        "UPDATE issue SET parent_issue_id=?, parent_issue_number=? "
                        "WHERE repo_key=? AND issue_number=? "
                        "AND (parent_issue_number IS NULL OR parent_issue_number=0 "
                        "OR parent_issue_number='')",
                        (f"#{target}", target, repo_key, own))
                    attached = c.rowcount > 0
                    db.commit()
            except sqlite3.Error as e:
                log.warning(f"issue intake: attach process followup failed repo={repo_key} "
                            f"issue=#{own} target=#{target}: {e}")
            else:
                if attached:
                    # C3: audit log for parent-chain write operation.
                    try:
                        from src.domains.mgmt.auth.audit import log_audit
                        log_audit("issue_intake_process_attached", detail={
                            "repo_key": repo_key, "issue_number": own,
                            "parent_issue_number": target,
                            "target_pr": info.get("target_pr")})
                    except Exception as _ae:  # noqa: BLE001
                        log.warning(f"issue intake: audit log failed for attach: {_ae}")
        if target and str(target) != own and not attached:
            log.warning(f"issue intake: attach process followup missed row "
                        f"repo={repo_key} issue=#{own} target=#{target}")
        log.info(f"issue intake: process followup issue=#{own} repo={repo_key} "
                 f"target_issue={target or '-'} target_pr={info.get('target_pr') or '-'}")
        return {
            "attached": bool(attached),
            "is_process": True,
            "target_issue": target,
            "target_pr": info.get("target_pr"),
        }


def _close_issue_vcs(repo_key: str, issue_number) -> bool:
    try:
        from src.domains.runtime import public as runtime_public
        return bool(
            runtime_public.close_issue_vcs_public(repo_key, issue_number))
    except _BEST_EFFORT_ERRORS as e:
        log.warning(f"issue intake: VCS close failed repo={repo_key} "
                    f"issue=#{issue_number}: {e}")
        return False


def close_process_followups_for_pr(repo_key: str, pr_number,
                                   terminal_state: str = "merged",
                                   target_issues=None) -> dict:
    """Close process tickets linked to a PR once the PR reaches a terminal state."""
    result = {"closed": [], "failed": []}
    # A13: trace + profile for autoclose path
    with feature_span("issue_intake.autoclose",
                      {"repo_key": str(repo_key)[:60]}), \
         feature_profile({"feature": "issue_intake", "operation": "autoclose"}):
        return _close_process_followups_for_pr_impl(
            repo_key, pr_number, terminal_state, target_issues, result)


def _close_process_followups_for_pr_impl(repo_key, pr_number,
                                         terminal_state, target_issues,
                                         result) -> dict:
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return result
    if not repo_key or pr_num <= 0:
        return result
    targets = set()
    for n in target_issues or []:
        targets.update(_uniq_ints([str(n).lstrip("#")]))
    if not targets:
        targets.update(_registered_targets(repo_key, pr_num))
    state = "closed" if str(terminal_state or "").lower() == "closed" else "merged"
    reason = f"target_pr_{state}"
    try:
        with db_lock:
            rows = db.cursor().execute(
                "SELECT issue_number, title, task_description, status, "
                "parent_issue_number FROM issue WHERE repo_key=? ORDER BY id DESC",
                (repo_key,)).fetchall()
    except sqlite3.Error as e:
        log.warning(f"issue intake: process followup lookup failed repo={repo_key}: {e}")
        return result
    target_idents = {str(t) for t in targets}
    for raw in rows or []:
        num = str(raw[0] or "").strip()
        title = raw[1] or ""
        desc = raw[2] or ""
        status = str(raw[3] or "").strip()
        parent = str(raw[4] or "").strip().lstrip("#")
        if status in DEDUP_TERMINAL_ISSUE_STATUSES:
            continue
        info = classify_process_issue(title, desc)
        if not info["is_process"]:
            continue
        matched = pr_num in set(info.get("pr_numbers") or [])
        if not matched and target_idents:
            matched = parent in target_idents
        if not matched:
            continue
        if status not in _CLOSABLE_PROCESS_STATUSES:
            log.info(f"issue intake: process issue #{num} not in a closable "
                     f"state (status={status}), skipped")
            continue
        try:
            if not _close_issue_vcs(repo_key, num):
                result["failed"].append(num)
                log.warning(f"issue intake: VCS close rejected for process "
                            f"issue #{num} repo={repo_key}")
                continue
            from src.domains.runtime import public as runtime_public
            affected = runtime_public.confirm_process_issue_done_public(
                repo_key, num, reason)
            if not affected:
                result["failed"].append(num)
                log.warning(f"issue intake: process issue #{num} local state "
                            f"not confirmed on close (status={status}) "
                            f"repo={repo_key}")
                continue
            result["closed"].append(num)
            try:
                from src.domains.mgmt.auth.audit import log_audit
                log_audit("issue_intake_autoclosed", detail={
                    "repo_key": repo_key, "issue_number": num,
                    "pr_number": pr_num, "reason": reason})
            except Exception as _ae:  # noqa: BLE001
                log.warning(f"issue intake: audit log failed for autoclose: {_ae}")
            try:
                from src.kernel.runtime_obs_metrics import record_intake_autoclose
                record_intake_autoclose(repo_key, state)
            except Exception:
                pass
            log.info(f"issue intake: auto-closed process issue #{num} "
                     f"after PR #{pr_num} {state} repo={repo_key}")
        except _BEST_EFFORT_ERRORS as e:
            result["failed"].append(num)
            log.warning(f"issue intake: auto-close process issue #{num} failed "
                        f"repo={repo_key}: {e}")
    return result
