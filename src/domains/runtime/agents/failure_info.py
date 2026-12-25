from __future__ import annotations

import json
import os

from src.kernel.workspace_errors import (
    WorkspaceErrorCode as _WorkspaceErrorCode,
    capacity_errno_reason as _capacity_errno_reason,
)
from src.kernel.repo_archive import (
    FAILURE_CATEGORY_REPO_STATE,
    FAILURE_LAYER_EXECUTION_WRITE,
    REASON_ARCHIVED,
    REPO_ARCHIVED,
    REPO_ARCHIVED_ERROR_TYPE,
    classify_text as _classify_repo_archive_text,
    extract_request_id,
    recovery_guidance,
)
from src.domains.runtime.engine.timeout_policy import (
    ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE as _ROOT_CAUSE_NO_PROGRESS,
    TIMEOUT_SNAPSHOT_KEYS as _TIMEOUT_SNAPSHOT_KEYS,
    TIMEOUT_SNAPSHOT_NUMERIC_KEYS as _TIMEOUT_SNAPSHOT_NUMERIC_KEYS,
    ROOT_CAUSE_TIMEOUT as _ROOT_CAUSE_TIMEOUT,
    ROOT_CAUSE_ENGINE_DEATH as _ROOT_CAUSE_ENGINE_DEATH,
    ROOT_CAUSE_WORKER_DEATH as _ROOT_CAUSE_WORKER_DEATH,
    normalize_root_cause as _normalize_root_cause,
)


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        import logging
        logging.getLogger("devops-bot").warning(
            "invalid %s %r, fallback to %d", name, raw, default)
        return default


MAX_ERROR_TYPE = _env_int("GRAPE_FAILURE_INFO_MAX_ERROR_TYPE", 120)
MAX_PHASE = _env_int("GRAPE_FAILURE_INFO_MAX_PHASE", 40)
MAX_MESSAGE = _env_int("GRAPE_FAILURE_INFO_MAX_MESSAGE", 800)
MAX_ACTOR = _env_int("GRAPE_FAILURE_INFO_MAX_ACTOR", 200)
MAX_FIRST_FRAME = _env_int("GRAPE_FAILURE_INFO_MAX_FIRST_FRAME", 300)
MAX_MODULE = _env_int("GRAPE_FAILURE_INFO_MAX_MODULE", 300)
MAX_ENGINES = _env_int("GRAPE_FAILURE_INFO_MAX_ENGINES", 50)

_ATTRIBUTION_KEYS = ("module", "port", "first_frame")

_ROOT_CAUSE_SETTLE_CODES = frozenset({
    "TASK_TIMEOUT", "NO_PROGRESS_FAILED", "WORKER_OFFLINE",
})

_RETRY_TEXT_KEYS = ("error_class", "suggested_action", "action_label")

PHASE_LABELS = {
    "dispatch": "派发阶段",
    "prompt": "提示词构建阶段",
    "workspace": "工作区准备阶段",
    "delivery": "交付阶段",
    "execution": "执行阶段",
    "exception": "派发异常",
    "stream": "结果收尾阶段",
    "timeout": "执行超时",
    "terminated": "进程被终止",
    "completion_gate": "完成校验阶段",
    "stalled": "无进展挂起",
    "blocked_permission": "权限阻断",
    "recover": "孤儿任务回收",
    "cancelled": "人工终止",
    "unknown": "未知阶段",
}

DEFAULT_ERROR_TYPE = "UnclassifiedFailure"
DEFAULT_MESSAGE = "任务异常中断，未捕获到原始报错"

ENGINE_START_FAILURE_ERROR_TYPE = "EngineStartFailure"
ENGINE_START_FAILURE_MESSAGE = (
    "claimed but the engine session never started "
    "(runtime_session_id empty; the worker never spawned the engine process)"
)


def engine_start_failure_text(waited_seconds=None, threshold_seconds=None) -> str:
    text = ENGINE_START_FAILURE_MESSAGE
    if waited_seconds is not None and threshold_seconds is not None:
        text += f"; waited {int(max(waited_seconds, 0))}s >= {int(threshold_seconds)}s"
    return text


def claim_no_session_fail_seconds() -> int:
    return int(os.environ.get("CLAIM_NO_SESSION_FAIL_SECONDS", "90"))


def engine_never_started(runtime_session_id, last_message_at=None) -> bool:
    return (not str(runtime_session_id or "").strip()) \
        and not str(last_message_at or "").strip()
NO_PROGRESS_HANG = "NoProgressHang"
ERROR_KIND_NO_PROGRESS_HANG = "no_progress_hang"
ERROR_KIND_PROCESS_EXIT = "process_exit"
ERROR_KIND_MISSING_TASKS_COMPLETE = "missing_tasks_complete"

_TERMINAL_STALL_CODES = frozenset({
    "NO_PROGRESS", "NO_PROGRESS_FAILED", "NO_PROGRESS_EXHAUSTED", "STALL_DETECTED",
})
_STALL_DIAGNOSTIC_CODES = frozenset({
    "NO_PROGRESS_REQUEUE", "NO_PROGRESS_HEARTBEAT_ALIVE", "NO_PROGRESS_DISABLED",
    "NO_PROGRESS_REASONING_IDLE", "NO_PROGRESS_CHILD_ACTIVE",
})
_NO_PROGRESS_HINTS = (
    "no_progress", "no progress", "无进展", "stalled", "stall detected",
    "heartbeat alive",
)
_STALL_EVIDENCE_KEYS = (
    "silent_sec", "effective_silent_sec", "effective_progress_sec",
    "threshold", "threshold_sec", "last_effective_at", "heartbeat_at",
    "phase_chain", "reason", "stall_reason", "heartbeat_age", "progress_age",
    "requeues", "limit", "repeats", "tool", "step_fingerprint", "root_cause",
) + _TIMEOUT_SNAPSHOT_KEYS
ACTIVE_EVENT_STATUSES = (
    "pending", "queued", "dispatched", "running", "pending_self_report",
)

TERM_CAUSES = {
    "user_cancel": "用户取消",
    "task_timeout": "任务超时",
    "sandbox_evict": "沙箱/宿主驱逐",
    "unknown_termination": "未归因终止",
    "engine_crash": "引擎崩溃",
    "daemon_shutdown": "守护进程退出",
    "self_reported_error": "引擎自报错误",
    "completion_gate": "交付核实未通过",
}
_CAUSE_PHASE_ERROR_TYPE = {
    "user_cancel": ("cancelled", "CancelledByUser"),
    "task_timeout": ("timeout", "TimeoutError"),
    "sandbox_evict": ("terminated", "SandboxEvicted"),
    "unknown_termination": ("terminated", "UnknownTermination"),
    "engine_crash": ("execution", "EngineCrash"),
    "daemon_shutdown": ("terminated", "DaemonShutdown"),
    "self_reported_error": ("execution", "EngineReportedError"),
    "completion_gate": ("completion_gate", "DeliveryVerificationUnverified"),
}

_TIMEOUT_HINTS = ("timeout", "timed out", "超时", "returncode=124", "stopreason=timeout")
_TERMINATED_HINTS = ("sigkill", "sigterm", "killed", "被 kill", "被kill", "terminated",
                     "terminate", "shutdown", "进程被", "强制中止")
_CANCELLED_HINTS = ("用户手动终止", "人工终止", "cancelled", "canceled")
_DISPATCH_HINTS = ("dispatch", "派发", "入队", "no available engine", "engine offline")
_WORKSPACE_HINTS = ("workspace baseline mismatch", "workspace_unavailable",
                    "[workspace_unavailable]", "worktree_failed",
                    "git worktree 创建失败", "git worktree ensure failed")
_GENERIC_UPSTREAM_HINTS = ("unexpected server error",)

ERROR_SOURCE_TURN_ERROR = "turn_error"
ERROR_SOURCE_ENGINE_CLASSIFIED = "engine_classified"
ERROR_SOURCE_UNCLASSIFIED = "unclassified"
ERROR_SOURCE_PROCESS_EXIT = "process_exit"
ERROR_SOURCES = (ERROR_SOURCE_TURN_ERROR, ERROR_SOURCE_ENGINE_CLASSIFIED,
                 ERROR_SOURCE_UNCLASSIFIED, ERROR_SOURCE_PROCESS_EXIT)
MAX_PROGRESS = _env_int("GRAPE_FAILURE_INFO_MAX_PROGRESS", 800)

_ENGINE_CLASSIFIED_HINTS = (
    "context_window_exceeded",
    "context window exceeded",
    "exceeds the usable context window",
    "prompt is too long",
    "providererror",
)

_ENGINE_CLASSIFIED_CODES = frozenset({
    "contextwindowexceeded",
    "exceededcontextwindow",
    "prompttoolong",
    "providererror",
})
_STRUCTURED_ERROR_KEYS = ("error_code", "raw_type")

_SYNTHETIC_ERROR_HINTS = (
    "执行超时",
    "进程被 sigterm 终止",
    "jsonl ended without a terminal event",
    "terminate failed",
    " timed out",
    "exited rc=",
    "agent_logs tail",
    "suspected oom",
    "killed by sigkill (",
    "engine reported no error details",
)

