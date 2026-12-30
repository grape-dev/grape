FAILURE_CODE_EGRESS_BLOCKED = "EGRESS_BLOCKED"
FAILURE_CODE_SERVER_URL_DEGRADED = "SERVER_URL_DEGRADED"
FAILURE_CODE_SERVER_URL_MISSING = "SERVER_URL_MISSING"
FAILURE_CODE_SILENT_TIMEOUT = "SILENT_TIMEOUT"
FAILURE_CODE_NO_PROGRESS = "NO_PROGRESS"
FAILURE_CODE_LLM_WAF_BLOCKED = "LLM_WAF_BLOCKED"
FAILURE_CODE_LLM_AUTH_FAILED = "LLM_AUTH_FAILED"
FAILURE_CODE_AGENT_EMPTY_DELIVERY = "AGENT_EMPTY_DELIVERY"
FAILURE_CODE_SANDBOX_CREATE = "SANDBOX_CREATE_FAILED"
FAILURE_CODE_SANDBOX_RECYCLE = "SANDBOX_RECYCLE_FAILED"
FAILURE_CODE_BIZ_FAIL = "BIZ_FAIL"

LAYER_SANDBOX_LIFECYCLE = "sandbox_lifecycle"
LAYER_EGRESS = "egress"
LAYER_DISPATCH_PROBE = "dispatch_probe"
LAYER_EXECUTOR_TIMEOUT = "executor_timeout"
LAYER_MODEL_WAF = "model_waf"
LAYER_MODEL_AUTH = "model_auth"
LAYER_AGENT_DELIVERY = "agent_delivery"
LAYER_BUSINESS_FAILURE = "business_failure"
LAYER_OTHER = "other"

_CODE_TO_LAYER = {
    FAILURE_CODE_EGRESS_BLOCKED: LAYER_EGRESS,
    "egress_blocked": LAYER_EGRESS,
    "SKILL_MATERIALIZE_FAILED": LAYER_EGRESS,
    "skill_materialize_failed": LAYER_EGRESS,
    FAILURE_CODE_SERVER_URL_DEGRADED: LAYER_DISPATCH_PROBE,
    "server_url_degraded": LAYER_DISPATCH_PROBE,
    FAILURE_CODE_SERVER_URL_MISSING: LAYER_DISPATCH_PROBE,
    "server_url_missing": LAYER_DISPATCH_PROBE,
    FAILURE_CODE_SILENT_TIMEOUT: LAYER_EXECUTOR_TIMEOUT,
    "silent_timeout": LAYER_EXECUTOR_TIMEOUT,
    FAILURE_CODE_NO_PROGRESS: LAYER_EXECUTOR_TIMEOUT,
    "no_progress": LAYER_EXECUTOR_TIMEOUT,
    "TASK_TIMEOUT": LAYER_EXECUTOR_TIMEOUT,
    "NO_PROGRESS_FAILED": LAYER_EXECUTOR_TIMEOUT,
    FAILURE_CODE_LLM_WAF_BLOCKED: LAYER_MODEL_WAF,
    "llm_waf_blocked": LAYER_MODEL_WAF,
    FAILURE_CODE_LLM_AUTH_FAILED: LAYER_MODEL_AUTH,
    "llm_auth_failed": LAYER_MODEL_AUTH,
    FAILURE_CODE_AGENT_EMPTY_DELIVERY: LAYER_AGENT_DELIVERY,
    "agent_empty_delivery": LAYER_AGENT_DELIVERY,
    "RESULT_EMPTY_DELIVERY": LAYER_AGENT_DELIVERY,
    "DELIVERY_UNVERIFIED": LAYER_AGENT_DELIVERY,
    "empty_output": LAYER_AGENT_DELIVERY,
    FAILURE_CODE_BIZ_FAIL: LAYER_BUSINESS_FAILURE,
    "biz_fail": LAYER_BUSINESS_FAILURE,
    FAILURE_CODE_SANDBOX_CREATE: LAYER_SANDBOX_LIFECYCLE,
    "sandbox_create_failed": LAYER_SANDBOX_LIFECYCLE,
    FAILURE_CODE_SANDBOX_RECYCLE: LAYER_SANDBOX_LIFECYCLE,
    "sandbox_recycle_failed": LAYER_SANDBOX_LIFECYCLE,
}

ANOMALY_NONE = "none"
ANOMALY_EGRESS_BLOCKED_NO_DETAIL = "egress_blocked_no_detail"
ANOMALY_UNKNOWN_TERMINATION_MISREPORT = "unknown_termination_misreport"
_DETAIL_KEYS = (
    "diagnostics", "error_frames", "endpoint", "candidate", "error_type", "attempts",
    "window_sec", "error_kind", "error_source", "sandbox_id", "waf_event_id",
    "heartbeat_interval", "heartbeat_age",
)

_TEXT_HINTS = (
    (LAYER_EGRESS, ("egress_blocked", "skill materialize failed", "obs upload failed")),
    (LAYER_DISPATCH_PROBE, ("server_url_degraded", "server_url_missing", "业务 API 基址")),
    (LAYER_EXECUTOR_TIMEOUT, ("silent timeout", "task timed out", "no_progress")),
    (LAYER_MODEL_WAF, ("llm_waf_blocked", "cloudwaf", "block-event-id", "访问被拦截")),
    (LAYER_MODEL_AUTH, ("llm_auth_failed", "authentication failed")),
    (LAYER_AGENT_DELIVERY, ("empty delivery", "delivery unverified")),
    (LAYER_BUSINESS_FAILURE, ("insufficient balance", "account restricted")),
    (LAYER_SANDBOX_LIFECYCLE, ("no more resource", "sandbox recycle failed")),
)


def classify_task_failure_layer(error_code: str = "", error_text: str = "",
                                errors=None) -> str:
    code = str(error_code or "").strip()
    layer = _CODE_TO_LAYER.get(code) or _CODE_TO_LAYER.get(code.lower())
    if layer:
        return layer
    texts = [str(error_text or "")]
    for entry in (errors or []):
        if isinstance(entry, dict):
            for key in ("error_code", "message", "reason", "detail"):
                value = entry.get(key)
                if value is not None and str(value).strip():
                    texts.append(str(value))
        elif entry:
            texts.append(str(entry))
    lower = " ".join(texts).lower()
    for candidate, hints in _TEXT_HINTS:
        if any(hint in lower for hint in hints):
            return candidate
    return LAYER_OTHER


def detect_failure_anomaly(failure_layer: str = "", error_code: str = "",
                           error_text: str = "", errors=None) -> str:
    entries = list(errors or [])
    texts = [str(failure_layer or ""), str(error_code or ""), str(error_text or "")]
    has_detail = False
    for entry in entries:
        if isinstance(entry, dict):
            if any(entry.get(key) for key in _DETAIL_KEYS):
                has_detail = True
            for key in ("error_code", "message", "reason"):
                value = entry.get(key)
                if value is not None and str(value).strip():
                    texts.append(str(value))
        elif entry:
            texts.append(str(entry))
    lower = " ".join(texts).lower()
    if str(failure_layer or "") == LAYER_EGRESS or "egress_blocked" in lower:
        if not has_detail:
            return ANOMALY_EGRESS_BLOCKED_NO_DETAIL
    if "unknown_termination" in lower and (
            "silent_timeout" in lower or "silent timeout" in lower
            or str(failure_layer or "") == LAYER_EXECUTOR_TIMEOUT):
        return ANOMALY_UNKNOWN_TERMINATION_MISREPORT
    return ANOMALY_NONE