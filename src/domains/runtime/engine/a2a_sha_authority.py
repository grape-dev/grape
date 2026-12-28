from __future__ import annotations

import re
from datetime import datetime, timezone

from src.kernel.sha_snapshot import (
    ERROR_NO_BASE_SHA, ERROR_TARGET_BRANCH_UNRESOLVED, ERROR_VCS,
    SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD, SNAPSHOT_NOT_APPLICABLE_FIELD,
    SNAPSHOT_PR_FIELD, SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD,
    SOURCE_API, SOURCE_BRANCH_TIP, SOURCE_EXISTING_SNAPSHOT, SOURCE_OPEN_PR,
    SOURCE_UNRESOLVED, classify_base_sha_error, not_applicable_snapshot_fields,
    resolved_snapshot_fields,
    same_commit as _same_commit, snapshot_fields,
)

CONTEXT_SHA_SOURCE = "a2a.context"
DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
DELIVERY_SHA_SOURCE_UNRESOLVED = "unresolved"
DELIVERY_SHA_SOURCE_ANCHOR = "pr_review.anchor:revalidated"


def normalize_pr_ref(pr_number) -> str:
    raw = str(pr_number if pr_number is not None else "").strip().lstrip("#")
    if not raw:
        return ""
    try:
        if int(raw) == 0:
            return ""
    except (TypeError, ValueError):
        return raw
    return raw

AUTHORITY_NOTE = "context_sha 仅供参考、以 GRAPE_DELIVERY_SHA 为准"
ALIGNED_NOTE = "context 基准 sha 与 GRAPE_DELIVERY_SHA 指向同一提交"

_A2A_SHA_AUTHORITY_ANCHOR = "_grape_runtime_a2a_sha_authority_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception as _anchor_e:
        pass
    return _counter


_a2a_sha_authority_total = None
try:
    _a2a_sha_authority_total = _obs_counter(
        _A2A_SHA_AUTHORITY_ANCHOR,
        "grape_runtime_a2a_sha_authority_total",
        "a2a context/delivery sha authority outcomes by operation (issue #5108)",
        ["operation", "outcome"])