_FAILURE_REASON_HINTS = (
    "失败", "错误", "异常", "超时", "中断", "终止", "崩溃", "拒绝", "不存在",
    "无法", "未完成", "不可用", "报错", "诊断",
    "error", "failed", "failure", "exception", "traceback", "timeout",
    "timed out", "killed", "sigterm", "sigkill", "terminated",
    "refused", "denied", "missing", "not found", "unavailable", "cancelled",
    "canceled", "abort", "crash",
)
WORKSPACE_SETUP_ERROR = "WorkspaceSetupError"
WORKSPACE_PHASE = "workspace"
CREDENTIAL_UNAVAILABLE_CODE = _WorkspaceErrorCode.CREDENTIAL_UNAVAILABLE.value
CREDENTIAL_UNAVAILABLE_ERROR_TYPE = "CredentialUnavailable"
DELIVERY_PHASE = "delivery"
DELIVERY_FAILED_ERROR_TYPE = "DeliveryFailed"
DELIVERY_FAILED_CODE = _WorkspaceErrorCode.DELIVERY_FAILED.value
_WORKSPACE_BASELINE_UNAVAILABLE_CODE = "WORKSPACE_BASELINE_UNAVAILABLE"
_WORKSPACE_BASELINE_MISMATCH_CODE = "WORKSPACE_BASELINE_MISMATCH"
_WORKSPACE_ERROR_CODES = frozenset((
    _WORKSPACE_BASELINE_UNAVAILABLE_CODE, _WORKSPACE_BASELINE_MISMATCH_CODE,
    CREDENTIAL_UNAVAILABLE_CODE,
    _WorkspaceErrorCode.GIT_DISK_FULL.value,
    _WorkspaceErrorCode.WORKSPACE_NO_SPACE.value))

PLATFORM_ROOT_CAUSES = frozenset({
    _ROOT_CAUSE_TIMEOUT, "dispatch", WORKSPACE_PHASE, "repo_state", DELIVERY_PHASE,
    _ROOT_CAUSE_ENGINE_DEATH, _ROOT_CAUSE_WORKER_DEATH, _ROOT_CAUSE_NO_PROGRESS,
})

PLATFORM_ERROR_TYPES = frozenset({
    "ProcessExitError", "ProcessKilled", "UnknownTermination",
    ENGINE_START_FAILURE_ERROR_TYPE, "MissingTasksComplete",
    "TimeoutError", "TimeoutKilled", NO_PROGRESS_HANG, "FakeCompletion",
    "DispatchError", WORKSPACE_SETUP_ERROR, "CREATE_TASK_FAILED",
    "SkillResolveError",
})

_DELIVERY_FAILURE_HINTS = (
    "failed to push some refs",
    "push failed",
    "push rejected",
    "non-fast-forward",
    "nonfastforward",
    "remote rejected",
    "unable to push",
)
_TERMINATION_SIGNAL_EXITS = frozenset((-15, -9))


def _is_real_termination(exit_code) -> bool:
    try:
        return int(exit_code) in _TERMINATION_SIGNAL_EXITS
    except (TypeError, ValueError):
        return False


def _error_code(value) -> str:
    if isinstance(value, dict):
        return str(value.get("error_code") or "").strip()
    s = str(value or "")
    for code in _WORKSPACE_ERROR_CODES:
        if f"error_code={code}" in s:
            return code
    return ""


def _structured_error_code(value) -> str:
    if isinstance(value, dict):
        return str(value.get("error_code") or "").strip()
    s = str(value or "")
    marker = "error_code="
    pos = s.find(marker)
    if pos < 0:
        return ""
    rest = s[pos + len(marker):].strip()
    return rest.split()[0].strip() if rest else ""


def is_workspace_stage_error(text) -> bool:
    if isinstance(text, dict):
        if _error_code(text) in _WORKSPACE_ERROR_CODES:
            return True
        text = text.get("message") or ""
    s = str(text or "")
    if not s:
        return False
    if _error_code(s) in _WORKSPACE_ERROR_CODES:
        return True
    if _capacity_errno_reason(s):
        return True
    try:
        from src.domains.runtime.engine.repogit import parse_baseline_error_text
        if parse_baseline_error_text(s):
            return True
    except Exception:
        pass
    return False


def is_credential_unavailable_error(text) -> bool:
    if isinstance(text, dict):
        if _error_code(text) == CREDENTIAL_UNAVAILABLE_CODE:
            return True
        text = text.get("message") or ""
    return _error_code(text) == CREDENTIAL_UNAVAILABLE_CODE


def is_delivery_stage_error(text) -> bool:
    if _structured_error_code(text) == DELIVERY_FAILED_CODE:
        return True
    if isinstance(text, dict):
        text = text.get("message") or ""
    lowered = str(text or "").lower()
    if not lowered:
        return False
    return any(hint in lowered for hint in _DELIVERY_FAILURE_HINTS)


def _workspace_stage_text(texts) -> str:
    for value in texts:
        if is_workspace_stage_error(value):
            if isinstance(value, dict):
                code = _error_code(value)
                message = str(value.get("message") or "")
                if code in _WORKSPACE_ERROR_CODES:
                    return f"error_code={code} {message}".strip()
                return message
            return str(value or "")
    return ""


def _delivery_stage_text(texts):
    for value in texts:
        if _structured_error_code(value) == DELIVERY_FAILED_CODE:
            return value if isinstance(value, dict) else str(value or "")
    return ""


def _real_signal_name(exit_code) -> str:
    if not _is_real_termination(exit_code):
        return ""
    return signal_name_for_exit(exit_code)


def _term_cause_text(message: str, exit_code=None, cause_label: str = "") -> str:
    real = _is_real_termination(exit_code)
    label = str(cause_label or "").strip() or parse_term_cause(message)
    if not label and real:
        label = infer_term_cause(exit_code, message)
    if not label:
        return _real_signal_name(exit_code)
    sig = _real_signal_name(exit_code)
    if sig:
        return f"{sig}(cause={label})"
    return f"cause={label}"


def _stage_override(message: str, exit_code=None, upstream: str = "") -> dict:
    cause = _term_cause_text(message, exit_code)
    if not upstream:
        upstream = infer_error_type(
            exit_code, classify_phase(exit_code, message, workspace_hint=False), message)
    out = {"error_type": WORKSPACE_SETUP_ERROR, "phase": WORKSPACE_PHASE}
    if upstream and upstream != WORKSPACE_SETUP_ERROR:
        out["upstream_error_type"] = upstream
    if cause:
        out["cause"] = cause
    return out


def _resolve_attribution(message: str, exit_code=None, *, cause_label: str = "",
                         upstream: str = "", phase: str = "", error_type: str = "",
                         stage_text: str = "", full_cause: bool = False):
    upstream = upstream or ""
    if cause_label in TERM_CAUSES:
        _phase = phase or _CAUSE_PHASE_ERROR_TYPE[cause_label][0]
        _etype = error_type or _CAUSE_PHASE_ERROR_TYPE[cause_label][1]
        if _is_real_termination(exit_code):
            if full_cause:
                cause_text = build_term_cause_text(cause_label, exit_code)
            else:
                cause_text = _term_cause_text("", exit_code, cause_label=cause_label)
            if not upstream:
                upstream = infer_error_type(
                    exit_code, classify_phase(exit_code, message), message)
        else:
            cause_text = f"cause={cause_label}"
        return _phase, _etype, upstream, cause_text
    if is_credential_unavailable_error(stage_text or message):
        return WORKSPACE_PHASE, CREDENTIAL_UNAVAILABLE_ERROR_TYPE, upstream, ""
    if is_workspace_stage_error(stage_text or message):
        stage = _stage_override(stage_text or message, exit_code, upstream=upstream)
        return (stage["phase"], stage["error_type"],
                stage.get("upstream_error_type", upstream), stage.get("cause", ""))
    if is_repo_archived_error(stage_text or message):
        _cause = (_term_cause_text(message, exit_code)
                  if _is_real_termination(exit_code) else "")
        return "execution", REPO_ARCHIVED_ERROR_TYPE, upstream, _cause
    if is_delivery_stage_error(stage_text or message):
        return DELIVERY_PHASE, DELIVERY_FAILED_ERROR_TYPE, upstream, ""
    _phase = phase or classify_phase(exit_code, message)
    _etype = error_type or infer_error_type(exit_code, _phase, message)
    cause_text = _term_cause_text(message, exit_code) if _is_real_termination(exit_code) else ""
    return _phase, _etype, upstream, cause_text


def classify_root_cause(info) -> str:
    data = info if isinstance(info, dict) else parse_failure_info(info)
    if not data:
        return ""
    _explicit = _normalize_root_cause(data.get("root_cause"))
    if _explicit:
        return _explicit
    error_type = str(data.get("error_type") or "")
    phase = str(data.get("phase") or "")
    if (str(data.get("completion_reason") or "") == "timeout"
            or str(data.get("finish_reason") or "") == "timeout"
            or phase == "timeout"):
        return "timeout"
    if error_type == REPO_ARCHIVED_ERROR_TYPE or data.get("repo_state_fault"):
        return "repo_state"
    if error_type == WORKSPACE_SETUP_ERROR or phase == WORKSPACE_PHASE:
        return "workspace"
    if error_type in ("WorkspaceBaselineError", "WorkspaceBaselineUnavailableError"):
        return "workspace"
    if error_type == DELIVERY_FAILED_ERROR_TYPE or phase == DELIVERY_PHASE:
        return "delivery"
    if error_type == "DispatchError" or phase in ("dispatch", "prompt", "exception"):
        return "dispatch"
    return "engine"


