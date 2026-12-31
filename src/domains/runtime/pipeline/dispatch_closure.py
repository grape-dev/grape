from __future__ import annotations

import re

DECISION_PROCEED = "proceed"
DECISION_FAIL = "fail"
DECISION_SKIP = "skip"

PHASE_PRECHECK = "precheck"
PHASE_NODE_CHECK = "node_check"
PHASE_SCENE_ROUTING = "scene_routing"
PHASE_BASE_SHA_CHECK = "base_sha_check"
PHASE_ISSUE_LEASE = "issue_lease"

REASON_TARGET_BASE_SHA_UNRESOLVED = "target_base_sha_unresolved"
REASON_DUPLICATE_DISPATCH_INFLIGHT = "duplicate_dispatch_inflight"

DISPATCH_RECEIPT_PAYLOAD_KEY = "dispatch_receipt"

RECEIPT_ACCEPTED = "accepted"
RECEIPT_DISPATCHED = "dispatched"
RECEIPT_PICKED = "picked"
RECEIPT_STARTED = "started"
RECEIPT_FAILED = "failed"
RECEIPT_STATES = (
    RECEIPT_ACCEPTED,
    RECEIPT_DISPATCHED,
    RECEIPT_PICKED,
    RECEIPT_STARTED,
    RECEIPT_FAILED,
)

DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_DELAYS = (30, 120)

FAILURE_LAYER_INFRA = "infra"
FAILURE_LAYER_BUSINESS = "business"

_INFRA_RE = re.compile(
    r"sandbox[_\s-]?evict|sigkill|killed_by[=:\s]*sigkill|"
    r"\boom\b|oom[_\s-]?killed|out\s+of\s+memory|"
    r"executor[_\s]*unreachable|dispatch[_\s]*unreachable|执行器不可达",
    re.IGNORECASE,
)

_OPENING_ONLY_RE = re.compile(
    r"^\s*(?:ok(?:ay)?[,.!]?\s*)?(?:"
    r"i(?:'ll| will| am going to|'m going to)|let me|let's|"
    r"i(?:'m| am) (?:going to|starting|reading)|first[, ]|to start|"
    r"i will start|i will begin|starting with|begin by"
    r")\b",
    re.IGNORECASE,
)
_OPENING_ONLY_CN_PREFIXES = (
    "我会", "我先", "让我", "首先", "现在开始", "现在先",
    "接下来先", "好的，我", "好的,我", "先看",
)


def decision_proceed(phase: str = "") -> dict:
    return {"decision": DECISION_PROCEED, "proceed": True,
            "reason": "", "phase": phase or ""}


def decision_fail(reason: str, phase: str) -> dict:
    return {"decision": DECISION_FAIL, "proceed": False,
            "reason": str(reason or "").strip()[:300], "phase": phase or ""}


def decision_skip(reason: str, phase: str = "") -> dict:
    return {"decision": DECISION_SKIP, "proceed": False,
            "reason": str(reason or "").strip()[:300], "phase": phase or ""}


def is_blocking(decision: dict | str) -> bool:
    value = decision.get("decision") if isinstance(decision, dict) else decision
    return str(value or "") in (DECISION_FAIL, DECISION_SKIP)


def must_emit_failed(decision: dict | str) -> bool:
    return is_blocking(decision)


def decision_from_scene_check(check: dict | None) -> dict:
    check = check or {}
    prefix = str(check.get("prefix") or "")
    if not prefix:
        return decision_proceed()
    if check.get("ok"):
        return decision_proceed(PHASE_NODE_CHECK)
    if not check.get("scene_found"):
        return decision_fail(
            f"场景 {check.get('scene_id') or '-'} 未登记或读取失败，无法确认节点链",
            PHASE_SCENE_ROUTING)
    missing = [str(x) for x in (check.get("missing") or [])]
    return decision_fail(
        f"任务类型 [{prefix}] 缺少必要节点 {', '.join(missing) or '-'}",
        PHASE_NODE_CHECK)


def evaluate_target_base_sha_gate(payload: dict | None, *, agent_name: str = "") -> dict:
    from src.kernel.delivery_mode import (
        DELIVERY_MODE_CODE_PR, delivery_mode_from_payload,
    )
    from src.kernel.sha_snapshot import (
        EMPTY_REPO_FIELD, ERROR_TARGET_BRANCH_UNRESOLVED, SNAPSHOT_ERROR_FIELD,
        SNAPSHOT_FIELD, SNAPSHOT_NOT_APPLICABLE_FIELD, SNAPSHOT_REF_FIELD,
        SNAPSHOT_UNRESOLVED_FIELD,
    )

    p = payload if isinstance(payload, dict) else {}
    # Issue #7722：空仓是无引用合法初始态，不属于基线解析失败，放行。
    if bool(p.get(EMPTY_REPO_FIELD)):
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    sha = str(p.get(SNAPSHOT_FIELD) or "").strip()
    if sha or not bool(p.get(SNAPSHOT_UNRESOLVED_FIELD)):
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    if bool(p.get(SNAPSHOT_NOT_APPLICABLE_FIELD)):
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    mode = delivery_mode_from_payload(p)
    if mode and mode != DELIVERY_MODE_CODE_PR:
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    if str(agent_name or "").strip().lower() != "coding":
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    err = str(p.get(SNAPSHOT_ERROR_FIELD) or "").strip()
    if err == ERROR_TARGET_BRANCH_UNRESOLVED:
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    ref = str(p.get(SNAPSHOT_REF_FIELD) or "").strip()
    decision = decision_fail(
        f"{REASON_TARGET_BASE_SHA_UNRESOLVED}: target_base_ref={ref or '-'} "
        f"error={err or '-'} agent={agent_name or '-'}", PHASE_BASE_SHA_CHECK)
    decision["reason_code"] = REASON_TARGET_BASE_SHA_UNRESOLVED
    return decision