except Exception as _e:
    _a2a_sha_authority_total = None
    from src.kernel.config import log as _cfg_log
    _cfg_log.warning(f"a2a sha authority counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_sha_inc(operation: str, outcome: str) -> None:
    if _a2a_sha_authority_total is not None:
        try:
            _a2a_sha_authority_total.labels(operation=operation, outcome=outcome).inc()
        except Exception:
            pass


_SHA_RE = re.compile(r"(?<![0-9A-Za-z])(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}(?![0-9A-Za-z])")

_BASIS_HINTS = ("为基准", "基准", "base", "head", "sha", "commit", "提交")


def extract_reference_sha(context: str) -> str:
    text = str(context or "")
    if not text:
        return ""
    matches = list(_SHA_RE.finditer(text))
    if not matches:
        return ""
    lowered = text.lower()
    for match in matches:
        tail = lowered[match.end():match.end() + 12]
        if any(hint in tail for hint in _BASIS_HINTS):
            return match.group(0)
    return ""




def reconcile_context_sha(context: str, delivery_sha: str) -> dict:
    text = str(context or "")
    original = extract_reference_sha(text)
    target = (delivery_sha or "").strip()
    if not original:
        _metrics_sha_inc("reconcile", "no_reference")
        return {"context": text, "context_sha": "", "context_sha_original": ""}
    if target and _same_commit(original, target):
        _metrics_sha_inc("reconcile", "aligned")
        return {"context": text, "context_sha": original,
                "context_sha_original": ""}
    _metrics_sha_inc("reconcile", "preserved")
    return {"context": text, "context_sha": original,
            "context_sha_original": original}


def _with_source_pr(fields: dict, pr_number: str, source: str) -> dict:
    pr = normalize_pr_ref(pr_number)
    if (pr and str(fields.get(SNAPSHOT_FIELD) or "").strip()
            and str(source or "").strip() in (SOURCE_API, SOURCE_OPEN_PR)):
        fields[SNAPSHOT_PR_FIELD] = pr
    return fields


def resolve_target_base_sha(repo_key: str, *, pr_base_sha: str = "",
                            pr_base_ref: str = "", target_branch: str = "",
                            existing_base_sha: str = "",
                            existing_base_ref: str = "",
                            resolved_at: str = "",
                            issue_number="",
                            associated_pr_number="",
                            associated_pr_error="",
                            branch_resolver=None,
                            open_pr_resolver=None,
                            default_branch_resolver=None,
                            not_applicable: bool = False) -> dict:
    stamp = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    ref = str(target_branch or pr_base_ref or "").strip()
    if not_applicable:
        return not_applicable_snapshot_fields(ref, resolved_at=stamp)
    pr_sha = str(pr_base_sha or "").strip()
    source_pr = normalize_pr_ref(associated_pr_number)
    has_associated_pr = bool(source_pr or pr_sha or str(pr_base_ref or "").strip())
    if pr_sha:
        return _with_source_pr(resolved_snapshot_fields(
            pr_sha, str(pr_base_ref or ref).strip(), SOURCE_API, stamp),
            source_pr, SOURCE_API)
    open_pr_error = ""
    if open_pr_resolver is not None and str(issue_number or "").strip():
        try:
            _open_pr = open_pr_resolver(repo_key, issue_number) or {}
        except Exception as exc:
            _open_pr = {"error": f"open_pr_precheck_failed: {exc}"}
        open_pr_error = str(_open_pr.get("error") or "").strip()
        _open_pr_no = normalize_pr_ref(_open_pr.get("pr_number"))
        _open_ref = str(_open_pr.get("base_ref") or "").strip()
        _open_sha = str(_open_pr.get("base_sha") or "").strip()
        if _open_pr_no or _open_sha or _open_ref:
            has_associated_pr = True
            source_pr = source_pr or _open_pr_no
        if _open_sha:
            return _with_source_pr(resolved_snapshot_fields(
                _open_sha, str(_open_ref or ref).strip(),
                SOURCE_OPEN_PR, stamp), _open_pr_no or source_pr, SOURCE_OPEN_PR)
        if _open_ref:
            ref = _open_ref
    branch_error = ""
    if ref:
        _resolver = branch_resolver
        if _resolver is None:
            try:
                from src.domains.runtime.engine.repogit import (
                    resolve_branch_tip_sha as _resolver,
                )
            except Exception:
                _resolver = None
                branch_error = "vcs_unreachable"
        if _resolver is not None:
            try:
                tip = _resolver(repo_key, ref) or {}
            except Exception as exc:
                tip = {"sha": "", "error": "vcs_unreachable", "detail": str(exc)}
            if str(tip.get("sha") or "").strip():
                _tip_source = str(tip.get("source") or SOURCE_BRANCH_TIP)
                return _with_source_pr(resolved_snapshot_fields(
                    tip["sha"], str(tip.get("ref") or ref).strip(),
                    _tip_source, stamp), source_pr, _tip_source)
            branch_error = str(tip.get("error") or "target_branch_not_found")
    else:
        branch_error = ERROR_TARGET_BRANCH_UNRESOLVED
    existing = str(existing_base_sha or "").strip()
    if existing:
        return _with_source_pr(resolved_snapshot_fields(
            existing, str(existing_base_ref or ref).strip(),
            SOURCE_EXISTING_SNAPSHOT, stamp), source_pr, SOURCE_EXISTING_SNAPSHOT)
    out = snapshot_fields("", ref, source=SOURCE_UNRESOLVED, resolved_at=stamp)
    if not str(out.get(SNAPSHOT_REF_FIELD) or "").strip() \
            and default_branch_resolver is not None:
        try:
            _candidate = str(default_branch_resolver(repo_key) or "").strip()
        except Exception:
            _candidate = ""
        if _candidate:
            out[SNAPSHOT_REF_FIELD] = _candidate
    failure_error = branch_error or ERROR_NO_BASE_SHA
    for _query_error in (associated_pr_error, open_pr_error):
        if _query_error and classify_base_sha_error(
                _query_error, has_associated_pr=has_associated_pr) == ERROR_VCS:
            failure_error = _query_error
            break
    out[SNAPSHOT_ERROR_FIELD] = classify_base_sha_error(
        failure_error, has_associated_pr=has_associated_pr)
    return out


def build_sha_authority_payload(context: str, pr_number, repo_key: str,
                                agent_name: str, *,
                                context_generated_at: str = "",
                                resolved_at: str = "",
                                resolver=None,
                                capture_base: bool = False,
                                target_branch: str = "",
                                existing_base_sha: str = "",
                                existing_base_ref: str = "",
                                issue_number="",
                                branch_resolver=None,
                                open_pr_resolver=None,
                                default_branch_resolver=None,
                                delivery_anchor_sha: str = "",
                                not_applicable: bool = False) -> dict:
    text = str(context or "")
    pr = normalize_pr_ref(pr_number)
    if capture_base and not_applicable:
        return {"context": text, **not_applicable_snapshot_fields(
            str(target_branch or "").strip(), resolved_at=resolved_at)}
    if not pr:
        if not capture_base:
            return {}
        resolved = resolve_target_base_sha(
            repo_key, target_branch=target_branch,
            existing_base_sha=existing_base_sha,
            existing_base_ref=existing_base_ref,
            resolved_at=resolved_at, issue_number=issue_number,
            branch_resolver=branch_resolver,
            open_pr_resolver=open_pr_resolver,
            default_branch_resolver=default_branch_resolver)
        out = {"context": text, **resolved}
        if out.get(SNAPSHOT_FIELD) and SNAPSHOT_PR_FIELD not in out:
            out[SNAPSHOT_PR_FIELD] = ""
        return out
    context_sha = extract_reference_sha(text)
    try:
        from src.domains.runtime.engine.repogit import is_inspector_agent
        inspector = bool(is_inspector_agent(agent_name))
    except Exception:
        inspector = False
    if not (inspector or context_sha or capture_base):
        return {}

    delivery_sha = ""
    delivery_ref = ""
    error = ""
    resolved = resolved_at or datetime.now(timezone.utc).isoformat()
    try:
        if resolver is None:
            from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
            try:
                from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                    _LIVE_HEAD_ATTEMPTS as _ATTEMPTS)
            except Exception:
                _ATTEMPTS = 3
            resolved_info = resolve_pr_head_from_api(
                repo_key, pr, attempts=_ATTEMPTS, with_base=capture_base) or {}
        else:
            resolved_info = resolver(repo_key, pr) or {}
        delivery_sha = str(resolved_info.get("sha") or "").strip()
        delivery_ref = str(resolved_info.get("ref") or "").strip()
        base_sha = str(resolved_info.get("base_sha") or "").strip()
        base_ref = str(resolved_info.get("base_ref") or "").strip()
        if not delivery_sha:
            error = str(resolved_info.get("reason") or "no_head_sha")
    except Exception as exc:
        error = f"pr_query_failed: {exc}"
        base_sha, base_ref = "", ""

    anchor_sha = str(delivery_anchor_sha or "").strip()
    if anchor_sha:
        delivery_sha = anchor_sha
        error = ""

    base_source = SOURCE_API
    base_error = ""
    base_ref_out = base_ref
    base_pr = pr
    if capture_base and not base_sha:
        _fallback_branch = str(target_branch or base_ref or "").strip()
        _resolved = resolve_target_base_sha(
            repo_key, target_branch=_fallback_branch, resolved_at=resolved,
            existing_base_sha=existing_base_sha,
            existing_base_ref=existing_base_ref,
            issue_number=issue_number, associated_pr_number=pr,
            associated_pr_error=error,
            branch_resolver=branch_resolver,
            open_pr_resolver=open_pr_resolver,
            default_branch_resolver=default_branch_resolver)
        _resolved_sha = str(_resolved.get(SNAPSHOT_FIELD) or "").strip()
        if _resolved_sha:
            base_sha = _resolved_sha
            base_ref = str(_resolved.get(SNAPSHOT_REF_FIELD) or _fallback_branch)
            base_source = str(_resolved.get(SNAPSHOT_SOURCE_FIELD)
                              or SOURCE_BRANCH_TIP)
            base_pr = str(_resolved.get(SNAPSHOT_PR_FIELD) or "")
        else:
            base_error = str(_resolved.get(SNAPSHOT_ERROR_FIELD)
                             or ERROR_NO_BASE_SHA)
            base_ref_out = str(_resolved.get(SNAPSHOT_REF_FIELD) or base_ref)

    reconciled = reconcile_context_sha(text, delivery_sha)
    new_context = reconciled["context"]
    final_context_sha = reconciled["context_sha"]
    original_sha = reconciled["context_sha_original"]

    fields = {
        "context_sha": final_context_sha,
        "context_sha_source": CONTEXT_SHA_SOURCE,
        "context_sha_generated_at": str(context_generated_at or ""),
        "delivery_sha": delivery_sha,
        "delivery_sha_source": ((DELIVERY_SHA_SOURCE_ANCHOR if anchor_sha
                                 else DELIVERY_SHA_SOURCE_API)
                                if delivery_sha
                                else DELIVERY_SHA_SOURCE_UNRESOLVED),
        "delivery_sha_resolved_at": resolved,
        "sha_authority": ("delivery_sha" if delivery_sha
                          else ("context_sha" if final_context_sha else "")),
    }
    if capture_base:
        if base_sha:
            fields.update(resolved_snapshot_fields(
                base_sha, base_ref, base_source, resolved_at=resolved))
            _with_source_pr(fields, base_pr, base_source)
            if SNAPSHOT_PR_FIELD not in fields:
                fields[SNAPSHOT_PR_FIELD] = ""
        else:
            fields.update(snapshot_fields(base_sha, base_ref_out,
                                          resolved_at=resolved))
            fields[SNAPSHOT_ERROR_FIELD] = base_error or ERROR_NO_BASE_SHA
    if delivery_ref:
        fields["delivery_ref"] = delivery_ref
        # Issue #6873：显式携带 PR head ref，供下游工具核对本地分支与目标一致性。
        fields["pr_head_ref"] = delivery_ref
    if original_sha:
        fields["context_sha_original"] = original_sha
    if delivery_sha:
        if final_context_sha and _same_commit(final_context_sha, delivery_sha):
            fields["sha_authority_note"] = ALIGNED_NOTE
        else:
            fields["sha_authority_note"] = AUTHORITY_NOTE
    else:
        fields["delivery_sha_error"] = error
        if final_context_sha:
            fields["sha_authority_note"] = AUTHORITY_NOTE
    return {"context": new_context, **fields}