def is_generic_upstream_error(text) -> bool:
    lowered = str(text or "").lower()
    return any(hint in lowered for hint in _GENERIC_UPSTREAM_HINTS)


def _clip(value, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


_SESSION_ID_MASK_UNDECIDED = "<undecided>"
_SESSION_ID_MASK_HEAD = _SESSION_ID_MASK_UNDECIDED
_SESSION_ID_MASK_TAIL = _SESSION_ID_MASK_UNDECIDED
_SESSION_ID_MASK_PLACEHOLDER = "…"


def _mask_session_id(session_id) -> str:
    s = str(session_id or "").strip()
    if not s:
        return ""
    if _SESSION_ID_MASK_PLACEHOLDER in s:
        return s
    head, tail = _SESSION_ID_MASK_HEAD, _SESSION_ID_MASK_TAIL
    if not isinstance(head, int) or not isinstance(tail, int):
        return _SESSION_ID_MASK_PLACEHOLDER
    visible = head + tail
    if head < 0 or tail < 0 or visible <= 0 or len(s) < 2 * visible:
        return _SESSION_ID_MASK_PLACEHOLDER
    return (f"{s[:head]}{_SESSION_ID_MASK_PLACEHOLDER}"
            f"{s[-tail:] if tail else ''}")


_ENGINE_DETAIL_KEYS = ("engine_id", "engine_name", "bucket",
                       "engine_device", "engine_instance")


def _sanitize_engines(items) -> list:
    if not isinstance(items, list):
        return []
    out = []
    for it in items[:MAX_ENGINES]:
        if not isinstance(it, dict):
            continue
        rec = {}
        for key in _ENGINE_DETAIL_KEYS:
            val = it.get(key)
            if val is None:
                continue
            if isinstance(val, int) and not isinstance(val, bool):
                rec[key] = val
            else:
                text = _clip(val, MAX_ACTOR)
                if text:
                    rec[key] = text
        if rec:
            out.append(rec)
    return out


def looks_like_failure_reason(text) -> bool:
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(hint in lowered for hint in _FAILURE_REASON_HINTS)


def _error_entry_text(entry) -> str:
    if isinstance(entry, dict):
        try:
            from src.domains.runtime.agents.termination_attribution import (
                ATTRIBUTION_ERROR_CODE)
            if str(entry.get("error_code") or "") == ATTRIBUTION_ERROR_CODE:
                return ""
        except Exception:
            pass
        for key in ("message", "reason", "error", "detail"):
            val = entry.get(key)
            if val is not None and str(val).strip():
                return str(val)
        for key in _STRUCTURED_ERROR_KEYS:
            val = entry.get(key)
            if val is not None and str(val).strip():
                return str(val)
        return ""
    return str(entry or "")


def _normalize_code(value) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _structured_error_source(entry) -> str:
    if not isinstance(entry, dict):
        return ""
    for key in _STRUCTURED_ERROR_KEYS:
        code = _normalize_code(entry.get(key))
        if code and code in _ENGINE_CLASSIFIED_CODES:
            return ERROR_SOURCE_ENGINE_CLASSIFIED
    return ""


def _is_synthetic_error_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(hint in low for hint in _SYNTHETIC_ERROR_HINTS)


def _entry_segments(entry):
    import re as _re
    text = _error_entry_text(entry).strip()
    if not text:
        return []
    if not _is_synthetic_error_text(text):
        return [text]
    segments = [s.strip() for s in _re.split(r"[;；]\s*", text)]
    segments = [s for s in segments if s]
    return segments or [text]


def _first_hand_candidates(error_frames):
    for entry in (error_frames or []):
        for text in _entry_segments(entry):
            yield text, entry


def _error_list_candidates(errors):
    for entry in (errors or []):
        for text in _entry_segments(entry):
            yield text, entry


def _all_candidates(error_frames, errors):
    yield from _first_hand_candidates(error_frames)
    yield from _error_list_candidates(errors)


def _error_source_for(text: str, entry=None) -> str:
    structured = _structured_error_source(entry)
    if structured:
        return structured
    lowered = str(text or "").lower()
    if any(hint in lowered for hint in _ENGINE_CLASSIFIED_HINTS):
        return ERROR_SOURCE_ENGINE_CLASSIFIED
    if looks_like_failure_reason(text):
        return ERROR_SOURCE_TURN_ERROR
    return ERROR_SOURCE_UNCLASSIFIED


_SOURCE_RANK = {
    ERROR_SOURCE_ENGINE_CLASSIFIED: 0,
    ERROR_SOURCE_TURN_ERROR: 1,
    ERROR_SOURCE_UNCLASSIFIED: 2,
}


def select_failure_evidence(error_frames=None, errors=None) -> dict:
    scored = []
    for index, (text, entry) in enumerate(_all_candidates(error_frames, errors)):
        source = _error_source_for(text, entry)
        rank = (1 if _is_synthetic_error_text(text) else 0,
                _SOURCE_RANK.get(source, len(_SOURCE_RANK)),
                index)
        scored.append((rank, text, source))
    if not scored:
        return {}
    scored.sort(key=lambda item: item[0])
    _, text, source = scored[0]
    return {"message": text, "error_source": source}


def process_exit_message(exit_code=None) -> str:
    if exit_code is None:
        return "任务失败：未捕获到错误帧，任务自述仅为进度叙述（已移入 progress 字段）"
    return (f"任务失败（exit_code={exit_code}）：未捕获到错误帧，"
            f"任务自述仅为进度叙述（已移入 progress 字段）")


def resolve_failure_message(*, error_frames=None, errors=None, result: str = "",
                            exit_code=None) -> dict:
    evidence = select_failure_evidence(error_frames, errors)
    text = str(result or "").strip()
    if evidence:
        message = evidence["message"]
        progress = _clip(text, MAX_PROGRESS) if text and text != message \
            and not looks_like_failure_reason(text) else ""
        return {"message": message, "error_source": evidence["error_source"],
                "progress": progress}
    if text and looks_like_failure_reason(text):
        return {"message": text, "error_source": ERROR_SOURCE_PROCESS_EXIT, "progress": ""}
    return {"message": process_exit_message(exit_code),
            "error_source": ERROR_SOURCE_PROCESS_EXIT,
            "progress": _clip(text, MAX_PROGRESS)}


_TRUE_TOKENS = {"true", "1", "yes", "y", "on"}
_FALSE_TOKENS = {"false", "0", "no", "n", "off"}


def _coerce_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        _v = value.strip().lower()
        if _v in _TRUE_TOKENS:
            return True
        if _v in _FALSE_TOKENS:
            return False
    return None


def classify_phase(exit_code=None, hint: str = "", *, workspace_hint: bool = True) -> str:
    text = str(hint or "").lower()
    if any(k in text for k in _TIMEOUT_HINTS):
        return "timeout"
    if workspace_hint and any(k in text for k in _WORKSPACE_HINTS):
        return "workspace"
    if any(k in text for k in _TERMINATED_HINTS):
        return "terminated"
    if any(k in text for k in _CANCELLED_HINTS):
        return "cancelled"
    try:
        code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        code = None
    if code == 124:
        return "timeout"
    if code is not None and code < 0:
        return "terminated"
    if any(k in text for k in _DISPATCH_HINTS):
        return "dispatch"
    return "execution"


def infer_error_type(exit_code=None, phase: str = "", hint: str = "") -> str:
    if phase == "timeout":
        return "TimeoutError"
    if phase == "terminated":
        return "ProcessKilled"
    if phase == "cancelled":
        return "CancelledByUser"
    if phase == "dispatch":
        return "DispatchError"
    if phase == "workspace":
        return "WorkspaceSetupError"
    if is_generic_upstream_error(hint):
        return "UpstreamServerError"
    text = str(hint or "").lower()
    if "timeout" in text or "超时" in text:
        return "TimeoutError"
    try:
        code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        code = None
    if code is not None and code != 0:
        return "ProcessExitError"
    return DEFAULT_ERROR_TYPE


def is_repo_archived_error(text) -> bool:
    if isinstance(text, dict):
        if str(text.get("error_code") or "") == REPO_ARCHIVED:
            return True
        text = text.get("message") or ""
    raw = str(text or "")
    if not raw:
        return False
    return bool(_classify_repo_archive_text(raw))


def _repo_archived_enrichment(message: str, *, error_code: str = "",
                              request_id: str = "", failure_layer: str = "",
                              failed_at: str = "", recovery: str = "",
                              reason: str = "") -> dict:
    _reason = (str(reason or "").strip()
               or _classify_repo_archive_text(message)
               or REASON_ARCHIVED)
    from datetime import datetime, timezone
    return {
        "error_type": REPO_ARCHIVED_ERROR_TYPE,
        "error_code": REPO_ARCHIVED,
        "reason": _reason,
        "failure_category": FAILURE_CATEGORY_REPO_STATE,
        "repo_state_fault": True,
        "failure_layer": failure_layer or FAILURE_LAYER_EXECUTION_WRITE,
        "request_id": str(request_id or "").strip() or extract_request_id(message),
        "failed_at": failed_at or datetime.now(timezone.utc).isoformat(),
        "recovery": recovery or recovery_guidance(_reason),
    }


def _message_attribution(message: str) -> dict:
    try:
        from src.kernel.assembly_selfcheck import extract_from_message
        return extract_from_message(message)
    except Exception:
        return {}


def _retry_fields(error_class: str = "", message: str = "", exit_code=None,
                  retryable=None, suggested_action: str = "",
                  action_label: str = "") -> dict:
    _ec = str(error_class or "").strip()
    _hints: dict = {}
    try:
        from src.domains.runtime.engine.transient_retry import (
            classify_for_failure_info, failure_hints)
        if _ec:
            _hints = failure_hints(_ec)
        else:
            _hints = classify_for_failure_info(exit_code, message)
            _ec = str(_hints.get("error_class") or "").strip()
    except Exception:
        _hints = {}
    _retryable = retryable if retryable is not None else _hints.get("retryable")
    _action = suggested_action or _hints.get("suggested_action", "")
    _label = action_label or _hints.get("action_label", "")
    out = {}
    if _ec:
        out["error_class"] = _clip(_ec, MAX_PHASE)
    if _retryable is not None:
        out["retryable"] = bool(_retryable)
    if _action:
        out["suggested_action"] = _clip(_action, MAX_PHASE)
    if _label:
        out["action_label"] = _clip(_label, MAX_PHASE)
    return out


def build_failure_info(*, error_type: str = "", phase: str = "", message: str = "",
                       runtime: str = "", agent: str = "", exit_code=None,
                       phase_label: str = "", module: str = "", port: str = "",
                       first_frame: str = "", error_code: str = "",
                       error_kind: str = "",
                       error_source: str = "", progress: str = "",
                       upstream_error_type: str = "", cause: str = "",
                       failure_category: str = "", failure_layer: str = "",
                       request_id: str = "", failed_at: str = "",
                       recovery: str = "", reason: str = "",
                       error_class: str = "", retryable=None,
                       suggested_action: str = "", action_label: str = "",
                       manual_redispatch_required: bool = False,
                       compensation_attempted: bool = False,
                       compensation_exhausted: bool = False,
                       suggested_command: str = "",
                       task_complete_calls=None, last_agent_message: str = "",
                       upstream_message: str = "",
                       sandbox_id=None, engines=None,
                       termination_signal: str = "", termination_source: str = "",
                       worker_context=None, recoverable=None,
                       gateway_name: str = "", disconnect_reason: str = "",
                       session_id: str = "", resume_outcome: str = "",
                       root_cause: str = "", worktree_archive=None,
                       timeout_snapshot=None) -> dict:
    _phase = _clip(phase, MAX_PHASE) or "unknown"
    _message = _clip(message, MAX_MESSAGE) or DEFAULT_MESSAGE
    _auto = _message_attribution(_message)
    _module = _clip(module or _auto.get("module", ""), MAX_MODULE)
    _port = _clip(port or _auto.get("port", ""), MAX_ACTOR)
    _frame = _clip(first_frame, MAX_FIRST_FRAME)
    info = {
        "error_type": _clip(error_type, MAX_ERROR_TYPE) or DEFAULT_ERROR_TYPE,
        "phase": _phase,
        "phase_label": _clip(phase_label, MAX_PHASE) or PHASE_LABELS.get(_phase, _phase),
        "message": _message,
        "runtime": _clip(runtime, MAX_ACTOR),
        "agent": _clip(agent, MAX_ACTOR),
        "sandbox_id": (_clip(sandbox_id, MAX_ACTOR) if sandbox_id not in (None, "") else None),
    }
    if _module:
        info["module"] = _module
    if _port:
        info["port"] = _port
    if _frame:
        info["first_frame"] = _frame
    _ec = _clip(error_code, MAX_ERROR_TYPE)
    if _ec:
        info["error_code"] = _ec
    _kind = _clip(error_kind, MAX_PHASE).lower()
    if _kind:
        info["error_kind"] = _kind
    _src = _clip(error_source, MAX_PHASE).lower()
    if _src:
        info["error_source"] = (_src if _src in ERROR_SOURCES else ERROR_SOURCE_PROCESS_EXIT)
    _progress = _clip(progress, MAX_PROGRESS)
    if _progress:
        info["progress"] = _progress
    _upstream = _clip(upstream_error_type, MAX_ERROR_TYPE)
    if _upstream and _upstream != info["error_type"]:
        info["upstream_error_type"] = _upstream
    if task_complete_calls is not None:
        try:
            info["task_complete_calls"] = int(task_complete_calls)
        except (TypeError, ValueError):
            import logging
            logging.getLogger("devops-bot").warning(
                "failure_info: invalid task_complete_calls %r, skipping", task_complete_calls)
    _last_msg = _clip(last_agent_message, MAX_MESSAGE)
    if _last_msg:
        info["last_agent_message"] = _last_msg
    _upstream_msg = _clip(upstream_message, MAX_MESSAGE)
    if _upstream_msg and _upstream_msg != info["message"]:
        info["upstream_message"] = _upstream_msg
    _cause = _clip(cause, MAX_MESSAGE)
    if _cause:
        info["cause"] = _cause
    if manual_redispatch_required:
        info["manual_redispatch_required"] = True
    if compensation_attempted:
        info["compensation_attempted"] = True
    if compensation_exhausted:
        info["compensation_exhausted"] = True
    _cmd = _clip(suggested_command, MAX_MESSAGE)
    if _cmd:
        info["suggested_command"] = _cmd
    if exit_code is not None:
        info["exit_code"] = exit_code
    if is_repo_archived_error(_message) or _ec == REPO_ARCHIVED:
        info.update(_repo_archived_enrichment(
            _message, error_code=_ec, request_id=request_id,
            failure_layer=failure_layer, failed_at=failed_at,
            recovery=recovery, reason=reason))
        _reason = _clip(reason, MAX_ERROR_TYPE)
        if _reason:
            info["reason"] = _reason
    else:
        _cat = _clip(failure_category, MAX_ERROR_TYPE)
        if _cat:
            info["failure_category"] = _cat
        _layer = _clip(failure_layer, MAX_PHASE)
        if _layer:
            info["failure_layer"] = _layer
        _rid = _clip(request_id, MAX_ACTOR)
        if _rid:
            info["request_id"] = _rid
        _fa = _clip(failed_at, MAX_ACTOR)
        if _fa:
            info["failed_at"] = _fa
        _rec = _clip(recovery, MAX_MESSAGE)
        if _rec:
            info["recovery"] = _rec
    info.update(_retry_fields(
        error_class=error_class, message=message, exit_code=exit_code,
        retryable=retryable, suggested_action=suggested_action,
        action_label=action_label))
    _engines = _sanitize_engines(engines)
    if _engines:
        info["engines"] = _engines
    _sig = _clip(termination_signal, MAX_ERROR_TYPE)
    if _sig:
        info["termination_signal"] = _sig
    _src = _clip(termination_source, MAX_PHASE)
    if _src:
        info["termination_source"] = _src
    if isinstance(worker_context, dict) and worker_context:
        ctx = {}
        _ver = _clip(worker_context.get("worker_version"), MAX_ACTOR)
        if _ver:
            ctx["worker_version"] = _ver
        if worker_context.get("upgrade_window") is not None:
            ctx["upgrade_window"] = bool(worker_context.get("upgrade_window"))
        if worker_context.get("oom_score") is not None:
            try:
                ctx["oom_score"] = int(worker_context.get("oom_score"))
            except (TypeError, ValueError):
                pass
        chain = worker_context.get("parent_chain")
        if isinstance(chain, list):
            from src.domains.runtime.agents.termination_attribution import (
                PARENT_CHAIN_DEPTH,
            )
            ctx["parent_chain"] = [_clip(c, MAX_ACTOR) for c in chain[:PARENT_CHAIN_DEPTH] if str(c or "").strip()]
        if ctx:
            info["worker_context"] = ctx
    if recoverable is not None:
        info["recoverable"] = bool(recoverable)
    _gw_name = _clip(gateway_name, MAX_ACTOR)
    if _gw_name:
        info["gateway_name"] = _gw_name
    _dc_reason = _clip(disconnect_reason, MAX_MESSAGE)
    if _dc_reason:
        info["disconnect_reason"] = _dc_reason
    _sess = _clip(_mask_session_id(session_id), MAX_ACTOR)
    if _sess:
        info["session_id"] = _sess
    _resume = _clip(resume_outcome, MAX_ACTOR)
    if _resume:
        info["resume_outcome"] = _resume
    _rc = _normalize_root_cause(root_cause)
    if _rc:
        info["root_cause"] = _rc
    _wa = _sanitize_worktree_archive(worktree_archive)
    if _wa:
        info["worktree_archive"] = _wa
    info.update(_normalize_timeout_snapshot(timeout_snapshot))
    return info


def _normalize_timeout_snapshot(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    _lep = _clip(raw.get("last_effective_progress_at"), MAX_ACTOR)
    if _lep:
        out["last_effective_progress_at"] = _lep
    _nodes_raw = raw.get("completed_nodes")
    if isinstance(_nodes_raw, list):
        _nodes = []
        for _node in _nodes_raw[:MAX_ENGINES]:
            _n = _clip(_node, MAX_ACTOR)
            if _n and _n not in _nodes:
                _nodes.append(_n)
        out["completed_nodes"] = _nodes
    for _key in _TIMEOUT_SNAPSHOT_NUMERIC_KEYS:
        _val = raw.get(_key)
        if _val is None:
            continue
        try:
            _num = int(float(_val))
        except (TypeError, ValueError):
            continue
        if _num >= 0:
            out[_key] = _num
    return out


def merge_timeout_snapshot(info: dict, raw) -> dict:
    if not isinstance(info, dict):
        return info
    _snapshot = _normalize_timeout_snapshot(raw)
    if _snapshot:
        info.update(_snapshot)
    return info


def _sanitize_worktree_archive(value) -> dict:
    if not isinstance(value, dict) or not value:
        return {}
    out = {}
    for flag in ("worktree_preserved", "reset_deferred"):
        if flag in value:
            _v = _coerce_bool(value.get(flag))
            if _v is not None:
                out[flag] = _v
    for key in ("archive_path", "snapshot_id", "archived_at", "reset_reason"):
        _v = _clip(value.get(key), MAX_MESSAGE)
        if _v:
            out[key] = _v
    return out


def parse_failure_info(raw) -> dict:
    if not raw:
        return {}
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key in ("error_type", "phase", "phase_label", "message", "runtime", "agent",
                "error_code", "error_kind", "error_source", "upstream_error_type", "cause",
                "failure_category", "failure_layer", "request_id", "failed_at",
                "recovery", "reason",
                "termination_signal", "termination_source",
                "gateway_name", "session_id", "resume_outcome",
                "root_cause"):
        val = data.get(key)
        if val is not None and str(val).strip():
            out[key] = _clip(
                val, MAX_MESSAGE if key in ("message", "cause", "recovery") else MAX_ACTOR)
    if data.get("progress") is not None and str(data.get("progress")).strip():
        out["progress"] = _clip(data.get("progress"), MAX_PROGRESS)
    if data.get("disconnect_reason") is not None and str(data.get("disconnect_reason")).strip():
        out["disconnect_reason"] = _clip(data.get("disconnect_reason"), MAX_MESSAGE)
    if isinstance(data.get("worker_context"), dict) and data.get("worker_context"):
        out["worker_context"] = data.get("worker_context")
    _wa = _sanitize_worktree_archive(data.get("worktree_archive"))
    if _wa:
        out["worktree_archive"] = _wa
    if "recoverable" in data and data.get("recoverable") is not None:
        out["recoverable"] = bool(data.get("recoverable"))
    if data.get("repo_state_fault") is not None:
        out["repo_state_fault"] = bool(data.get("repo_state_fault"))
    out.update(_normalize_timeout_snapshot(data))
    _attr_caps = {"module": MAX_MODULE, "port": MAX_ACTOR,
                  "first_frame": MAX_FIRST_FRAME}
    for key in _ATTRIBUTION_KEYS:
        val = data.get(key)
        if val is not None and str(val).strip():
            out[key] = _clip(val, _attr_caps.get(key, MAX_FIRST_FRAME))
    for key in _RETRY_TEXT_KEYS:
        val = data.get(key)
        if val is not None and str(val).strip():
            out[key] = _clip(val, MAX_PHASE)
    if "retryable" in data and data.get("retryable") is not None:
        _retryable = _coerce_bool(data.get("retryable"))
        if _retryable is not None:
            out["retryable"] = _retryable
    if "exit_code" in data and data.get("exit_code") is not None:
        out["exit_code"] = data.get("exit_code")
    if "sandbox_id" in data:
        _sid = data.get("sandbox_id")
        out["sandbox_id"] = (_clip(_sid, MAX_ACTOR)
                             if _sid not in (None, "") else None)
    if data.get("finish_reason"):
        out["finish_reason"] = _clip(data.get("finish_reason"), MAX_PHASE)
    if data.get("completion_reason"):
        out["completion_reason"] = _clip(data.get("completion_reason"), MAX_PHASE)
    if data.get("completion_evidence"):
        out["completion_evidence"] = _clip(data.get("completion_evidence"), MAX_PHASE)
    if isinstance(data.get("evidence"), list):
        out["evidence"] = [str(e) for e in data.get("evidence")][:16]
    for _flag in ("exit_code_ignored_with_completion_evidence", "awaiting_verify",
                  "pending_recheck"):
        if _flag in data:
            _v = _coerce_bool(data.get(_flag))
            if _v is not None:
                out[_flag] = _v
    if "terminal" in data:
        _terminal = _coerce_bool(data.get("terminal"))
        if _terminal is not None:
            out["terminal"] = _terminal
    if "stalled" in data:
        _stalled = _coerce_bool(data.get("stalled"))
        if _stalled is not None:
            out["stalled"] = _stalled
    if "manual_redispatch_required" in data:
        out["manual_redispatch_required"] = bool(data.get("manual_redispatch_required"))
    if "compensation_attempted" in data:
        out["compensation_attempted"] = bool(data.get("compensation_attempted"))
    if "compensation_exhausted" in data:
        out["compensation_exhausted"] = bool(data.get("compensation_exhausted"))
    if data.get("suggested_command"):
        out["suggested_command"] = _clip(data.get("suggested_command"), MAX_MESSAGE)
    if isinstance(data.get("last_known_event"), dict):
        _lke = data.get("last_known_event") or {}
        _lke_out = {}
        if _lke.get("status") is not None:
            _lke_out["status"] = _clip(_lke.get("status"), MAX_PHASE)
        if _lke.get("seq") is not None:
            _lke_out["seq"] = _lke.get("seq")
        if _lke_out:
            out["last_known_event"] = _lke_out
    if data.get("original_task_id"):
        out["original_task_id"] = _clip(data.get("original_task_id"), MAX_ACTOR)
    if data.get("original_event_seq") is not None:
        out["original_event_seq"] = data.get("original_event_seq")
    if data.get("stack_summary"):
        out["stack_summary"] = _clip(data.get("stack_summary"), MAX_MESSAGE)
    if "original_report_missing" in data:
        out["original_report_missing"] = bool(data.get("original_report_missing"))
    if isinstance(data.get("alternative_evidence"), dict) and data.get("alternative_evidence"):
        out["alternative_evidence"] = data.get("alternative_evidence")
    if isinstance(data.get("stall_evidence"), dict) and data.get("stall_evidence"):
        out["stall_evidence"] = data.get("stall_evidence")
    if "task_complete_calls" in data and data.get("task_complete_calls") is not None:
        try:
            out["task_complete_calls"] = int(data.get("task_complete_calls"))
        except (TypeError, ValueError):
            import logging
            logging.getLogger("devops-bot").warning(
                "failure_info: invalid task_complete_calls in stored data %r, skipping",
                data.get("task_complete_calls"))
    if data.get("last_agent_message"):
        out["last_agent_message"] = _clip(data.get("last_agent_message"), MAX_MESSAGE)
    if data.get("upstream_message"):
        out["upstream_message"] = _clip(data.get("upstream_message"), MAX_MESSAGE)
    if data.get("engines"):
        _engines = _sanitize_engines(data.get("engines"))
        if _engines:
            out["engines"] = _engines
    return out


_FAILURE_ATTRIBUTION_STATUSES = frozenset({"failed", "terminated"})
_COMPLETION_EVIDENCE_KEYS = frozenset({
    "completion_evidence", "completion_reason", "pending_recheck",
    "exit_code_ignored_with_completion_evidence", "awaiting_verify",
})


def failure_info_for_status(status, raw) -> dict:
    info = parse_failure_info(raw)
    if not isinstance(info, dict):
        return {}
    if str(status or "").strip().lower() in _FAILURE_ATTRIBUTION_STATUSES:
        return info
    return {k: v for k, v in info.items() if k in _COMPLETION_EVIDENCE_KEYS}


def finalize_failure_info(raw, *, result: str = "", exit_code=None,
                          agent: str = "", runtime: str = "",
                          errors=None, error_frames=None) -> dict:
    info = parse_failure_info(raw)
    _entry = _attribution_entry(errors)
    resolved = {}
    if info.get("message"):
        message = info["message"]
        error_source = info.get("error_source", "")
        progress = info.get("progress", "")
    else:
        resolved = resolve_failure_message(
            error_frames=error_frames, errors=errors, result=result, exit_code=exit_code)
        message = resolved["message"]
        error_source = info.get("error_source") or resolved["error_source"]
        progress = info.get("progress") or resolved.get("progress", "")
    cause_label = parse_term_cause(info.get("cause", "")) or parse_term_cause(message)
    resolved_exit_code = info.get("exit_code", exit_code)
    phase, error_type, upstream, cause = _resolve_attribution(
        message, resolved_exit_code,
        cause_label=cause_label,
        upstream=info.get("upstream_error_type", ""),
        phase=info.get("phase") or "",
        error_type=info.get("error_type") or "",
        stage_text=_stage_evidence(errors, result))
    cause = info.get("cause", "") or cause
    finalized = build_failure_info(
        error_type=error_type,
        phase=phase,
        phase_label=info.get("phase_label", ""),
        message=message or DEFAULT_MESSAGE,
        runtime=info.get("runtime") or runtime or "",
        agent=info.get("agent") or agent or "",
        exit_code=info.get("exit_code", exit_code),
        module=info.get("module", ""),
        port=info.get("port", ""),
        first_frame=info.get("first_frame", ""),
        error_code=info.get("error_code") or str(_entry.get("error_code") or ""),
        error_kind=info.get("error_kind", ""),
        error_source=error_source,
        progress=progress,
        upstream_error_type=upstream,
        cause=cause,
        failure_category=info.get("failure_category", ""),
        failure_layer=info.get("failure_layer", ""),
        request_id=info.get("request_id", ""),
        failed_at=info.get("failed_at", ""),
        recovery=info.get("recovery", ""),
        reason=info.get("reason", ""),
        error_class=info.get("error_class", ""),
        retryable=info.get("retryable"),
        suggested_action=info.get("suggested_action", ""),
        action_label=info.get("action_label", ""),
        manual_redispatch_required=bool(info.get("manual_redispatch_required")),
        compensation_attempted=bool(info.get("compensation_attempted")),
        compensation_exhausted=bool(info.get("compensation_exhausted")),
        suggested_command=info.get("suggested_command", ""),
        task_complete_calls=info.get("task_complete_calls"),
        last_agent_message=info.get("last_agent_message", ""),
        upstream_message=info.get("upstream_message", ""),
        sandbox_id=info.get("sandbox_id"),
        engines=info.get("engines"),
        gateway_name=info.get("gateway_name", ""),
        disconnect_reason=info.get("disconnect_reason", ""),
        session_id=info.get("session_id", ""),
        resume_outcome=info.get("resume_outcome", ""),
        timeout_snapshot=info,
    )
    if info.get("stack_summary"):
        finalized["stack_summary"] = _clip(info.get("stack_summary"), MAX_MESSAGE)
    for _key in ("alternative_evidence", "stall_evidence"):
        if isinstance(info.get(_key), dict) and info.get(_key):
            finalized[_key] = info[_key]
    for _key in ("stalled", "terminal", "finish_reason", "completion_reason"):
        if _key in info and info.get(_key) is not None:
            finalized[_key] = info[_key]
    return attach_failure_context(
        finalized, last_known_event=info.get("last_known_event"),
        original_task_id=info.get("original_task_id") or "",
        original_event_seq=info.get("original_event_seq"),
        original_report_missing=bool(info.get("original_report_missing")))


def fallback_failure_info(result: str = "", exit_code=None, agent: str = "",
                          runtime: str = "", phase: str = "") -> dict:
    text = str(result or "").strip()
    _phase, error_type, upstream, cause = _resolve_attribution(
        text, exit_code, cause_label=parse_term_cause(text), phase=phase)
    return build_failure_info(
        error_type=error_type,
        phase=_phase,
        message=text or DEFAULT_MESSAGE,
        runtime=runtime,
        agent=agent,
        exit_code=exit_code,
        upstream_error_type=upstream,
        cause=cause,
    )


def signal_name_for_exit(exit_code) -> str:
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if code >= 0:
        return ""
    try:
        import signal as _signal
        return _signal.Signals(-code).name
    except (ValueError, ImportError):
        return ""


def build_term_cause_text(cause: str, exit_code, sandbox_id=None,
                          include_sandbox_id: bool = False) -> str:
    _cause = str(cause or "").strip() or "unknown"
    if _cause == "self_reported_error":
        return f"{_cause}(cause={_cause}) exit_code={exit_code}"
    _sig = signal_name_for_exit(exit_code)
    if not _sig:
        _sig = "signal"
    text = f"{_sig}(cause={_cause}) exit_code={exit_code}"
    if include_sandbox_id:
        _sid = str(sandbox_id) if sandbox_id not in (None, "") else "null"
        text += f" sandbox_id={_sid}"
    return text


def parse_term_cause(text, errors=None) -> str:
    import re as _re
    for chunk in [text] + [str(e or "") for e in (errors or [])][:3]:
        _text = str(chunk or "")
        m = _re.search(r"cause=([a-z_]+)", _text)
        if m and m.group(1) in TERM_CAUSES:
            return m.group(1)
    return ""


def infer_term_cause(exit_code, text: str = "") -> str:
    try:
        code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        code = None
    if code is None or code >= 0:
        return ""
    _label = parse_term_cause(text)
    if _label:
        return _label
    low = str(text or "").lower()
    if any(k in low for k in ("timeout", "timed out", "超时")):
        return "task_timeout"
    if "cancel" in low or "取消" in low or ("终止" in low and "人工" in low):
        return "user_cancel"
    if "daemon" in low or "shutdown" in low:
        return "daemon_shutdown"
    return "unknown_termination"


def _structured_frame_fields(error_frames):
    kind = ""
    failure_class = ""
    retriable = None
    for frame in (error_frames or []):
        if not isinstance(frame, dict):
            continue
        if not kind:
            kind = str(frame.get("error_kind") or "").strip()
        if not failure_class:
            failure_class = str(frame.get("error_class") or "").strip()
        if retriable is None and frame.get("retriable"):
            retriable = True
    return kind, failure_class, retriable


def _gateway_fields(error_frames=None, errors=None) -> dict:
    from src.domains.runtime.engine.transient_retry import GATEWAY_DISCONNECTED
    for entry in list(error_frames or []) + list(errors or []):
        if not isinstance(entry, dict):
            continue
        _cls = str(entry.get("error_class") or entry.get("error_kind") or "").strip()
        if _cls != GATEWAY_DISCONNECTED:
            continue
        return {
            "gateway_name": str(entry.get("gateway_name") or ""),
            "disconnect_reason": str(entry.get("disconnect_reason") or ""),
            "session_id": str(entry.get("session_id") or ""),
            "resume_outcome": str(entry.get("resume_outcome") or ""),
        }
    return {}


def _attribution_entry(errors):
    settle = (REPO_ARCHIVED, DELIVERY_FAILED_CODE, CREDENTIAL_UNAVAILABLE_CODE)
    for _ev in (errors or []):
        if not isinstance(_ev, dict):
            continue
        if (str(_ev.get("error_code") or "") in settle
                or bool(_ev.get("repo_state_fault"))):
            return _ev
    return {}


def _explicit_attribution_entry(error_frames=None, errors=None) -> dict:
    from src.domains.runtime.engine.delivery_verify import (
        COMPLETION_GATE_PHASE, DELIVERY_UNVERIFIED_ERROR_CODE,
        DELIVERY_UNVERIFIED_ERROR_TYPE)
    for entry in list(error_frames or []) + list(errors or []):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("error_code") or "").strip().upper() == DELIVERY_UNVERIFIED_ERROR_CODE:
            return entry
        if (str(entry.get("phase") or "").strip() == COMPLETION_GATE_PHASE
                and str(entry.get("error_type") or "").strip() == DELIVERY_UNVERIFIED_ERROR_TYPE):
            return entry
    return {}


def merge_delivery_unverified_failure_info(failure_info, result) -> dict:
    if not isinstance(failure_info, dict):
        return failure_info
    from src.domains.runtime.engine.delivery_verify import (
        COMPLETION_GATE_PHASE, DELIVERY_UNVERIFIED_ERROR_CODE,
        DELIVERY_UNVERIFIED_ERROR_TYPE)
    r = result or {}
    failure_info.update(
        phase=COMPLETION_GATE_PHASE,
        phase_label=PHASE_LABELS.get(COMPLETION_GATE_PHASE, COMPLETION_GATE_PHASE),
        error_type=DELIVERY_UNVERIFIED_ERROR_TYPE,
        error_code=r.get("error_code") or DELIVERY_UNVERIFIED_ERROR_CODE,
        message=r.get("reason") or "",
        retryable=bool(r.get("retryable", False)),
        suggested_action=r.get("suggested_action") or "",
        next_step=r.get("next_step") or "")
    return failure_info


def _stage_evidence(errors, result: str = ""):
    _texts = [result] + list(errors or [])
    return (_workspace_stage_text(_texts)
            or _delivery_stage_text(list(errors or []) + [result]))


def failure_info_for_exit(errors=None, result: str = "", exit_code=None,
                          fake_completion: bool = False, cause: str = "",
                          error_class: str = "", error_frames=None,
                          sandbox_id=None, gateway_fields=None) -> dict:
    resolved = resolve_failure_message(
        error_frames=error_frames, errors=errors, result=result, exit_code=exit_code)
    message = resolved["message"]
    _explicit = _explicit_attribution_entry(error_frames, errors)
    _gateway = gateway_fields if gateway_fields is not None \
        else _gateway_fields(error_frames, errors)
    _error_kind, _frame_class, _frame_retriable = _structured_frame_fields(error_frames)
    if not str(error_class or "").strip() and _frame_class:
        error_class = _frame_class
    _structured: dict = _attribution_entry(errors)
    _root_cause = _normalize_root_cause(_structured.get("root_cause"))
    if not _root_cause:
        for _ev in (errors or []):
            if not isinstance(_ev, dict):
                continue
            if str(_ev.get("error_code") or "").upper() not in _ROOT_CAUSE_SETTLE_CODES:
                continue
            _root_cause = _normalize_root_cause(_ev.get("root_cause"))
            if _root_cause:
                break
    if fake_completion:
        _ec = str(error_class or "").strip()
        if not _ec and (exit_code is None or exit_code == 0):
            try:
                from src.domains.runtime.engine.transient_retry import EMPTY_OUTPUT
                _ec = EMPTY_OUTPUT
            except Exception:
                _ec = ""
        return build_failure_info(
            error_type="FakeCompletion", phase="completion_gate",
            message=(str(result or "").strip() or "引擎正常退出但无可信产出，判定为未完成"),
            exit_code=exit_code, error_class=_ec, root_cause=_root_cause)
    _cause = str(cause or "").strip() or parse_term_cause(result, errors)
    stage_text = _stage_evidence(errors, result)
    _req_id = str(_structured.get("request_id") or "") or extract_request_id(message)
    if not _req_id:
        for _ev in (errors or []):
            _req_id = extract_request_id(_ev)
            if _req_id:
                break
    phase, error_type, upstream, cause_text = "", "", "", ""
    if _explicit:
        phase = str(_explicit.get("phase") or "").strip() or "completion_gate"
        error_type = (str(_explicit.get("error_type") or "").strip()
                      or "DeliveryVerificationUnverified")
        _explicit_message = str(
            _explicit.get("message") or _explicit.get("reason") or "").strip()
        if _explicit_message:
            message = _explicit_message
    else:
        phase, error_type, upstream, cause_text = _resolve_attribution(
            message, exit_code,
            cause_label=_cause if _cause in TERM_CAUSES else "",
            stage_text=stage_text, full_cause=True)
    if not _explicit and _cause in TERM_CAUSES and _is_real_termination(exit_code):
        if f"cause={_cause}" not in message:
            message = f"{cause_text} | {message}"
        if sandbox_id and "sandbox_id=" not in message:
            message = f"{message} sandbox_id={sandbox_id}"
    _term_attr = None
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_summary, extract_attribution)
        _term_attr = extract_attribution(error_frames, errors)
        if _term_attr:
            _summ = attribution_summary(_term_attr)
            if _summ and "termination_source=" not in message:
                message = f"{message} | {_summ}" if message else _summ
    except Exception:
        _term_attr = None
    _timeout_extra = {}
    for _ev in list(error_frames or []) + list(errors or []):
        if not isinstance(_ev, dict):
            continue
        if str(_ev.get("error_code") or "").upper() != "TASK_TIMEOUT":
            continue
        for _key in _TIMEOUT_SNAPSHOT_KEYS:
            if _ev.get(_key) is not None:
                _timeout_extra[_key] = _ev.get(_key)
    return build_failure_info(
        error_type=error_type,
        phase=phase,
        message=message or f"任务失败（exit_code={exit_code}）",
        exit_code=exit_code,
        error_source=resolved["error_source"],
        progress=resolved["progress"],
        upstream_error_type=upstream,
        cause=cause_text,
        sandbox_id=sandbox_id,
        error_kind=_error_kind,
        error_code=str(_explicit.get("error_code") or _structured.get("error_code") or ""),
        request_id=_req_id,
        failed_at=str(_structured.get("failed_at") or ""),
        failure_layer=str(_structured.get("failure_layer") or ""),
        recovery=str(_structured.get("recovery") or ""),
        reason=str(_explicit.get("reason") or _structured.get("reason") or ""),
        root_cause=_root_cause,
        error_class=error_class,
        retryable=(_explicit.get("retryable") if "retryable" in _explicit
                   else _frame_retriable),
        suggested_action=str(_explicit.get("suggested_action") or ""),
        termination_signal=str((_term_attr or {}).get("termination_signal") or ""),
        termination_source=str((_term_attr or {}).get("termination_source") or ""),
        worker_context=(_term_attr or {}).get("worker_context"),
        recoverable=(_term_attr or {}).get("recoverable"),
        gateway_name=_gateway.get("gateway_name", ""),
        disconnect_reason=_gateway.get("disconnect_reason", ""),
        session_id=_gateway.get("session_id", ""),
        resume_outcome=_gateway.get("resume_outcome", ""),
        timeout_snapshot=_timeout_extra)