def evaluate_issue_dispatch_lease(inflight: dict | None, *,
                                  lease_key: str = "") -> dict:
    if not isinstance(inflight, dict) or not inflight:
        return decision_proceed(PHASE_ISSUE_LEASE)
    seq = int(inflight.get("seq") or 0)
    decision = decision_skip(
        f"{REASON_DUPLICATE_DISPATCH_INFLIGHT}: existing_seq={seq} "
        f"status={inflight.get('status') or '-'} lease={lease_key or '-'}",
        PHASE_ISSUE_LEASE)
    decision["reason_code"] = REASON_DUPLICATE_DISPATCH_INFLIGHT
    decision["existing_seq"] = seq
    decision["existing_event"] = inflight
    return decision


def receipt_idempotency_key(issue: str, target_node: str, event_seq: int) -> str:
    return f"dispatch:{str(issue or '').strip()}:{str(target_node or '').strip()}:{int(event_seq or 0)}"


def build_dispatch_receipt(state: str, *, issue: str = "", target_node: str = "",
                           event_seq: int = 0, error_class: str = "",
                           reason: str = "", at: str = "") -> dict:
    _state = str(state or "").strip()
    if _state not in RECEIPT_STATES:
        _state = RECEIPT_FAILED
    out = {
        "state": _state,
        "issue": str(issue or ""),
        "target_node": str(target_node or ""),
        "event_seq": int(event_seq or 0),
        "idempotency_key": receipt_idempotency_key(issue, target_node, event_seq),
    }
    if at:
        out["at"] = str(at)
    if _state == RECEIPT_FAILED:
        out["error_class"] = str(error_class or FAILURE_LAYER_BUSINESS)
        out["reason"] = str(reason or "")[:300]
    return out


def retry_delay_seconds(attempt: int, delays=DEFAULT_RETRY_DELAYS) -> int:
    seq = tuple(int(x) for x in delays) or DEFAULT_RETRY_DELAYS
    idx = max(0, int(attempt or 1) - 1)
    return seq[min(idx, len(seq) - 1)]


def plan_dispatch_retry(attempt: int, *, has_active_event: bool = False,
                        max_retries: int = DEFAULT_MAX_RETRIES,
                        delays=DEFAULT_RETRY_DELAYS) -> dict:
    done = int(attempt or 0)
    if has_active_event:
        return {"retry": False, "reason": "target_active_event", "attempt": done}
    if done >= int(max_retries):
        return {"retry": False, "reason": "exhausted", "attempt": done}
    nxt = done + 1
    return {"retry": True, "attempt": nxt, "max_retries": int(max_retries),
            "delay_seconds": retry_delay_seconds(nxt, delays)}


def is_opening_only(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if not (_OPENING_ONLY_RE.match(raw)
            or raw.startswith(_OPENING_ONLY_CN_PREFIXES)):
        return False
    evidence = re.search(
        r"(已|完成|提交|推送|修改|结论|done|completed|committed|pushed|created pr|"
        r"pull request|https?://)", raw, re.IGNORECASE)
    return evidence is None


def classify_dispatch_failure_layer(exit_code=None, error_text: str = "", cause: str = "",
                                    error_class: str = "",
                                    failure_info: dict | None = None) -> dict:
    info = failure_info if isinstance(failure_info, dict) else {}
    _cause = str(cause or info.get("cause") or "").strip().lower()
    _class = str(error_class or info.get("error_class") or "").strip().lower()
    _text = " ".join(str(x or "") for x in (
        error_text, info.get("reason"), info.get("message"), info.get("error_type"))).lower()
    try:
        _code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        _code = None
    _infra = False
    _detail = ""
    if _code == -9:
        _infra, _detail = True, "sigkill"
    elif _cause in ("sandbox_evict", "sigkill", "oom_killed", "host_shutdown"):
        _infra, _detail = True, _cause
    elif _class in ("infra", "infra_transient") or _class.startswith(
            ("dispatch_unreachable", "executor_unreachable")):
        _infra, _detail = True, _class
    else:
        _match = _INFRA_RE.search(_text)
        if _match:
            _infra, _detail = True, _match.group(0)
    if not _infra:
        _detail = _class or "business_failure"
    return {
        "layer": FAILURE_LAYER_INFRA if _infra else FAILURE_LAYER_BUSINESS,
        "detail": _detail,
        "redispatch": _infra,
        "alert": _infra,
    }


def is_infra_failure(layer: dict | str) -> bool:
    value = layer.get("layer") if isinstance(layer, dict) else layer
    return str(value or "") == FAILURE_LAYER_INFRA