def build_event_sha_echo(payload: dict) -> dict | None:
    if not isinstance(payload, dict):
        return None
    keys = ("context_sha", "delivery_sha", "sha_authority_note",
            "context_sha_original", "delivery_sha_error", "pr_head_ref",
            "target_base_sha", "target_base_sha_error",
            "target_base_sha_unresolved", "target_base_sha_not_applicable",
            "base_sha_mismatch",
            "reviewed_head_sha")
    if not any(str(payload.get(k) or "").strip() for k in keys):
        return None
    delivery_sha = str(payload.get("delivery_sha") or "").strip()
    context_sha = str(payload.get("context_sha") or "").strip()
    return {
        "context_sha": context_sha,
        "context_sha_source": str(payload.get("context_sha_source") or ""),
        "context_sha_generated_at": str(payload.get("context_sha_generated_at") or ""),
        "context_sha_original": str(payload.get("context_sha_original") or ""),
        "delivery_sha": delivery_sha,
        "delivery_sha_source": str(payload.get("delivery_sha_source") or ""),
        "delivery_sha_resolved_at": str(payload.get("delivery_sha_resolved_at") or ""),
        "delivery_sha_error": str(payload.get("delivery_sha_error") or ""),
        "delivery_ref": str(payload.get("delivery_ref") or ""),
        "pr_head_ref": str(payload.get("pr_head_ref")
                           or payload.get("delivery_ref") or ""),
        "authoritative_sha": ("delivery_sha" if delivery_sha
                              else ("context_sha" if context_sha else "")),
        "authority_note": str(payload.get("sha_authority_note") or ""),
        "reviewed_head_sha": str(payload.get("reviewed_head_sha")
                                 or payload.get("_reviewed_head_sha") or ""),
        "target_base_sha": str(payload.get("target_base_sha") or ""),
        "target_base_ref": str(payload.get("target_base_ref") or ""),
        "target_base_sha_source": str(payload.get("target_base_sha_source") or ""),
        "target_base_sha_pr": str(payload.get("target_base_sha_pr") or ""),
        "target_base_sha_at": str(payload.get("target_base_sha_at") or ""),
        "target_base_sha_error": str(payload.get("target_base_sha_error") or ""),
        "target_base_sha_unresolved": bool(payload.get("target_base_sha_unresolved")),
        "target_base_sha_not_applicable": bool(
            payload.get("target_base_sha_not_applicable")),
        "base_sha_mismatch": bool(payload.get("base_sha_mismatch")),
        "base_sha_snapshot": str(payload.get("base_sha_snapshot") or ""),
        "base_sha_live": str(payload.get("base_sha_live") or ""),
        "base_sha_mismatch_reason": str(payload.get("base_sha_mismatch_reason") or ""),
        "base_sha_mismatch_at": str(payload.get("base_sha_mismatch_at") or ""),
        "base_sha_redispatched": bool(payload.get("base_sha_redispatched")),
        # Issue #7017：基线三元一致性解析标注（冲突 / 未声明 / sha 不可解析）。
        "baseline_reason": str(payload.get("baseline_reason") or ""),
        "baseline_source": str(payload.get("baseline_source") or ""),
        "baseline_conflict": bool(payload.get("baseline_conflict")),
        "baseline_values": payload.get("baseline_values") or {},
        "baseline_priority": str(payload.get("baseline_priority") or ""),
    }