def failure_info_for_stream(status: str, errors=None, result: str = "",
                            exit_code=None, fake_completion: bool = False,
                            error_frames=None, error_class: str = ""):
    if status != "failed":
        return None
    return failure_info_for_exit(
        errors, result, exit_code, fake_completion=fake_completion,
        error_frames=error_frames, error_class=error_class)


def failure_info_from_exception(exc, tb: str = "", *, phase: str = "execution",
                                exit_code=1) -> dict:
    attribution: dict = {}
    try:
        from src.kernel.assembly_selfcheck import attribution_for_exception
        attribution = attribution_for_exception(exc)
    except Exception:
        attribution = {}
    message = f"{exc}\n{(tb or '')[-600:]}"
    error_type = type(exc).__name__
    phase, error_type, upstream, cause = _resolve_attribution(
        message, exit_code, upstream=error_type, phase=phase,
        error_type=error_type)
    return build_failure_info(
        error_type=error_type,
        phase=phase,
        message=message,
        exit_code=exit_code,
        module=attribution.get("module", ""),
        port=attribution.get("port", ""),
        first_frame=attribution.get("first_frame", ""),
        upstream_error_type=upstream,
        cause=cause)


def failure_info_for_cascade(*, task_status: str = "", result: str = "",
                             exit_code=None, phase: str = "", agent: str = "",
                             runtime: str = "", errors=None) -> dict:
    _task_status = (task_status or "").strip()
    text = str(result or "")
    _entry = _attribution_entry(errors)
    default_phase = phase or ("timeout" if _task_status == "timeout_failed" else "")
    if not default_phase:
        default_phase = classify_phase(exit_code, text)
        if default_phase in ("execution", "unknown"):
            default_phase = "recover"
    _phase, error_type, upstream, cause = _resolve_attribution(
        text, exit_code, cause_label=parse_term_cause(text),
        phase=default_phase, stage_text=_stage_evidence(errors, result))
    return build_failure_info(
        error_type=error_type,
        phase=_phase,
        message=result,
        runtime=runtime,
        agent=agent,
        exit_code=exit_code,
        upstream_error_type=upstream,
        cause=cause,
        error_code=str(_entry.get("error_code") or ""))


