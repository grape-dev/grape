from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.config import log

MIN_SHA_LEN = 7

SNAPSHOT_FIELD = "target_base_sha"
SNAPSHOT_REF_FIELD = "target_base_ref"
SNAPSHOT_SOURCE_FIELD = "target_base_sha_source"
SNAPSHOT_PR_FIELD = "target_base_sha_pr"
SNAPSHOT_AT_FIELD = "target_base_sha_at"
SNAPSHOT_ERROR_FIELD = "target_base_sha_error"
SNAPSHOT_UNRESOLVED_FIELD = "target_base_sha_unresolved"
SNAPSHOT_NOT_APPLICABLE_FIELD = "target_base_sha_not_applicable"

MISMATCH_FIELD = "base_sha_mismatch"
MISMATCH_SNAPSHOT_FIELD = "base_sha_snapshot"
MISMATCH_LIVE_FIELD = "base_sha_live"
MISMATCH_REASON_FIELD = "base_sha_mismatch_reason"
MISMATCH_AT_FIELD = "base_sha_mismatch_at"
REDISPATCH_FIELD = "base_sha_redispatched"

SOURCE_API = "pulls.get:base.sha"
SOURCE_PAYLOAD = "payload:base.sha"
SOURCE_OPEN_PR = "open_pr:base.sha"
SOURCE_BRANCH_TIP = "api:branch_tip"
SOURCE_EXISTING_SNAPSHOT = "existing_snapshot"
SOURCE_UNRESOLVED = "unresolved"
SOURCE_NOT_APPLICABLE = "not_applicable"
MISMATCH_REASON_BASELINE_ADVANCED = "baseline_advanced"

ERROR_NO_BASE_SHA = "no_base_sha"
ERROR_TARGET_BRANCH_UNRESOLVED = "target_branch_unresolved"
ERROR_TARGET_BRANCH_NOT_FOUND = "target_branch_not_found"
ERROR_VCS_UNREACHABLE = "vcs_unreachable"
ERROR_REPO_NOT_FOUND = "repo_not_found"

ERROR_NO_ASSOCIATED_PR = "no_associated_pr"
ERROR_PR_BASE_MISSING = "pr_base_missing"
ERROR_VCS = "vcs_error"

_VCS_ERROR_CODES = frozenset({
    "vcs_unreachable", "repo_not_found", "vcs_error",
    "pr_query_failed", "open_pr_precheck_failed",
    "no_repo_token", "issue_ref_filter_unavailable",
})


def classify_base_sha_error(low_error: str, *, has_associated_pr: bool) -> str:
    code = str(low_error or "").strip().split(":", 1)[0].strip().lower()
    if code == ERROR_TARGET_BRANCH_UNRESOLVED and not has_associated_pr:
        return ERROR_TARGET_BRANCH_UNRESOLVED
    if code in _VCS_ERROR_CODES:
        return ERROR_VCS
    if has_associated_pr:
        return ERROR_PR_BASE_MISSING
    return ERROR_NO_ASSOCIATED_PR

def same_commit(left: str, right: str) -> bool:
    a = str(left or "").strip().lower()
    b = str(right or "").strip().lower()
    if len(a) < MIN_SHA_LEN or len(b) < MIN_SHA_LEN:
        return False
    if a == b:
        return True
    if len(a) <= len(b):
        return b.startswith(a)
    return a.startswith(b)


def snapshot_fields(base_sha: str, base_ref: str = "",
                    source: str = SOURCE_API, resolved_at: str = "") -> dict:
    sha = str(base_sha or "").strip()
    at = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    out = {
        SNAPSHOT_FIELD: sha,
        SNAPSHOT_SOURCE_FIELD: (str(source or "").strip() or SOURCE_API)
        if sha else SOURCE_UNRESOLVED,
        SNAPSHOT_AT_FIELD: at if sha else "",
    }
    ref = str(base_ref or "").strip()
    if ref:
        out[SNAPSHOT_REF_FIELD] = ref
    if not sha:
        out[SNAPSHOT_ERROR_FIELD] = ERROR_NO_BASE_SHA
        out[SNAPSHOT_UNRESOLVED_FIELD] = True
    return out


def resolved_snapshot_fields(base_sha: str, base_ref: str = "",
                             source: str = SOURCE_API, resolved_at: str = "") -> dict:
    out = snapshot_fields(base_sha, base_ref, source, resolved_at)
    if str(base_sha or "").strip():
        out[SNAPSHOT_ERROR_FIELD] = ""
        out[SNAPSHOT_UNRESOLVED_FIELD] = False
    return out


def not_applicable_snapshot_fields(base_ref: str = "",
                                   resolved_at: str = "") -> dict:
    at = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    return {
        SNAPSHOT_FIELD: "",
        SNAPSHOT_REF_FIELD: str(base_ref or "").strip(),
        SNAPSHOT_SOURCE_FIELD: SOURCE_NOT_APPLICABLE,
        SNAPSHOT_AT_FIELD: at,
        SNAPSHOT_ERROR_FIELD: "",
        SNAPSHOT_UNRESOLVED_FIELD: False,
        SNAPSHOT_NOT_APPLICABLE_FIELD: True,
    }