def normalize_task_errors(errors) -> list:
    if errors is None:
        return []
    if isinstance(errors, (list, tuple)):
        return list(errors)
    text = str(errors or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return [text]
        return list(parsed) if isinstance(parsed, list) else [parsed]
    return [text]


def _original_error_evidence(errors, result: str) -> str:
    for entry in errors or []:
        if isinstance(entry, dict):
            if str(entry.get("message") or entry.get("error") or entry.get("error_code") or "").strip():
                return "present"
        elif str(entry or "").strip():
            return "present"
    if str(result or "").strip():
        return "present"
    return ""


def stall_evidence(errors=None) -> dict:
    latest = None
    for entry in reversed(list(errors or [])):
        if isinstance(entry, dict):
            _code = str(entry.get("error_code") or "").upper()
            if _code in _STALL_DIAGNOSTIC_CODES:
                continue
            latest = entry
            break
        _text = str(entry or "").strip()
        if _text:
            latest = _text
            break
    if latest is None:
        return {}
    if isinstance(latest, dict):
        _code = str(latest.get("error_code") or "").upper()
        _root = _normalize_root_cause(latest.get("root_cause"))
        _hit = _code in _TERMINAL_STALL_CODES or _root == _ROOT_CAUSE_NO_PROGRESS
        if not _hit:
            _blob = " ".join(
                str(latest.get(_k) or "") for _k in ("message", "error", "reason", "note")
            ).lower()
            _hit = any(_h in _blob for _h in _NO_PROGRESS_HINTS)
        if not _hit:
            return {}
        out = {"stalled": True}
        for _key in _STALL_EVIDENCE_KEYS:
            if latest.get(_key) is not None:
                out[_key] = latest.get(_key)
        return out
    _text = str(latest).lower()
    if any(_h in _text for _h in _NO_PROGRESS_HINTS):
        return {"stalled": True}
    return {}


def terminal_task_errors(errors=None) -> list:
    return [
        e for e in normalize_task_errors(errors)
        if not (isinstance(e, dict)
                and str(e.get("error_code") or "").upper() in _STALL_DIAGNOSTIC_CODES)
    ]


def _error_kind_for_type(error_type: str) -> str:
    _type = str(error_type or "")
    if _type == NO_PROGRESS_HANG:
        return ERROR_KIND_NO_PROGRESS_HANG
    if _type == "MissingTasksComplete":
        return ERROR_KIND_MISSING_TASKS_COMPLETE
    if _type in ("ProcessExitError", "ProcessKilled", "UnknownTermination"):
        return ERROR_KIND_PROCESS_EXIT
    return ""


def _alternative_evidence(*, last_known_event=None, phase: str = "",
                          stalled=None, finish_reason: str = "",
                          terminal=None, exit_code=None,
                          stall: dict | None = None) -> dict:
    ev: dict = {}
    if isinstance(last_known_event, dict):
        _lke = {}
        if last_known_event.get("status"):
            _lke["status"] = _clip(last_known_event.get("status"), MAX_PHASE)
        if last_known_event.get("seq") is not None:
            _lke["seq"] = last_known_event.get("seq")
        if _lke:
            ev["last_known_event"] = _lke
    if phase:
        ev["phase"] = _clip(phase, MAX_PHASE)
        ev["phase_label"] = PHASE_LABELS.get(phase, phase)
    if stalled is not None:
        ev["stalled"] = bool(stalled)
    if finish_reason:
        ev["finish_reason"] = _clip(finish_reason, MAX_PHASE)
    if terminal is not None:
        ev["terminal"] = bool(terminal)
    if exit_code is not None:
        ev["exit_code"] = exit_code
    if isinstance(stall, dict) and stall:
        _detail = {k: v for k, v in stall.items() if k != "stalled" and v is not None}
        if _detail:
            ev["stall"] = _detail
    return ev


def _alternative_evidence_message(info: dict, evidence: dict) -> str:
    parts: list = []
    _lke = evidence.get("last_known_event") or {}
    if _lke.get("status"):
        _seq = f"(seq={_lke['seq']})" if _lke.get("seq") is not None else ""
        parts.append(f"最后已知事件状态={_lke['status']}{_seq}")
    if evidence.get("phase"):
        parts.append(f"失败阶段={evidence.get('phase_label') or evidence['phase']}")
    if "stalled" in evidence:
        parts.append(f"stalled={'true' if evidence['stalled'] else 'false'}")
    if evidence.get("finish_reason"):
        parts.append(f"finish_reason={evidence['finish_reason']}")
    if evidence.get("exit_code") is not None:
        parts.append(f"exit_code={evidence['exit_code']}")
    head = "系统补偿，原始回报丢失：原始错误缺失，已按替代证据归因"
    if parts:
        head += "（" + "｜".join(parts) + "）"
    _base = str(info.get("message") or "").strip()
    if _base and _base != DEFAULT_MESSAGE and _base not in head:
        head += f"｜{_base}"
    return head


def attach_failure_context(info: dict, *, last_known_event=None,
                           original_task_id: str = "", original_event_seq=None,
                           original_report_missing: bool = False) -> dict:
    if not isinstance(info, dict):
        return info
    if isinstance(last_known_event, dict):
        _lke = {}
        if last_known_event.get("status"):
            _lke["status"] = _clip(last_known_event.get("status"), MAX_PHASE)
        if last_known_event.get("seq") is not None:
            _lke["seq"] = last_known_event.get("seq")
        if _lke:
            info["last_known_event"] = _lke
    _tid = _clip(original_task_id, MAX_ACTOR)
    if _tid:
        info["original_task_id"] = _tid
    if original_event_seq is not None:
        info["original_event_seq"] = original_event_seq
    if original_report_missing:
        info["original_report_missing"] = True
    return info


def failure_info_for_compensation(*, task_status: str = "", errors=None,
                                  result: str = "", exit_code=None,
                                  phase: str = "", agent: str = "",
                                  runtime: str = "", error_class: str = "",
                                  last_known_event=None,
                                  original_task_id: str = "",
                                  original_event_seq=None,
                                  original_stalled=None,
                                  original_finish_reason: str = "",
                                  original_terminal=None) -> dict:
    _errs = normalize_task_errors(errors)
    _task_result = str(result or "").strip()
    _errs_attrib = terminal_task_errors(_errs)
    _gateway = _gateway_fields(_errs_attrib)
    _err_texts: list = []
    _extra: dict = {}
    _timeout_snapshot: dict = {}
    for entry in _errs_attrib:
        if isinstance(entry, dict):
            _text = str(entry.get("message") or entry.get("error") or "").strip()
            if _text:
                _err_texts.append(_text)
        else:
            _text = str(entry or "").strip()
            if _text:
                _err_texts.append(_text)
    for entry in reversed(_errs_attrib):
        if isinstance(entry, dict):
            for key in ("error_type", "exception_type", "type"):
                if entry.get(key) and "error_type" not in _extra:
                    _extra["error_type"] = str(entry.get(key))
            if entry.get("error_code") and "error_code" not in _extra:
                _extra["error_code"] = str(entry.get("error_code"))
            _rc = _normalize_root_cause(entry.get("root_cause"))
            if _rc and "root_cause" not in _extra:
                _extra["root_cause"] = _rc
            _stack = entry.get("traceback") or entry.get("stack") or entry.get("stack_trace")
            if _stack and "stack_summary" not in _extra:
                _extra["stack_summary"] = _clip(_stack, MAX_MESSAGE)
            for _key in _TIMEOUT_SNAPSHOT_KEYS:
                if entry.get(_key) is not None and _key not in _timeout_snapshot:
                    _timeout_snapshot[_key] = entry.get(_key)
    _stall = stall_evidence(_errs)
    _stalled = bool(original_stalled) if original_stalled is not None else bool(_stall.get("stalled"))
    _lke_status = ""
    if isinstance(last_known_event, dict):
        _lke_status = str(last_known_event.get("status") or "").strip()
    _evidence = _original_error_evidence(_errs_attrib, _task_result)
    _missing = not _evidence
    if _missing and original_stalled is None and not _stalled:
        if (_lke_status in ACTIVE_EVENT_STATUSES
                and str(task_status or "").strip() == "failed"):
            _stalled = True
    if _evidence:
        info = failure_info_for_exit(
            _err_texts, "" if _err_texts else _task_result, exit_code,
            error_class=error_class, gateway_fields=_gateway)
        for _k, _v in _extra.items():
            if _v and _k not in info:
                info[_k] = _v
        if phase:
            info["phase"] = _clip(phase, MAX_PHASE)
            info["phase_label"] = PHASE_LABELS.get(info["phase"], info["phase"])
        if not info.get("agent"):
            info["agent"] = _clip(agent, MAX_ACTOR)
        if not info.get("runtime"):
            info["runtime"] = _clip(runtime, MAX_ACTOR)
        if _stalled or str(info.get("phase") or "") == "stalled":
            _real_type = str(info.get("error_type") or "")
            if _real_type and _real_type != NO_PROGRESS_HANG \
                    and not str(info.get("upstream_error_type") or "").strip():
                info["upstream_error_type"] = _real_type
            info["error_type"] = NO_PROGRESS_HANG
            info["error_kind"] = ERROR_KIND_NO_PROGRESS_HANG
            info["phase"] = "stalled"
            info["phase_label"] = PHASE_LABELS["stalled"]
            info["stalled"] = True
            info["retryable"] = True
            if isinstance(_stall, dict) and _stall:
                _detail = {k: v for k, v in _stall.items()
                           if k != "stalled" and v is not None}
                if _detail:
                    info["stall_evidence"] = _detail
        elif not str(info.get("error_kind") or "").strip():
            _kind = _error_kind_for_type(str(info.get("error_type") or ""))
            if _kind:
                info["error_kind"] = _kind
    else:
        _alt_phase = phase or (
            "stalled" if _stalled
            else ("timeout" if str(task_status or "").strip() == "timeout_failed"
                  else "recover"))
        info = failure_info_for_cascade(
            task_status=task_status, result=_task_result, exit_code=exit_code,
            phase=_alt_phase, agent=agent, runtime=runtime, errors=_errs)
        if _stalled:
            info["error_type"] = NO_PROGRESS_HANG
            info["error_kind"] = ERROR_KIND_NO_PROGRESS_HANG
            info["phase"] = "stalled"
            info["phase_label"] = PHASE_LABELS["stalled"]
            info["stalled"] = True
            info["retryable"] = True
        else:
            _etype = str(info.get("error_type") or "")
            if not str(info.get("error_kind") or "").strip():
                _kind = _error_kind_for_type(_etype)
                if _kind:
                    info["error_kind"] = _kind
            if exit_code is not None and _etype in (
                    "ProcessKilled", "UnknownTermination", DEFAULT_ERROR_TYPE):
                info["error_type"] = "ProcessExitError"
                info["error_kind"] = ERROR_KIND_PROCESS_EXIT
        _evidence_map = _alternative_evidence(
            last_known_event=last_known_event, phase=_alt_phase,
            stalled=_stalled, finish_reason=original_finish_reason,
            terminal=original_terminal, exit_code=exit_code, stall=_stall)
        info["alternative_evidence"] = _evidence_map
        info["message"] = _alternative_evidence_message(info, _evidence_map)
        if _stalled and isinstance(_stall, dict) and _stall:
            _detail = {k: v for k, v in _stall.items()
                       if k != "stalled" and v is not None}
            if _detail:
                info["stall_evidence"] = _detail
    merge_timeout_snapshot(info, _timeout_snapshot)
    return attach_failure_context(
        info, last_known_event=last_known_event,
        original_task_id=original_task_id, original_event_seq=original_event_seq,
        original_report_missing=_missing)


def failure_info_json(info: dict) -> str:
    return json.dumps(info or {}, ensure_ascii=False)