def _card_has_pr_anchor(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    raw = str(payload.get("pr_number") if payload.get("pr_number") is not None else "")
    raw = raw.strip().lstrip("#")
    if raw and raw != "0":
        return True
    for key in ("pull_request", "merge_request"):
        obj = payload.get(key)
        if isinstance(obj, dict) and str(obj.get("number") or "").strip():
            return True
    return False


def is_applicable_card(agent_name: str, payload) -> bool:
    if _card_has_pr_anchor(payload):
        return True
    return str(agent_name or "").strip().lower() == "coding"


def target_base_sha_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in (SNAPSHOT_FIELD, "base_sha", "target_base"):
        val = str(payload.get(key) or "").strip()
        if len(val) >= MIN_SHA_LEN:
            return val
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if isinstance(pr_obj, dict):
        base = pr_obj.get("base") if isinstance(pr_obj.get("base"), dict) else {}
        target = pr_obj.get("target") if isinstance(pr_obj.get("target"), dict) else {}
        for val in (base.get("sha"), target.get("sha"), pr_obj.get("base_sha")):
            s = str(val or "").strip()
            if len(s) >= MIN_SHA_LEN:
                return s
    obj_attrs = payload.get("object_attributes") or {}
    if isinstance(obj_attrs, dict):
        for val in (obj_attrs.get("target_branch_sha"), obj_attrs.get("base_sha")):
            s = str(val or "").strip()
            if len(s) >= MIN_SHA_LEN:
                return s
    return ""


def target_base_ref_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    val = str(payload.get(SNAPSHOT_REF_FIELD) or payload.get("target_branch") or "").strip()
    if val:
        return val
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if isinstance(pr_obj, dict):
        base = pr_obj.get("base") if isinstance(pr_obj.get("base"), dict) else {}
        target = pr_obj.get("target") if isinstance(pr_obj.get("target"), dict) else {}
        for v in (base.get("ref"), target.get("ref"), pr_obj.get("target_branch"),
                  pr_obj.get("base_branch")):
            s = str(v or "").strip()
            if s:
                return s
    return ""


def non_ff_basis(payload) -> str:
    return target_base_sha_from_payload(payload)


def detect_mismatch(snapshot_sha: str, live_sha: str) -> dict:
    snap = str(snapshot_sha or "").strip()
    live = str(live_sha or "").strip()
    if not snap or not live:
        return {"mismatch": False, "reason": "", "snapshot": snap, "live": live}
    if same_commit(snap, live):
        return {"mismatch": False, "reason": "", "snapshot": snap, "live": live}
    return {"mismatch": True, "reason": MISMATCH_REASON_BASELINE_ADVANCED,
            "snapshot": snap, "live": live}


def mark_base_sha_mismatch(payload: dict | None, snapshot_sha: str, live_sha: str,
                           *, at: str = "", redispatch: bool = True) -> dict:
    stamp = str(at or "").strip() or datetime.now(timezone.utc).isoformat()
    fields = {
        MISMATCH_FIELD: True,
        MISMATCH_SNAPSHOT_FIELD: str(snapshot_sha or "").strip(),
        MISMATCH_LIVE_FIELD: str(live_sha or "").strip(),
        MISMATCH_REASON_FIELD: MISMATCH_REASON_BASELINE_ADVANCED,
        MISMATCH_AT_FIELD: stamp,
        REDISPATCH_FIELD: bool(redispatch),
    }
    if isinstance(payload, dict):
        payload.update(fields)
    log.warning("base_sha_mismatch snapshot={} live={} reason={} redispatch={}".format(
        (fields[MISMATCH_SNAPSHOT_FIELD] or "-")[:12],
        (fields[MISMATCH_LIVE_FIELD] or "-")[:12],
        fields[MISMATCH_REASON_FIELD], fields[REDISPATCH_FIELD]))
    return fields


def clear_base_sha_mismatch(payload: dict, persisted: dict | None = None) -> dict:
    persisted = persisted if isinstance(persisted, dict) else {}
    had = bool(payload.get(MISMATCH_FIELD) or persisted.get(MISMATCH_FIELD))
    if not had:
        return {}
    audit = (str(payload.get(MISMATCH_SNAPSHOT_FIELD) or "").strip()
             or str(persisted.get(MISMATCH_SNAPSHOT_FIELD) or "").strip())
    cleared = {
        MISMATCH_FIELD: False,
        MISMATCH_LIVE_FIELD: "",
        MISMATCH_REASON_FIELD: "",
        MISMATCH_AT_FIELD: "",
        REDISPATCH_FIELD: False,
    }
    if audit:
        cleared[MISMATCH_SNAPSHOT_FIELD] = audit
    if isinstance(payload, dict):
        payload.update(cleared)
    return cleared


def evaluate_non_ff(snapshot_base: str, head_sha: str, is_ancestor) -> dict:
    base = str(snapshot_base or "").strip()
    head = str(head_sha or "").strip()
    if not base or not head:
        return {"passed": None, "basis": base, "reason": "no_base_snapshot"}
    try:
        ok = is_ancestor(base, head)
    except Exception as e:
        return {"passed": None, "basis": base, "reason": f"ancestor_check_failed: {e}"}
    if ok is None:
        return {"passed": None, "basis": base, "reason": "ancestor_check_unresolved"}
    return {
        "passed": bool(ok),
        "basis": base,
        "reason": ("head_descends_from_base_snapshot" if ok
                   else "head_not_descendant_of_base_snapshot"),
    }


def evaluate_conflict(snapshot_base: str, live_base: str) -> dict:
    mm = detect_mismatch(snapshot_base, live_base)
    basis = str(snapshot_base or "").strip()
    return {
        "basis": basis,
        "mismatch": bool(mm["mismatch"]),
        "reason": (MISMATCH_REASON_BASELINE_ADVANCED if mm["mismatch"]
                   else ("base_snapshot_aligned" if mm["snapshot"] else "no_base_snapshot")),
    }
