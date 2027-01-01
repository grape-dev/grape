from __future__ import annotations

import json
import os
import re

# ：引擎协议层失败面（非零退出 + JSONL 无终态）。两个码可处置动作不同：
# 零输出瞬退可受控重试，有帧无终态需排查引擎协议/输出截断。
ENGINE_PROTOCOL_PHASE = "engine_protocol"
ENGINE_PROTOCOL_ERROR_TYPE = "EngineProtocolError"
ERROR_CODE_ENGINE_EXITED_NO_OUTPUT = "ENGINE_EXITED_NO_OUTPUT"
ERROR_CODE_ENGINE_NO_TERMINAL_EVENT = "ENGINE_NO_TERMINAL_EVENT"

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
from src.kernel.upstream_repo import (
    FAILURE_CATEGORY_UPSTREAM_REPO,
    UPSTREAM_REPO_UNAVAILABLE,
    UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE,
    failure_enrichment as _upstream_failure_enrichment,
    is_upstream_repo_unavailable as _is_upstream_repo_unavailable,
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


# 截断上限：按「异常类型/阶段名短、归因摘要长」的可读量级估算，无 spec 数值来源，
# 按 L2 登记为待测量项；部署侧可用下列 env 覆盖，未配置时保持量级默认。
MAX_ERROR_TYPE = _env_int("GRAPE_FAILURE_INFO_MAX_ERROR_TYPE", 120)
MAX_PHASE = _env_int("GRAPE_FAILURE_INFO_MAX_PHASE", 40)
MAX_MESSAGE = _env_int("GRAPE_FAILURE_INFO_MAX_MESSAGE", 800)
MAX_ACTOR = _env_int("GRAPE_FAILURE_INFO_MAX_ACTOR", 200)
MAX_FIRST_FRAME = _env_int("GRAPE_FAILURE_INFO_MAX_FIRST_FRAME", 300)
MAX_MODULE = _env_int("GRAPE_FAILURE_INFO_MAX_MODULE", 300)
MAX_ENGINES = _env_int("GRAPE_FAILURE_INFO_MAX_ENGINES", 50)
# ：证据区单条文本上限（JSONL/stderr 尾采 ≤4KB，与 executor 尾采同量级）。
MAX_EVIDENCE_TEXT = _env_int("GRAPE_FAILURE_INFO_MAX_EVIDENCE", 4096)
# 证据区只透传已知标量字段，防止把任意大对象/私有字段反序列化进 failure_info。
_EVIDENCE_SCALAR_KEYS = (
    "exit_code", "duration_ms", "reader_total", "parsed_count", "stderr_bytes",
    "terminal_seen", "attempt", "first_exit_code", "first_parsed_count",
    "first_reader_total", "first_stderr_bytes", "first_duration_ms",
    "backend", "atomcode_version", "error_code", "runtime_health",
)
_EVIDENCE_TEXT_KEYS = ("stderr_tail", "jsonl_tail", "launch_args", "agent_logs_tail")
_INLINE_SECRET_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|authorization|bearer)"
    r"([\"']?\s*[=:]\s*)([^\s,;\"'}]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer|token)\s+([A-Za-z0-9._\-]{6,})")

ENGINE_ANOMALY_ERROR_CODE = "ENGINE_EXECUTION_ANOMALY"
ENGINE_FAILURE_CATEGORY_ENGINE_CRASH = "engine_crash"
ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY = "model_stream_anomaly"
ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR = "prompt_param_error"
ENGINE_FAILURE_ACTION_REDISPATCH = "redispatch_other_runtime"
ENGINE_FAILURE_ACTION_RETRY_ONCE = "retry_once"
ENGINE_FAILURE_ACTION_FAIL_FAST = "fail_fast"

_ENGINE_FAILURE_CATEGORIES = frozenset({
    ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
    ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
    ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
})
_ENGINE_FAILURE_ACTIONS = frozenset({
    ENGINE_FAILURE_ACTION_REDISPATCH,
    ENGINE_FAILURE_ACTION_RETRY_ONCE,
    ENGINE_FAILURE_ACTION_FAIL_FAST,
})
_EMPTY_OUTPUT_FALLBACK = "empty_output"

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
    "engine_protocol": "引擎协议异常",
    "exception": "派发异常",
    "stream": "结果收尾阶段",
    "timeout": "执行超时",
    "terminated": "进程被终止",
    "completion_gate": "完成校验阶段",
    "stalled": "无进展挂起",
    "blocked_permission": "权限阻断",
    "recover": "孤儿任务回收",
    "session": "引擎会话启动阶段",
    "cancelled": "人工终止",
    "unknown": "未知阶段",
}

DEFAULT_ERROR_TYPE = "UnclassifiedFailure"
DEFAULT_MESSAGE = "任务异常中断，未捕获到原始报错"
CANCELLED_MESSAGE = "任务已取消，没有失败回报"

ENGINE_START_FAILURE_ERROR_TYPE = "EngineStartFailure"
ENGINE_START_FAILURE_MESSAGE = (
    "claimed but the engine session never started "
    "(runtime_session_id empty; the worker never spawned the engine process)"
)
SESSION_PHASE = "session"
SESSION_START_SPAWN_FAILED = "session_spawn_failed"
SESSION_START_REGISTER_FAILED = "session_register_failed"
SESSION_START_PROCESS_EXITED = "session_process_exited"
SESSION_SPAWN_FAILED_REASON = "spawn_failed"
SESSION_START_FAILURE_CODES = frozenset({
    SESSION_START_SPAWN_FAILED,
    SESSION_START_REGISTER_FAILED,
    SESSION_START_PROCESS_EXITED,
})
NO_SESSION_REDISPATCH_CODE = "NO_SESSION_REDISPATCH"
NO_SESSION_EVICT_REASON = "no_session_evict_threshold"


def engine_start_failure_text(waited_seconds=None, threshold_seconds=None) -> str:
    """引擎启动失败归因文案：两条回收路径共用，超阈值证据带已等待时长。"""
    text = ENGINE_START_FAILURE_MESSAGE
    if waited_seconds is not None and threshold_seconds is not None:
        text += f"; waited {int(max(waited_seconds, 0))}s >= {int(threshold_seconds)}s"
    return text


def claim_no_session_fail_seconds() -> int:
    """无会话判死阈值：两条回收路径共用，调用时读 env，避免 import 固化后彼此分叉。"""
    return int(os.environ.get("CLAIM_NO_SESSION_FAIL_SECONDS", "90"))


def session_start_failure_entries(entries, started_at=None) -> list:
    if isinstance(entries, str):
        raw = entries.strip()
        if not raw:
            return []
        try:
            entries = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, (list, tuple)):
        return []
    _current_started = str(started_at or "").strip()
    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("error_code") or "").strip().lower()
        if code not in SESSION_START_FAILURE_CODES:
            continue
        if _current_started:
            if str(entry.get("started_at") or "").strip() != _current_started:
                continue
        found.append(entry)
    return found


def stamp_session_start_failures(entries, started_at) -> list:
    if isinstance(entries, str):
        try:
            entries = json.loads(entries) or []
        except (TypeError, ValueError):
            return []
    elif isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, (list, tuple)):
        return []
    _started = str(started_at or "").strip()
    if not _started:
        return list(entries)
    out = []
    for entry in entries:
        if isinstance(entry, dict):
            code = str(entry.get("error_code") or "").strip().lower()
            if code in SESSION_START_FAILURE_CODES and not entry.get("started_at"):
                entry = {**entry, "started_at": _started}
        out.append(entry)
    return out


def session_start_failure_dict(entries, started_at=None) -> dict:
    found = session_start_failure_entries(entries, started_at=started_at)
    return dict(found[0]) if found else {}


def session_start_failure_status(entries, started_at=None) -> str:
    found = session_start_failure_dict(entries, started_at=started_at)
    return str(found.get("error_code") or "").strip().lower()


def session_start_failure_entry(code: str, message: str, *,
                                reason: str = "") -> dict:
    _code = str(code or "").strip().lower()
    _reason = redact_failure_text(reason or _code, MAX_PHASE)
    _text = redact_failure_text(message)
    if _reason and _reason not in _text:
        _text = f"{_reason}: {_text}" if _text else _reason
    return {
        "error_code": _code,
        "phase": SESSION_PHASE,
        "reason": _reason,
        "message": _clip(_text, MAX_MESSAGE),
    }


def session_start_failure_entry_for_reason(reason: str, message: str) -> dict:
    _reason = str(reason or "").strip()
    _code = (SESSION_START_SPAWN_FAILED
             if _reason == SESSION_SPAWN_FAILED_REASON
             else SESSION_START_REGISTER_FAILED)
    return session_start_failure_entry(_code, message, reason=_reason)


def engine_never_started(runtime_session_id, last_message_at=None,
                         session_start_status=None) -> bool:
    return (not str(runtime_session_id or "").strip()
            and not str(last_message_at or "").strip()
            and not str(session_start_status or "").strip())


def engine_session_never_started(runtime_session_id, last_message_at=None,
                                 errors=None, started_at=None) -> bool:
    return engine_never_started(
        runtime_session_id, last_message_at,
        session_start_failure_status(errors, started_at=started_at))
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
_WORKSPACE_PATH_CODE = _WorkspaceErrorCode.WORKSPACE_PATH.value
_WORKSPACE_PERMISSION_CODE = _WorkspaceErrorCode.WORKSPACE_PERMISSION.value
_PREFLIGHT_WORKSPACE_CODES = frozenset((
    _WORKSPACE_PATH_CODE, _WORKSPACE_PERMISSION_CODE))
_WORKSPACE_ERROR_CODES = frozenset((
    _WORKSPACE_BASELINE_UNAVAILABLE_CODE, _WORKSPACE_BASELINE_MISMATCH_CODE,
    CREDENTIAL_UNAVAILABLE_CODE,
    _WorkspaceErrorCode.GIT_DISK_FULL.value,
    _WorkspaceErrorCode.WORKSPACE_NO_SPACE.value,
    _WORKSPACE_PATH_CODE, _WORKSPACE_PERMISSION_CODE))
_WORKSPACE_EVIDENCE_KEYS = (
    "workspace", "path", "permission", "reason", "root", "expected",
    "actual", "original_exception",
)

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
    """读条目里的结构化 error_code：dict 字段，或本仓合成文案 ``error_code=CODE`` 段。

    与 ``_error_code`` 的区别是不限定 code 集合——delivery 等非 workspace 码同样可读，
    使归因以推送点写入的结构化码为准，而不是英文 git 文案。
    """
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
    except Exception:  # noqa: BLE001 - 归因降级：解析器不可用时不影响失败落库
        pass
    return False


def is_credential_unavailable_error(text) -> bool:
    """凭据通道缺失的稳定错误码是否出现在本轮失败证据中。"""
    if isinstance(text, dict):
        if _error_code(text) == CREDENTIAL_UNAVAILABLE_CODE:
            return True
        text = text.get("message") or ""
    return _error_code(text) == CREDENTIAL_UNAVAILABLE_CODE


def _blocked_reason_fields(errors=None, error_frames=None, message="") -> dict:
    try:
        from src.domains.runtime.agents.termination_attribution import (
            resolve_blocked_kind_phase)
    except Exception:
        return {}
    combined = list(errors or []) + list(error_frames or [])
    return resolve_blocked_kind_phase(combined, str(message or ""))


def is_delivery_stage_error(text) -> bool:
    """推送失败是否可归入交付阶段：结构化码优先，推送措辞兜底。

    凭据/权限类标记不在此列——它们在别处归凭据/权限，本 Issue 要求与 permission
    区分，不能把同一文本在这里判成交付失败。
    """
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
    """推送点的结构化交付失败证据：原样返回命中条目（dict 不渲染成 ``error_code=``
    字符串再反解析），无结构化证据时返回空串，交回英文文案兜底。"""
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


def _stage_override(message: str, exit_code=None, upstream: str = "",
                    code: str = "") -> dict:
    cause = _term_cause_text(message, exit_code)
    if not upstream:
        upstream = infer_error_type(
            exit_code, classify_phase(exit_code, message, workspace_hint=False), message)
    error_type = code if code in _PREFLIGHT_WORKSPACE_CODES else WORKSPACE_SETUP_ERROR
    out = {"error_type": error_type, "phase": WORKSPACE_PHASE}
    if upstream and upstream != error_type:
        out["upstream_error_type"] = upstream
    if cause:
        out["cause"] = cause
    return out


def _resolve_attribution(message: str, exit_code=None, *, cause_label: str = "",
                         upstream: str = "", phase: str = "", error_type: str = "",
                         stage_text: str = "", full_cause: bool = False,
                         structured: dict = None):
    upstream = upstream or ""
    # ：worker 一手上报的结构化分类码（error_type/phase）优先于退出码推断。
    # fail_task 的 -1 是哨兵、不携带信号证据；只有真实终止信号（SIGKILL/SIGTERM）
    # 才是进程死因的强证据，此时以信号为准。
    if _is_real_termination(exit_code):
        structured = {}
    structured = structured if isinstance(structured, dict) else {}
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
    # ：凭据通道缺失先于通用 workspace 归因，error_type 与 permission 区分。
    if is_credential_unavailable_error(stage_text or message):
        return WORKSPACE_PHASE, CREDENTIAL_UNAVAILABLE_ERROR_TYPE, upstream, ""
    if is_workspace_stage_error(stage_text or message):
        _stage_value = stage_text or message
        stage = _stage_override(
            _stage_value, exit_code, upstream=upstream,
            code=_error_code(_stage_value))
        return (stage["phase"], stage["error_type"],
                stage.get("upstream_error_type", upstream), stage.get("cause", ""))
    # ：仓库归档是外部状态故障，优先于退出码推断（fail_task 的 -1
    # 哨兵不得把它误判成 ProcessKilled/terminated）。
    if _is_upstream_repo_unavailable(stage_text or message):
        _cause = (_term_cause_text(message, exit_code)
                  if _is_real_termination(exit_code) else "")
        return "execution", UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE, upstream, _cause
    if is_repo_archived_error(stage_text or message):
        _cause = (_term_cause_text(message, exit_code)
                  if _is_real_termination(exit_code) else "")
        return "execution", REPO_ARCHIVED_ERROR_TYPE, upstream, _cause
    # ：推送失败归入 delivery。与 workspace 同口径——四个收口入口
    # （exit/cascade/finalize/exception）都走这里，结构化错误码到达时不得被调用方
    # 显式 phase/error_type（如 cascade 的 recover）覆盖成别的阶段。
    if is_delivery_stage_error(stage_text or message):
        return DELIVERY_PHASE, DELIVERY_FAILED_ERROR_TYPE, upstream, ""
    _structured_phase = str(structured.get("phase") or "").strip()
    _structured_type = str(structured.get("error_type") or "").strip()
    _phase = phase or _structured_phase or classify_phase(exit_code, message)
    _etype = error_type or infer_error_type(
        exit_code, _phase, message, structured_type=_structured_type)
    cause_text = _term_cause_text(message, exit_code) if _is_real_termination(exit_code) else ""
    return _phase, _etype, upstream, cause_text


def classify_root_cause(info) -> str:
    data = info if isinstance(info, dict) else parse_failure_info(info)
    if not data:
        return ""
    # ：调度侧显式写入的根因优先——它带一手判据（elapsed/预算/心跳），
    # 不从 message 反推；只有已知枚举值才采信。
    _explicit = _normalize_root_cause(data.get("root_cause"))
    if _explicit:
        return _explicit
    error_type = str(data.get("error_type") or "")
    phase = str(data.get("phase") or "")
    # 超时终态已有独立结论标记（ completion_reason=timeout / finish_reason /
    # phase=timeout），统一归为 timeout，不让它落进笼统的 engine 桶。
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
    # ：交付阶段是独立根因桶，不落进 engine（否则「实现了没推出去」
    # 在事件视图显示为引擎故障，运维会先怀疑引擎）。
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
    """逐引擎失败诊断体（Issue #6564 验收 c）：只保留已知字段、截断、限量。

    失败事件需携带引擎集合与逐引擎桶 + device/instance，读侧（``parse_failure_info``）
    和写侧（``build_failure_info``）共用同一收口，避免两边字段口径漂移。
    """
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


def _sanitize_state_db_probe(value) -> dict:
    if not isinstance(value, dict) or not value:
        return {}
    out = {}
    for key in ("db_exists", "backup_exists"):
        if key in value:
            v = _coerce_bool(value.get(key))
            if v is not None:
                out[key] = v
    for key in ("db_bytes", "wal_bytes", "backup_count"):
        v = value.get(key)
        if v is None:
            continue
        try:
            out[key] = int(v)
        except (TypeError, ValueError):
            import logging
            logging.getLogger("devops-bot").warning(
                "failure_info: invalid state_db_probe %s %r, skipping", key, v)
    for key in ("integrity", "error", "probe_error"):
        v = _clip(value.get(key), MAX_FIRST_FRAME)
        if v:
            out[key] = v
    return out


def _sanitize_recent_tool_call(value) -> dict:
    if isinstance(value, dict):
        out = {}
        tool = _clip(value.get("tool"), MAX_ACTOR)
        if tool:
            out["tool"] = tool
        inp = _clip(value.get("input"), MAX_FIRST_FRAME)
        if inp:
            out["input"] = inp
        return out
    text = _clip(value, MAX_MESSAGE)
    return {"summary": text} if text else {}


def _sanitize_engine_secondary_diag(value) -> dict:
    if not isinstance(value, dict) or not value:
        return {}
    out = {}
    for key in ("engine", "retry_outcome"):
        v = _clip(value.get(key), MAX_ACTOR)
        if v:
            out[key] = v
    if "signal" in value:
        out["signal"] = _clip(value.get("signal"), MAX_ACTOR)
    cat = str(value.get("engine_failure_category") or "").strip().lower()
    if cat in _ENGINE_FAILURE_CATEGORIES:
        out["engine_failure_category"] = cat
    act = str(value.get("engine_failure_action") or "").strip().lower()
    if act in _ENGINE_FAILURE_ACTIONS:
        out["engine_failure_action"] = act
    for key in ("stderr_tail", "stdout_tail"):
        if key in value:
            out[key] = _clip(value.get(key), MAX_MESSAGE)
    for key in ("exit_code", "parsed_count", "text_count", "tool_count", "retry_attempt"):
        v = value.get(key)
        if v is None:
            continue
        try:
            out[key] = int(v)
        except (TypeError, ValueError):
            import logging
            logging.getLogger("devops-bot").warning(
                "failure_info: invalid secondary %s %r, skipping", key, v)
    probe = _sanitize_state_db_probe(value.get("state_db_probe"))
    if probe:
        out["state_db_probe"] = probe
    tool = _sanitize_recent_tool_call(value.get("recent_tool_call"))
    if tool:
        out["recent_tool_call"] = tool
    return out


def _sanitize_engine_secondary(value) -> dict:
    out = _sanitize_engine_secondary_diag(value)
    if not out:
        return {}
    if isinstance(value, dict):
        first = _sanitize_engine_secondary_diag(value.get("first_attempt"))
        if first:
            out["first_attempt"] = first
    return out


def engine_failure_records(entries=None, *, error_frames=None, errors=None) -> list:
    seen = set()
    records = []
    sources = []
    if entries is not None:
        sources.append(entries)
    if error_frames is not None:
        sources.append(error_frames)
    if errors is not None:
        sources.append(errors)
    for source in sources:
        for entry in (source or []):
            if not isinstance(entry, dict):
                continue
            if id(entry) in seen:
                continue
            seen.add(id(entry))
            if str(entry.get("error_code") or "") != ENGINE_ANOMALY_ERROR_CODE:
                continue
            records.append(entry)
    return records


def engine_failure_record(entries=None, *, error_frames=None, errors=None):
    records = engine_failure_records(entries, error_frames=error_frames, errors=errors)
    return records[-1] if records else None


def engine_failure_category(entries=None, *, error_frames=None, errors=None) -> str:
    last = engine_failure_record(entries, error_frames=error_frames, errors=errors)
    if not last:
        return ""
    cat = str(last.get("engine_failure_category") or "").strip().lower()
    return cat if cat in _ENGINE_FAILURE_CATEGORIES else ""


def engine_failure_secondary(*, error_frames=None, errors=None) -> dict:
    records = engine_failure_records(error_frames=error_frames, errors=errors)
    if not records:
        return {}
    last = records[-1]
    raw = {
        "engine": last.get("engine") or last.get("backend_name") or "",
        "engine_failure_category": engine_failure_category(
            error_frames=error_frames, errors=errors),
        "engine_failure_action": last.get("engine_failure_action") or "",
        "exit_code": last.get("exit_code"),
        "signal": (last.get("signal") or last.get("termination_signal") or ""),
        "state_db_probe": last.get("state_db_probe"),
        "recent_tool_call": last.get("recent_tool_call"),
        "parsed_count": last.get("parsed_count"),
        "text_count": last.get("text_count"),
        "tool_count": last.get("tool_count"),
        "retry_outcome": last.get("retry_outcome") or "",
        "retry_attempt": last.get("retry_attempt"),
    }
    for key in ("stderr_tail", "stdout_tail"):
        if key in last:
            raw[key] = last.get(key)
    first_raw = last.get("first_attempt")
    if not isinstance(first_raw, dict) and last.get("retry_attempt") is not None:
        first_raw = dict(records[0])
    if isinstance(first_raw, dict) and first_raw:
        raw["first_attempt"] = first_raw
    return _sanitize_engine_secondary(raw)


def engine_anomaly_task_entry(entries=None, *, error_frames=None, errors=None) -> dict:
    records = engine_failure_records(entries, error_frames=error_frames, errors=errors)
    if not records:
        return {}
    last = records[-1]
    diag = _sanitize_engine_secondary(last)
    if not diag:
        return {}
    entry = {"error_code": ENGINE_ANOMALY_ERROR_CODE}
    msg = _clip(last.get("message"), MAX_MESSAGE)
    if msg:
        entry["message"] = msg
    entry.update(diag)
    return entry


def looks_like_failure_reason(text) -> bool:
    """文本是否在陈述失败原因（而非任务自述的进度）。

    收口兜底用它区分「失败原因文本」与「进度叙述」：后者不得被复制成失败原因。
    """
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(hint in lowered for hint in _FAILURE_REASON_HINTS)


def _error_entry_text(entry) -> str:
    """errors / error_frames 条目归一为文本（dict 取 message/reason/error/detail）。

    复审 F2：文本字段全空但带结构化分类码（``error_code`` / ``raw_type``）的条目不得
    被当成空条目丢掉——用分类码本身充当证据文本（它是机器可读的一手陈述）。
    """
    if isinstance(entry, dict):
        # ：归因元数据帧不是失败叙述，不得进入 message 候选。
        try:
            from src.domains.runtime.agents.termination_attribution import (
                ATTRIBUTION_ERROR_CODE)
            if str(entry.get("error_code") or "") == ATTRIBUTION_ERROR_CODE:
                return ""
        except Exception:  # noqa: BLE001 - 归因模块不可用时保持既有口径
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
    """分类码归一：小写并去掉分隔符，使 ``context_window_exceeded`` 与
    ``CONTEXTWINDOWEXCEEDED`` / ``context-window-exceeded`` 等价。"""
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _structured_error_source(entry) -> str:
    """按结构化字段判定证据来源（复审 F2：结构化优先，文案回退）。"""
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
    """把一条条目拆成候选文本段（复合条目 ``engine exit_code=.., errors: A; B`` 拆段）。

    复合条目拆段后若没有任何一段可用，仍回退为整条文本——不得整条丢弃（复审 F1）。
    """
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
    """一手错误帧候选：原样产出，**绝不做关键词淘汰**（复审 F1）。

    ``error_frames`` 由引擎 JSONL 解析直接产出，按定义就是一手证据：不含任何关键词清单
    词的帧（如 ``socket hang up`` / ``upstream returned 502 Bad Gateway``）同样必须
    成为 message，来源标 ``unclassified``。
    """
    for entry in (error_frames or []):
        for text in _entry_segments(entry):
            yield text, entry


def _error_list_candidates(errors):
    """errors 列表候选（含本仓合成条目——只排序，不淘汰）。"""
    for entry in (errors or []):
        for text in _entry_segments(entry):
            yield text, entry


def _all_candidates(error_frames, errors):
    """候选全集：一手帧在前、errors 在后，各自保持出现顺序。"""
    yield from _first_hand_candidates(error_frames)
    yield from _error_list_candidates(errors)


def _error_source_for(text: str, entry=None) -> str:
    """证据来源标注（只标注，不参与淘汰）。

    判定顺序（复审 F2）：结构化分类码 > 引擎分类文案 > 失败原因措辞 > ``unclassified``。
    永远不返回空串——空串曾是「证据被关键词淘汰」的入口（复审 F1）。
    """
    structured = _structured_error_source(entry)
    if structured:
        return structured
    lowered = str(text or "").lower()
    if any(hint in lowered for hint in _ENGINE_CLASSIFIED_HINTS):
        return ERROR_SOURCE_ENGINE_CLASSIFIED
    if looks_like_failure_reason(text):
        return ERROR_SOURCE_TURN_ERROR
    return ERROR_SOURCE_UNCLASSIFIED


# 来源优先级（排序用）：引擎失败分类 > 失败原因措辞帧 > 无法细分的一手帧。
_SOURCE_RANK = {
    ERROR_SOURCE_ENGINE_CLASSIFIED: 0,
    ERROR_SOURCE_TURN_ERROR: 1,
    ERROR_SOURCE_UNCLASSIFIED: 2,
}


def select_failure_evidence(error_frames=None, errors=None) -> dict:
    """按优先级挑第一条一手失败证据，返回 ``{"message", "error_source"}``。

    排序依次为：非合成条目优先于本仓合成条目 > 来源优先级（engine_classified >
    turn_error > unclassified）> 出现顺序（``error_frames`` 组整体优先于 ``errors`` 组）。
    关键词清单只影响上述排序与 ``error_source`` 标注，**任何条目都不会仅因「不含关键词」
    被丢弃**（复审 F1）；只要有任何候选，必返回原文作为 message。无候选才返回空 dict，
    由调用方按进程退出信息兜底。
    """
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
    """进程退出口径：无一手失败证据时说明未捕获到错误帧。"""
    if exit_code is None:
        return "任务失败：未捕获到错误帧，任务自述仅为进度叙述（已移入 progress 字段）"
    return (f"任务失败（exit_code={exit_code}）：未捕获到错误帧，"
            f"任务自述仅为进度叙述（已移入 progress 字段）")


def resolve_failure_message(*, error_frames=None, errors=None, result: str = "",
                            exit_code=None) -> dict:
    """失败原因的单一选择器：一手证据 > 失败原因文本 > 进程退出口径。

    返回 ``{"message", "error_source", "progress"}``。进度叙述只在「不是失败原因」
    的前提下被移入 ``progress``，绝不与 message 同源复用（复审 F4：本身在陈述失败原因
    的 result 文本不得混入 ``progress``，否则该字段语义退化成「另一条失败原因」）。
    """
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


def infer_error_type(exit_code=None, phase: str = "", hint: str = "",
                     *, structured_type: str = "") -> str:
    # ：帧自带分类码时以它为准，退出码只作兜底——fail_task 的 -1 哨兵
    # 不是信号终止证据，不得覆盖上游已给出的失败分类。
    if str(structured_type or "").strip():
        return str(structured_type).strip()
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
    except Exception:  # noqa: BLE001 - 归因失败不得影响失败落库
        return {}


def _retry_fields(error_class: str = "", message: str = "", exit_code=None,
                  retryable=None, suggested_action: str = "",
                  action_label: str = "") -> dict:
    _ec = str(error_class or "").strip()
    _hints: dict = {}
    try:
        from src.domains.runtime.engine.transient_retry import (
            ACTION_MANUAL, ACTION_REDISPATCH, TASK_FAILURE, TRANSIENT,
            classify_for_failure_info, failure_hints)
        if _ec:
            _hints = failure_hints(_ec)
        else:
            _hints = classify_for_failure_info(exit_code, message)
            _ec = str(_hints.get("error_class") or "").strip()
    except Exception:  # noqa: BLE001 - 归因增强失败不得影响失败落库
        _hints = {}
        ACTION_MANUAL, ACTION_REDISPATCH = "manual_intervention", "redispatch"
        TASK_FAILURE, TRANSIENT = "task_failure", "upstream_transient"
        failure_hints = None
    _explicit_retryable = retryable is not None
    _retryable = retryable if _explicit_retryable else _hints.get("retryable")
    _action = suggested_action or _hints.get("suggested_action", "")
    _label = action_label or _hints.get("action_label", "")
    # ：可重试性与建议动作必须同侧。规范动作（redispatch /
    # manual_intervention）以 retryable 为准，自定义动作（如 retry_delivery_verify）
    # 保持调用方语义。
    if _retryable is not None and _action in ("", ACTION_REDISPATCH, ACTION_MANUAL):
        _expected = ACTION_REDISPATCH if _retryable else ACTION_MANUAL
        _action = _expected
        if failure_hints is not None:
            _label = failure_hints(
                TRANSIENT if _retryable else TASK_FAILURE)["action_label"]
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


MAX_CGROUP_EVENTS = _env_int("GRAPE_FAILURE_INFO_MAX_CGROUP_EVENTS", 32)
MAX_CGROUP_EVENT_KEY = _env_int("GRAPE_FAILURE_INFO_MAX_CGROUP_EVENT_KEY", 64)


def _sanitize_cgroup(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    events = raw.get("memory_events")
    ev_out = None
    if isinstance(events, dict) and events:
        parsed = {}
        for key, val in events.items():
            if len(parsed) >= MAX_CGROUP_EVENTS:
                break
            if isinstance(val, bool):
                continue
            _key = _clip(str(key or "").strip(), MAX_CGROUP_EVENT_KEY)
            if not _key:
                continue
            if isinstance(val, int):
                parsed[_key] = val
            elif isinstance(val, str):
                try:
                    parsed[_key] = int(val.strip())
                except ValueError:
                    continue
        ev_out = parsed or None
    out: dict = {"memory_events": ev_out}
    for key in ("memory_peak", "memory_max"):
        val = raw.get(key)
        num = None
        if key == "memory_max" and isinstance(val, str) and val.strip().lower() == "max":
            num = "max"
        elif isinstance(val, int) and not isinstance(val, bool):
            num = val
        elif isinstance(val, str):
            try:
                num = int(val.strip())
            except ValueError:
                num = None
        out[key] = num
    _baseline = raw.get("oom_kill_baseline")
    if isinstance(_baseline, int) and not isinstance(_baseline, bool):
        out["oom_kill_baseline"] = _baseline
    else:
        out["oom_kill_baseline"] = None
    return out


def _sanitize_worker_context(worker_context) -> dict:
    if not isinstance(worker_context, dict) or not worker_context:
        return {}
    ctx = {}
    _ver = _clip(worker_context.get("worker_version"), MAX_ACTOR)
    if _ver:
        ctx["worker_version"] = _ver
    if worker_context.get("upgrade_window") is not None:
        ctx["upgrade_window"] = bool(worker_context.get("upgrade_window"))
    _oom_val = worker_context.get("oom_score")
    if _oom_val is not None:
        try:
            ctx["oom_score"] = int(_oom_val)
        except (TypeError, ValueError):
            pass
    chain = worker_context.get("parent_chain")
    if isinstance(chain, list):
        from src.domains.runtime.agents.termination_attribution import (
            PARENT_CHAIN_DEPTH,
        )
        ctx["parent_chain"] = [_clip(c, MAX_ACTOR) for c in chain[:PARENT_CHAIN_DEPTH] if str(c or "").strip()]
    if "cgroup" in worker_context or isinstance(worker_context.get("cgroup"), dict):
        ctx["cgroup"] = _sanitize_cgroup(worker_context.get("cgroup"))
    return ctx


def apply_termination_attribution(info, attribution) -> dict:
    if not isinstance(info, dict) or not isinstance(attribution, dict):
        return info
    if not info.get("termination_signal"):
        _sig = _clip(attribution.get("termination_signal"), MAX_ERROR_TYPE)
        if _sig:
            info["termination_signal"] = _sig
    if not info.get("termination_source"):
        _src = _clip(attribution.get("termination_source"), MAX_PHASE)
        if _src:
            info["termination_source"] = _src
    if info.get("recoverable") is None and attribution.get("recoverable") is not None:
        info["recoverable"] = bool(attribution.get("recoverable"))
    if not info.get("worker_context"):
        _ctx = _sanitize_worker_context(attribution.get("worker_context"))
        if _ctx:
            info["worker_context"] = _ctx
    return info


def _redact_evidence_text(value) -> str:
    """证据文本统一脱敏 + 截断（token/密码等键值对，以及已知敏感模式）。"""
    try:
        text = str(value or "")
    except Exception:  # noqa: BLE001 - 异常对象降级为空证据
        return ""
    text = _INLINE_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", text)
    try:
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        text = RedactEngine().redact(text).text
    except Exception as _e:  # noqa: BLE001 - 脱敏失败不得阻断失败落库，fail-closed 返回占位符
        import logging
        logging.getLogger("devops-bot").warning(
            "evidence redact engine failed: %s", type(_e).__name__)
        return "[REDACTED]"
    return _clip(text, MAX_EVIDENCE_TEXT)


def redact_failure_text(value, limit: int = MAX_MESSAGE) -> str:
    return _clip(_redact_evidence_text(value), limit)


def sanitize_evidence(evidence) -> dict:
    """归一化失败证据区：只保留已知字段，文本脱敏/截断，标量原样。

    Issue ：evidence 由 executor 退出收敛点产出（stderr 尾部 / JSONL 尾部 /
    计数 / 耗时 / 脱敏启动参数等），本函数是落库前的最后一道边界，确保新字段不会
    把超长或敏感内容带进 events.failure_info。
    """
    if not isinstance(evidence, dict) or not evidence:
        return {}
    out: dict = {}
    for key in _EVIDENCE_SCALAR_KEYS:
        if key not in evidence or evidence.get(key) is None:
            continue
        value = evidence.get(key)
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = value
        else:
            out[key] = _clip(value, MAX_ERROR_TYPE)
    for key in _EVIDENCE_TEXT_KEYS:
        value = evidence.get(key)
        if value:
            out[key] = _redact_evidence_text(value)
    return out


_UPSTREAM_NUMERIC_KEYS = ("upstream_http_status", "upstream_retry_attempts",
                          "upstream_retry_max")


def _normalize_upstream_evidence(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    host = _clip(raw.get("upstream_gateway"), MAX_ACTOR)
    if host:
        out["upstream_gateway"] = host
    for key in _UPSTREAM_NUMERIC_KEYS:
        val = raw.get(key)
        if val is None:
            continue
        try:
            out[key] = int(val)
        except (TypeError, ValueError):
            continue
    return out


def _workspace_evidence_fields(error_frames=None, errors=None) -> dict:
    for entry in list(error_frames or []) + list(errors or []):
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("error_code") or entry.get("error_type") or "")
        if code not in _PREFLIGHT_WORKSPACE_CODES:
            continue
        out = {}
        if entry.get("error_type"):
            out["error_type"] = str(entry.get("error_type"))
        if entry.get("error_code"):
            out["error_code"] = str(entry.get("error_code"))
        for key in _WORKSPACE_EVIDENCE_KEYS:
            val = entry.get(key)
            if val not in (None, ""):
                out[key] = redact_failure_text(val)
        if entry.get("original_error") and not out.get("original_exception"):
            out["original_exception"] = redact_failure_text(entry.get("original_error"))
        if not out.get("workspace") and out.get("path"):
            out["workspace"] = out["path"]
        return out
    return {}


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
                       root_cause: str = "", worktree_archive=None,
                       http_status=None, vcs_error_code: str = "",
                       ledger_vcs_mismatch=None, repo_key: str = "",
                       patch_delivery=None,
                       evidence=None, runtime_health: str = "",
                       attempt=None, secondary=None,
                       timeout_snapshot=None, upstream_evidence=None,
                       session_start_status: str = "", workspace_error=None) -> dict:
    """构造结构化失败原因；字段统一截断，便于落库与前端分字段展示。

    Issue ：message 若带 PortNotBound / ModuleNotFoundError 特征，自动补齐
    ``port`` / ``module``；调用方显式传值优先。

    Issue ：``error_code``（如 LLM_CRED_MISSING / ENV_ASSEMBLY_*）为可选
    机器可读码——仅非空时写入，既有消费方（无该字段的历史数据）不受影响。

    Issue ：``error_source``（turn_error / engine_classified / process_exit）标记
    失败原因的证据来源；``progress`` 存放任务自述的进度叙述（辅助字段，不与 message
    同源）。两者仅非空时写入，历史数据与既有消费方结构不变。
    Issue ：仓库归档失败自动补齐 ``repo_archived`` 结构化字段（失败分类 /
    失败层 / request-id / 失败时间点 / 恢复指引），使任务结果可区分「仓库状态
    故障」与「代码交付失败」。

    Issue ：自动补齐可重试提示（``retryable`` / ``suggested_action`` /
    ``action_label``），与 transient_retry 分类口径一致。

    Issue ：``engines`` 为逐引擎失败诊断（id/名/归类桶/device/instance），
    仅非空时写入，供失败事件定位具体引擎。

    Issue ：``evidence``（退出证据包）与 ``runtime_health``（normal/degraded）
    仅在非空时写入；``attempt`` 为重试序号（1 为首跑，2 为受控重试），既有字段语义不变。
    """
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
        # ：沙箱实例关联键，缺值显式 None（JSON null），
        # 不使用 "n/a" 字符串（跨仓对账需区分「确实没有」与「字段未采」）。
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
    # ：引擎 parse_output 的结构化失败分类（如 provider_empty_response）；
    # 终态推导按它区分「空响应可重试」与普通 failed，不依赖文案指纹。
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
    # MissingTasksComplete 归因的次级证据字段（原始消息 + 收尾调用次数）。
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
    # ：上游仓库不可用优先于通用分类，补齐结构化诊断（repo_key / HTTP /
    # VCS 错误码 / 台账不一致标志）与补丁降级交付通道。
    _is_upstream = (
        _ec == UPSTREAM_REPO_UNAVAILABLE
        or str(failure_category or "") == FAILURE_CATEGORY_UPSTREAM_REPO
        or _is_upstream_repo_unavailable(_message))
    if _is_upstream:
        info.update(_upstream_failure_enrichment(
            _message, error_code=_ec, reason=reason, http_status=http_status or 0,
            vcs_error_code=vcs_error_code, ledger_vcs_mismatch=ledger_vcs_mismatch,
            repo_key=repo_key, failure_layer=failure_layer,
            request_id=request_id, failed_at=failed_at, recovery=recovery,
            worktree_dir=""))
        if patch_delivery and isinstance(patch_delivery, dict):
            info["patch_delivery"] = patch_delivery
        info["phase"] = "execution"
        info["phase_label"] = PHASE_LABELS.get("execution", "执行阶段")
    # ：归档失败优先于通用分类，统一补齐结构化证据字段。
    elif is_repo_archived_error(_message) or _ec == REPO_ARCHIVED:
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
        if not _layer:
            try:
                from src.domains.runtime.engine.failure_layers import (
                    classify_task_failure_layer as _classify_layer)
                _layer = _clip(_classify_layer(_ec, _message), MAX_PHASE)
            except Exception:
                _layer = ""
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
    # ：自动补齐可重试提示字段。
    info.update(_retry_fields(
        error_class=error_class, message=message, exit_code=exit_code,
        retryable=retryable, suggested_action=suggested_action,
        action_label=action_label))
    _engines = _sanitize_engines(engines)
    if _engines:
        info["engines"] = _engines
    # ：信号终止归因（来源/信号/worker 上下文）随 failure_info 落库，
    # 事件详情与 CLI 可直接按 termination_source 查询。
    _sig = _clip(termination_signal, MAX_ERROR_TYPE)
    if _sig:
        info["termination_signal"] = _sig
    _src = _clip(termination_source, MAX_PHASE)
    if _src:
        info["termination_source"] = _src
    if isinstance(worker_context, dict) and worker_context:
        ctx = _sanitize_worker_context(worker_context)
        if ctx:
            info["worker_context"] = ctx
    if recoverable is not None:
        info["recoverable"] = bool(recoverable)
    # ：根因枚举仅接受已知值，未知值不落库（读侧不被脏串误导）。
    _rc = _normalize_root_cause(root_cause)
    if _rc:
        info["root_cause"] = _rc
    # ：交付物归档取证（归档路径/快照标识或工作区仍保留），供恢复与审计。
    _wa = _sanitize_worktree_archive(worktree_archive)
    if _wa:
        info["worktree_archive"] = _wa
    _evidence = sanitize_evidence(evidence)
    if _evidence:
        info["evidence"] = _evidence
    _rh = _clip(runtime_health, MAX_PHASE)
    if _rh:
        info["runtime_health"] = _rh
    _sstatus = _clip(session_start_status, MAX_PHASE).lower()
    if _sstatus:
        info["session_start_status"] = _sstatus
    if attempt is not None:
        try:
            info["attempt"] = int(attempt)
        except (TypeError, ValueError):
            pass
    _secondary = _sanitize_engine_secondary(secondary)
    if _secondary:
        info["secondary"] = _secondary
    info.update(_normalize_timeout_snapshot(timeout_snapshot))
    info.update(_normalize_upstream_evidence(upstream_evidence))
    _we = workspace_error if isinstance(workspace_error, dict) else {}
    if _we:
        _we_clean = {}
        for key in ("error_type", "error_code", *_WORKSPACE_EVIDENCE_KEYS):
            val = _we.get(key)
            if val not in (None, ""):
                if key in ("error_type", "error_code"):
                    _we_clean[key] = _clip(val, MAX_MESSAGE)
                else:
                    _we_clean[key] = redact_failure_text(val)
        if _we_clean:
            info["workspace_error"] = _we_clean
            for key in _WORKSPACE_EVIDENCE_KEYS:
                val = _we_clean.get(key)
                if val not in (None, "") and not info.get(key):
                    info[key] = val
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
    # ：error_code（机器可读失败码）随结构化字段一并保留，
    # 供 events detail 的 failure_info 区分 LLM_CRED_MISSING / ENV_ASSEMBLY_*。
    # ：error_source / progress（证据来源与进度叙述）同样原样保留，
    # 读侧不得丢弃，否则事件详情无法判定失败原因的证据强度。
    for key in ("error_type", "phase", "phase_label", "message", "runtime", "agent",
                "error_code", "error_kind", "error_source", "upstream_error_type", "cause",
                # ：仓库归档失败的结构化证据字段随失败原因一并保留。
                "failure_category", "failure_layer", "request_id", "failed_at",
                "recovery", "reason",
                # ：信号终止归因随失败原因一并保留。
                "termination_signal", "termination_source",
                # ：调度侧收口根因（timeout/engine_death/worker_death/
                # no_progress_heartbeat_alive）随 failure_info 一并保留。
                "root_cause",
                # ：上游仓库不可用诊断字段随失败原因保留。
                "vcs_error_code", "repo_key",
                # ：运行时健康随失败归因保留。
                "runtime_health",
                "verdict", "blocked_reason", "resume_entry"):
        val = data.get(key)
        if val is not None and str(val).strip():
            out[key] = _clip(
                val, MAX_MESSAGE if key in (
                    "message", "cause", "recovery", "blocked_reason") else MAX_ACTOR)
    if data.get("progress") is not None and str(data.get("progress")).strip():
        out["progress"] = _clip(data.get("progress"), MAX_PROGRESS)
    # ：worker 上下文与可恢复标记随 failure_info 读取保留。
    if isinstance(data.get("worker_context"), dict) and data.get("worker_context"):
        out["worker_context"] = data.get("worker_context")
    # ：交付物归档取证随失败/取消终态保留，读侧不被丢弃。
    _wa = _sanitize_worktree_archive(data.get("worktree_archive"))
    if _wa:
        out["worktree_archive"] = _wa
    if "recoverable" in data and data.get("recoverable") is not None:
        out["recoverable"] = bool(data.get("recoverable"))
    out.update(_normalize_upstream_evidence(data))
    if data.get("repo_state_fault") is not None:
        out["repo_state_fault"] = bool(data.get("repo_state_fault"))
    if data.get("upstream_repo_unavailable") is not None:
        out["upstream_repo_unavailable"] = bool(data.get("upstream_repo_unavailable"))
    if data.get("ledger_vcs_mismatch") is not None:
        out["ledger_vcs_mismatch"] = bool(data.get("ledger_vcs_mismatch"))
    if data.get("http_status") is not None:
        try:
            out["http_status"] = int(data.get("http_status"))
        except (TypeError, ValueError):
            pass
    if isinstance(data.get("patch_delivery"), dict) and data.get("patch_delivery"):
        out["patch_delivery"] = data.get("patch_delivery")
    if isinstance(data.get("diagnostic"), dict) and data.get("diagnostic"):
        out["diagnostic"] = data.get("diagnostic")
    _secondary = _sanitize_engine_secondary(data.get("secondary"))
    if _secondary:
        out["secondary"] = _secondary
    _attr_caps = {"module": MAX_MODULE, "port": MAX_ACTOR,
                  "first_frame": MAX_FIRST_FRAME}
    for key in _ATTRIBUTION_KEYS:
        val = data.get(key)
        if val is not None and str(val).strip():
            out[key] = _clip(val, _attr_caps.get(key, MAX_FIRST_FRAME))
    # ：可重试提示字段原样保留，旧事件缺字段不补（前端降级原文案）。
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
    # ：sandbox_id 显式 null 也要保留（缺值与字段缺失语义不同）。
    if "sandbox_id" in data:
        _sid = data.get("sandbox_id")
        out["sandbox_id"] = (_clip(_sid, MAX_ACTOR)
                             if _sid not in (None, "") else None)
    # ：证据区与重试序号随失败归因落库，读取侧原样保留。
    _evidence = sanitize_evidence(data.get("evidence"))
    if _evidence:
        out["evidence"] = _evidence
    if "attempt" in data and data.get("attempt") is not None:
        try:
            out["attempt"] = int(data.get("attempt"))
        except (TypeError, ValueError):
            pass
    # ：终态三元组（finish_reason/terminal/stalled）随失败归因落库，
    # 读取侧必须原样保留，否则会被 parse 丢成「无终态语义」。
    if data.get("finish_reason"):
        out["finish_reason"] = _clip(data.get("finish_reason"), MAX_PHASE)
    # ：timeout_failed 的独立终态结论（completion_reason=timeout）随失败归因
    # 落库，读取侧原样保留，事件详情/列表可直接区分超时终态与普通失败。
    if data.get("completion_reason"):
        out["completion_reason"] = _clip(data.get("completion_reason"), MAX_PHASE)
    # ：完成证据标记随 completed 终态落库，读取侧必须原样保留，
    # 否则「退出码被完成证据覆盖」在事件详情/统计里不可见。
    if data.get("completion_evidence"):
        out["completion_evidence"] = _clip(data.get("completion_evidence"), MAX_PHASE)
    if isinstance(data.get("evidence"), list):
        out["evidence"] = [str(e) for e in data.get("evidence")][:16]
    for _flag in ("exit_code_ignored_with_completion_evidence", "awaiting_verify"):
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
    # ：补偿时透传的原始证据（最后已知事件 / 原始 task/event 关联）。
    # 读取侧必须原样保留，否则 sweeper 补偿后详情只能看到笼统的「原始回报丢失」。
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
    # ：补偿在原始证据缺失时组装的替代证据与挂起诊断字段必须原样回读，
    # 否则事件详情/审计只看到「原始回报丢失」，无法定位失败阶段。
    if isinstance(data.get("alternative_evidence"), dict) and data.get("alternative_evidence"):
        out["alternative_evidence"] = data.get("alternative_evidence")
    if isinstance(data.get("stall_evidence"), dict) and data.get("stall_evidence"):
        out["stall_evidence"] = data.get("stall_evidence")
    # MissingTasksComplete 归因的次级字段随失败原因读回，事件详情可直接判定。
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
    for key in _WORK_BRANCH_FAILURE_KEYS:
        if key in data:
            out[key] = _clip(data.get(key), MAX_ACTOR)
    if data.get("session_start_status"):
        out["session_start_status"] = _clip(
            data.get("session_start_status"), MAX_PHASE).lower()
    if isinstance(data.get("workspace_error"), dict) and data.get("workspace_error"):
        _we = data.get("workspace_error")
        _we_out = {}
        for _k in ("error_type", "error_code", *_WORKSPACE_EVIDENCE_KEYS):
            _val = _we.get(_k)
            if _val not in (None, ""):
                if _k in ("error_type", "error_code"):
                    _we_out[_k] = _clip(_val, MAX_MESSAGE)
                else:
                    _we_out[_k] = redact_failure_text(_val)
        if _we_out:
            out["workspace_error"] = _we_out
    for _k in _WORKSPACE_EVIDENCE_KEYS:
        if data.get(_k) not in (None, ""):
            out[_k] = redact_failure_text(data.get(_k))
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
    """补齐调用方未提供的字段，保证返回的失败原因非空可读。

    - message 缺失 → 按证据优先级取一手错误（error_frames / errors），无证据时
      只接受「像失败原因」的 result，进度叙述移入 progress（Issue ）；
    - phase 缺失 → 按 exit_code 与 message 推断；
    - error_type 缺失 → 按 phase 推断；结构化失败条目（errors）同样参与阶段归因，
      只有结构化码而无英文文案时也能落到 delivery/workspace，而不是退回 execution；
    - error_code 缺失 → 从结构化失败条目回填；
    - runtime / agent 缺失 → 用事件行里的值回填。
    """
    info = parse_failure_info(raw)
    _entry = _attribution_entry(errors)
    resolved_exit_code = info.get("exit_code", exit_code)
    _term_retry = (_terminated_retry_fields()
                   if _is_real_termination(resolved_exit_code) else {})
    _frame_cls = ({} if _term_retry
                  else _structured_frame_classification(error_frames))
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
    phase, error_type, upstream, cause = _resolve_attribution(
        message, resolved_exit_code,
        cause_label=cause_label,
        upstream=info.get("upstream_error_type", ""),
        phase=info.get("phase") or "",
        error_type=info.get("error_type") or "",
        stage_text=_stage_evidence(errors, result),
        structured=_frame_cls)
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
        error_code=(info.get("error_code")
                    or str(_entry.get("error_code") or "")
                    or str(_frame_cls.get("error_code") or "")),
        error_kind=info.get("error_kind") or str(_frame_cls.get("error_kind") or ""),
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
        error_class=(str(_term_retry.get("error_class") or "")
                    or info.get("error_class")
                    or str(_frame_cls.get("error_class") or "")),
        retryable=(False if _term_retry
                   else (info.get("retryable") if info.get("retryable") is not None
                         else _frame_cls.get("retriable"))),
        suggested_action=(str(_term_retry.get("suggested_action") or "")
                          or info.get("suggested_action")
                          or str(_frame_cls.get("suggested_action") or "")),
        action_label=(str(_term_retry.get("action_label") or "")
                      or info.get("action_label")
                      or str(_frame_cls.get("action_label") or "")),
        manual_redispatch_required=bool(info.get("manual_redispatch_required")),
        compensation_attempted=bool(info.get("compensation_attempted")),
        compensation_exhausted=bool(info.get("compensation_exhausted")),
        suggested_command=info.get("suggested_command", ""),
        task_complete_calls=info.get("task_complete_calls"),
        last_agent_message=info.get("last_agent_message", ""),
        upstream_message=info.get("upstream_message", ""),
        sandbox_id=info.get("sandbox_id"),
        engines=info.get("engines"),
        termination_signal=info.get("termination_signal", ""),
        termination_source=info.get("termination_source", ""),
        worker_context=info.get("worker_context"),
        recoverable=info.get("recoverable"),
        http_status=(info.get("http_status")
                     if info.get("http_status") is not None
                     else _entry.get("http_status")),
        vcs_error_code=(info.get("vcs_error_code")
                        or str(_entry.get("vcs_error_code") or "")),
        ledger_vcs_mismatch=(info.get("ledger_vcs_mismatch")
                             if info.get("ledger_vcs_mismatch") is not None
                             else _entry.get("ledger_vcs_mismatch")),
        repo_key=(info.get("repo_key")
                  or str(_entry.get("repo_key") or "")),
        patch_delivery=(info.get("patch_delivery")
                        or _entry.get("patch_delivery")),
        evidence=info.get("evidence"),
        runtime_health=info.get("runtime_health", ""),
        attempt=info.get("attempt"),
        secondary=(info.get("secondary")
                   or engine_failure_secondary(error_frames=error_frames, errors=errors)),
        session_start_status=info.get("session_start_status", ""),
        workspace_error=(info.get("workspace_error")
                         or _workspace_evidence_fields(
                             error_frames, list(errors or []) + [result])
                         or None),
    )
    for _key in ("verdict", "blocked_reason", "resume_entry"):
        if info.get(_key):
            finalized[_key] = _clip(
                info.get(_key),
                MAX_MESSAGE if _key == "blocked_reason" else MAX_ACTOR)
    # ：收尾兜底重建时必须保留补偿路径附加的原始 task/event 关联与最后
    # 已知事件；否则 update_event_complete 会把它们从 failure_info 里洗掉。
    if info.get("stack_summary"):
        finalized["stack_summary"] = _clip(info.get("stack_summary"), MAX_MESSAGE)
    # ：替代证据与终态三元组不能在收尾重建时被洗掉（补偿事件需要可诊断）。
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
    """Issue #4448：构造全链路统一终止原因文案。

    形如 ``SIGTERM(cause=user_cancel) exit_code=-15``：
    - 信号名取自负数 exit_code（-15→SIGTERM / -9→SIGKILL），未知信号回落 SIGKILL
      语境之外的字面 ``signal(<n>)``；
    - cause 缺省时输出 ``cause=unknown``（调用方兜底口径由 infer_term_cause 决定）。

    Issue ：``include_sandbox_id=True`` 时摘要附 ``sandbox_id``；缺值用显式
    ``null``（不再用 ``n/a``），便于跨仓对账区分「确实没有」与「字段未采」。
    """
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
    """Issue #4448：负数 exit_code 的终止原因推断（无登记上报的兜底口径）。

    Issue ：优先级：显式 ``cause=`` 标签 > 文本线索（超时 / 取消 / daemon
    退出）> ``unknown_termination``。无平台侧证据时不再把兜底值写成断言值
    ``sandbox_evict``（否则监控把未归因死亡记成沙箱驱逐）。
    非负 exit_code 一律返回空串（信号归因只对负数退出码有意义）。
    """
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
    """从一手错误帧里提结构化分类码与可重试标记（引擎 parse_output 产出）。

    返回 ``(error_kind, retriable)``；无结构化帧时均为空/None，收口按既有口径
    从文案与退出码推断。显式 ``retriable=False`` 是有效结论，不按缺失处理。
    """
    kind = ""
    retriable = None
    for frame in (error_frames or []):
        if not isinstance(frame, dict):
            continue
        if not kind:
            kind = str(frame.get("error_kind") or "").strip()
        if retriable is None and frame.get("retriable") is not None:
            _flag = _coerce_bool(frame.get("retriable"))
            if _flag is not None:
                retriable = _flag
    return kind, retriable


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


def _upstream_fields(error_frames=None, errors=None) -> dict:
    """Issue #7621：从结构化错误条目提取上游 provider 证据（网关主机/状态码/重试次数）。"""
    keys = ("upstream_gateway", "upstream_http_status",
            "upstream_retry_attempts", "upstream_retry_max")
    for entry in list(error_frames or []) + list(errors or []):
        if not isinstance(entry, dict):
            continue
        found = {k: entry[k] for k in keys
                 if entry.get(k) is not None and str(entry.get(k)).strip()}
        if found:
            return found
    return {}


def _attribution_entry(errors):
    """从结构化失败条目里选出收口要落库/按码归因的那一条。

    只认推送/凭据/仓库归档这几类写终态的稳定码，避免中间诊断条目把 error_code
    覆盖成别的码。返回空 dict 表示无结构化证据。
    """
    settle = (REPO_ARCHIVED, UPSTREAM_REPO_UNAVAILABLE,
              DELIVERY_FAILED_CODE, CREDENTIAL_UNAVAILABLE_CODE)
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
    """归因用的阶段证据：workspace 优先，其次 delivery；保留结构化条目本身。"""
    _texts = [result] + list(errors or [])
    return (_workspace_stage_text(_texts)
            or _delivery_stage_text(list(errors or []) + [result]))


_WORK_BRANCH_FAILURE_KEYS = ("work_branch_source", "work_branch_declared",
                             "work_branch_injected", "event_type", "backend")


def _work_branch_attribution(errors, error_frames=None) -> dict:
    for entry in list(error_frames or []) + list(errors or []):
        if not isinstance(entry, dict):
            continue
        if "work_branch_source" not in entry and "work_branch_declared" not in entry:
            continue
        return {key: _clip(entry.get(key), MAX_ACTOR)
                for key in _WORK_BRANCH_FAILURE_KEYS}
    return {}


def failure_info_for_exit(errors=None, result: str = "", exit_code=None,
                          fake_completion: bool = False, cause: str = "",
                          error_class: str = "", error_frames=None,
                          sandbox_id=None, *,
                          error_code: str = "", error_type: str = "",
                          phase: str = "", evidence=None, runtime_health: str = "",
                          attempt=None) -> dict:
    """执行流结束失败时构造归因：区分假完成 / 超时 / 被 kill / 普通非零退出。

    Issue ：``cause`` 显式传入或 result 文本携带 ``cause=`` 标签时，用标签
    细化 phase / error_type，并把统一文案并入 message；无标签时保持既有行为
    （ 回归保护：killed → terminated / ProcessKilled）。

    Issue ：message 改由 ``resolve_failure_message`` 按证据优先级选择——
    ``error_frames``（turn/stream 级 error 帧）> errors 中的引擎失败分类 >
    通用进程退出口径；``result``（任务自述）不再直接充当失败原因。

    Issue ：``error_class`` 显式传入时按该类固定可重试建议；否则按失败文案
    推断（network error / 流中断 → upstream_transient 可重试）。

    Issue ：调用方可显式传入引擎协议失败面（error_code/error_type/phase）与
    证据包/运行时健康/重试序号，显式值优先于文本推断；未传时既有推断不变。
    """
    resolved = resolve_failure_message(
        error_frames=error_frames, errors=errors, result=result, exit_code=exit_code)
    message = resolved["message"]
    _blocked_fields = _blocked_reason_fields(
        errors, error_frames, str(message or ""))
    _explicit = _explicit_attribution_entry(error_frames, errors)
    _error_kind, _frame_retriable = _structured_frame_fields(error_frames)
    _upstream = _upstream_fields(error_frames, errors)
    _frame_cls = _structured_frame_classification(error_frames)
    # 真实信号终止时帧分类描述的是 worker 死因，不是可重试的任务失败分类。
    _term_retry = (_terminated_retry_fields()
                   if _is_real_termination(exit_code) and not _blocked_fields else {})
    if _term_retry:
        _frame_cls = {}
        _frame_retriable = False
    # ：worker 显式上报的结构化归档证据优先（文本可能不含 marker），
    # 保留其 error_code / reason / request-id / 失败层 / 时间点。
    _structured: dict = _attribution_entry(errors)
    # ：根因枚举只采信收口诊断（写终态）与已选定的结构化条目，避免
    # shadow / 重派等中间诊断把任务随后真实失败的归因误标为 timeout。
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
    _empty_output_msg_from_signature = False
    _empty_output = bool(fake_completion)
    try:
        from src.domains.runtime.engine.transient_retry import (
            EMPTY_OUTPUT, classify_priority_failure, is_empty_output_signature)
    except Exception:  # noqa: BLE001 - 分类增强失败不得影响失败落库
        EMPTY_OUTPUT = _EMPTY_OUTPUT_FALLBACK

        def classify_priority_failure(_exit_code, _text, has_output=True):
            return None

        def is_empty_output_signature(_text):
            return False
    _ec_explicit = str(error_class or "").strip()
    if (not _empty_output and not _explicit
            and (not _ec_explicit or _ec_explicit == EMPTY_OUTPUT)):
        _message_sig = bool(is_empty_output_signature(message))
        _result_sig = bool(is_empty_output_signature(result))
        _empty_output_msg_from_signature = _message_sig or _result_sig
        if _empty_output_msg_from_signature or _ec_explicit == EMPTY_OUTPUT:
            _empty_output = True
    if _empty_output:
        _probe_texts = [message, result]
        try:
            for _ptxt, _ in _all_candidates(error_frames, errors):
                _probe_texts.append(_ptxt)
        except Exception:  # noqa: BLE001 - 证据枚举失败按已取文本判定
            pass
        for _ptxt in _probe_texts:
            if not str(_ptxt or "").strip():
                continue
            _priority = classify_priority_failure(exit_code, str(_ptxt), has_output=False)
            if _priority is not None:
                error_class = _priority["error_class"]
                _frame_retriable = None
                _empty_output = False
                break
    if _empty_output:
        _ec = _ec_explicit or (
            EMPTY_OUTPUT if (exit_code is None or exit_code == 0
                             or _empty_output_msg_from_signature) else "")
        if _empty_output_msg_from_signature:
            _msg = ((str(message or "").strip() if _message_sig
                     else str(result or "").strip())
                    or "引擎正常退出但无可信产出，判定为未完成")
        else:
            _msg = str(result or "").strip() or "引擎正常退出但无可信产出，判定为未完成"
        return build_failure_info(
            error_type="FakeCompletion", phase="completion_gate",
            message=_msg, exit_code=exit_code, error_class=_ec,
            error_code=str(_structured.get("error_code") or ""),
            error_kind=_error_kind, root_cause=_root_cause,
            evidence=evidence,
            runtime_health=runtime_health, attempt=attempt,
            secondary=engine_failure_secondary(error_frames=error_frames, errors=errors))
    _cause = str(cause or "").strip() or parse_term_cause(result, errors)
    stage_text = _stage_evidence(errors, result)
    # ：展示文本可能被截断掉 request-id，从完整 errors 兜底提取。
    _req_id = str(_structured.get("request_id") or "") or extract_request_id(message)
    if not _req_id:
        for _ev in (errors or []):
            _req_id = extract_request_id(_ev)
            if _req_id:
                break
    _in_phase, _in_error_type = str(phase or "").strip(), str(error_type or "").strip()
    phase, error_type, upstream, cause_text = "", "", "", ""
    if _explicit:
        from src.domains.runtime.engine.delivery_verify import (
            COMPLETION_GATE_PHASE, DELIVERY_UNVERIFIED_ERROR_TYPE)
        phase = str(_explicit.get("phase") or "").strip() or COMPLETION_GATE_PHASE
        error_type = (str(_explicit.get("error_type") or "").strip()
                      or DELIVERY_UNVERIFIED_ERROR_TYPE)
        _explicit_message = str(
            _explicit.get("message") or _explicit.get("reason") or "").strip()
        if _explicit_message:
            message = _explicit_message
    else:
        phase, error_type, upstream, cause_text = _resolve_attribution(
            message, exit_code,
            cause_label=_cause if _cause in TERM_CAUSES else "",
            stage_text=stage_text, full_cause=True, structured=_frame_cls)
        if _blocked_fields:
            phase = _blocked_fields["phase"]
            error_type = _blocked_fields["error_type"]
            upstream = ""
            cause_text = ""
    if _in_phase:
        phase = _in_phase
    if _in_error_type:
        error_type = _in_error_type
    _workspace_error = _workspace_evidence_fields(error_frames, errors)
    _ws_code = str(_workspace_error.get("error_code")
                   or _workspace_error.get("error_type") or "")
    if _ws_code in _PREFLIGHT_WORKSPACE_CODES and not _explicit and not _in_error_type:
        phase = WORKSPACE_PHASE
        error_type = _ws_code
    if (not _explicit and not _blocked_fields
            and _cause in TERM_CAUSES and _is_real_termination(exit_code)):
        if f"cause={_cause}" not in message:
            message = f"{cause_text} | {message}"
        # ：终止摘要附 sandbox_id（缺值显式 null），供跨仓对账。
        if sandbox_id and "sandbox_id=" not in message:
            message = f"{message} sandbox_id={sandbox_id}"
    _term_attr = None
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_summary, extract_attribution)
        _term_attr = extract_attribution(error_frames, errors)
        if _term_attr and _blocked_fields:
            from src.domains.runtime.agents.termination_attribution import (
                RECOVERABLE_SOURCES)
            if str(_term_attr.get("termination_source") or "") in RECOVERABLE_SOURCES:
                _term_attr = {**_term_attr, "termination_source": "unknown",
                              "recoverable": False}
        if _term_attr and not _blocked_fields:
            _summ = attribution_summary(_term_attr)
            if _summ and "termination_source=" not in message:
                message = f"{message} | {_summ}" if message else _summ
    except Exception:  # noqa: BLE001 - 归因提取失败不得阻断失败落库
        _term_attr = None
    if _blocked_fields and _blocked_fields.get("message"):
        _bm = str(_blocked_fields["message"])
        if _bm and _bm not in message:
            message = _bm if not message else f"{_bm} | {message}"
    _info = build_failure_info(
        error_type=error_type,
        phase=phase,
        message=message or f"任务失败（exit_code={exit_code}）",
        exit_code=exit_code,
        error_source=resolved["error_source"],
        progress=resolved["progress"],
        upstream_error_type=upstream,
        cause=cause_text,
        sandbox_id=sandbox_id,
        error_kind=_error_kind or str(_frame_cls.get("error_kind") or ""),
        error_code=(str(_explicit.get("error_code") or "")
                    or str(error_code or "")
                    or str(_structured.get("error_code") or "")
                    or str(_frame_cls.get("error_code") or "")),
        request_id=_req_id,
        failed_at=str(_structured.get("failed_at") or ""),
        failure_layer=str(_structured.get("failure_layer") or ""),
        recovery=str(_structured.get("recovery") or ""),
        reason=str(_explicit.get("reason") or _structured.get("reason") or ""),
        root_cause=_root_cause,
        error_class=(str(_term_retry.get("error_class") or "")
                     or str(error_class or "").strip()
                     or str(_frame_cls.get("error_class") or "")
                     or _frame_error_class(error_frames)),
        retryable=(_explicit.get("retryable") if "retryable" in _explicit
                   else (False if _blocked_fields else _frame_retriable)),
        suggested_action=(
            str(_explicit.get("suggested_action") or "")
            or str(_frame_cls.get("suggested_action") or "")
            or str(_term_retry.get("suggested_action") or "")
            or ({
                "credential": "fix_credential_config",
                "permission": "grant_repo_permission",
                "account_security": "complete_account_security",
            }.get((_blocked_fields or {}).get("kind") or "",
                  "fix_workspace_baseline" if _blocked_fields else ""))),
        action_label=(
            str(_frame_cls.get("action_label") or "")
            or str(_term_retry.get("action_label") or "")
            or ({
                "credential": "配置可用凭据后重试",
                "permission": "授予仓库权限后重试",
                "account_security": "完成账号安全校验后重试",
            }.get((_blocked_fields or {}).get("kind") or "",
                  "修复工作区基线后重新派发" if _blocked_fields else ""))),
        termination_signal=str((_term_attr or {}).get("termination_signal") or ""),
        termination_source=str((_term_attr or {}).get("termination_source") or ""),
        worker_context=(_term_attr or {}).get("worker_context"),
        recoverable=(_term_attr or {}).get("recoverable"),
        http_status=_structured.get("http_status"),
        vcs_error_code=str(_structured.get("vcs_error_code") or ""),
        ledger_vcs_mismatch=_structured.get("ledger_vcs_mismatch"),
        repo_key=str(_structured.get("repo_key") or ""),
        patch_delivery=_structured.get("patch_delivery"),
        evidence=evidence, runtime_health=runtime_health, attempt=attempt,
        secondary=engine_failure_secondary(error_frames=error_frames, errors=errors),
        upstream_evidence=_upstream,
        workspace_error=_workspace_error or None)
    _wb_attr = _work_branch_attribution(errors, error_frames)
    if _wb_attr:
        _info.update(_wb_attr)
    _session_entry = (session_start_failure_dict(error_frames)
                      or session_start_failure_dict(errors))
    if _session_entry:
        _session_code = str(_session_entry.get("error_code") or "").strip().lower()
        _info.update({
            "error_type": ENGINE_START_FAILURE_ERROR_TYPE,
            "phase": SESSION_PHASE,
            "phase_label": PHASE_LABELS.get(SESSION_PHASE, SESSION_PHASE),
            "error_code": _session_code,
            "session_start_status": _session_code,
        })
        _session_msg = redact_failure_text(_session_entry.get("message"))
        if _session_msg:
            _info["message"] = _session_msg
    return _info


def failure_info_for_stream(status: str, errors=None, result: str = "",
                            exit_code=None, fake_completion: bool = False,
                            error_frames=None, error_class: str = "",
                            *, error_code: str = "", error_type: str = "",
                            phase: str = "", evidence=None,
                            runtime_health: str = "", attempt=None):
    """执行流收尾按终态判定归因：非 failed（completed/cancelled）返回 None。

    direct / pipeline 两条执行链的终态收尾块共用，避免各自重复「status==failed
    才构造」的判定与调用。Issue ：``error_frames`` 为引擎 turn/stream 级
    error 帧（一手证据），优先级高于 errors 与本任务自述。Issue ：引擎协议
    字段与证据透传到 failure_info。
    """
    if status != "failed":
        return None
    return failure_info_for_exit(
        errors, result, exit_code, fake_completion=fake_completion,
        error_frames=error_frames, error_class=error_class,
        error_code=error_code, error_type=error_type, phase=phase,
        evidence=evidence, runtime_health=runtime_health, attempt=attempt)


def failure_info_from_exception(exc, tb: str = "", *, phase: str = "execution",
                                exit_code=1) -> dict:
    attribution: dict = {}
    try:
        from src.kernel.assembly_selfcheck import attribution_for_exception
        attribution = attribution_for_exception(exc)
    except Exception:  # noqa: BLE001 - 归因失败保留原文案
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
    _workspace_error = _workspace_evidence_fields(None, errors)
    _phase, error_type, upstream, cause = _resolve_attribution(
        text, exit_code, cause_label=parse_term_cause(text),
        phase=default_phase, stage_text=_stage_evidence(errors, result))
    _ws_code = str(_workspace_error.get("error_code")
                   or _workspace_error.get("error_type") or "")
    if _ws_code in _PREFLIGHT_WORKSPACE_CODES:
        _phase, error_type = WORKSPACE_PHASE, _ws_code
    return build_failure_info(
        error_type=error_type,
        phase=_phase,
        message=result,
        runtime=runtime,
        agent=agent,
        exit_code=exit_code,
        upstream_error_type=upstream,
        cause=cause,
        error_code=str(_entry.get("error_code") or ""),
        reason=str(_entry.get("reason") or ""),
        failure_layer=str(_entry.get("failure_layer") or ""),
        request_id=str(_entry.get("request_id") or ""),
        failed_at=str(_entry.get("failed_at") or ""),
        recovery=str(_entry.get("recovery") or ""),
        http_status=_entry.get("http_status"),
        vcs_error_code=str(_entry.get("vcs_error_code") or ""),
        ledger_vcs_mismatch=_entry.get("ledger_vcs_mismatch"),
        repo_key=str(_entry.get("repo_key") or ""),
        patch_delivery=_entry.get("patch_delivery"),
        workspace_error=_workspace_error or None)


def normalize_task_errors(errors) -> list:
    """agent_tasks.errors（JSON 列表 / 原文）→ 归因可消费的列表。

    ``errors`` 列既可能是 JSON 数组（结构化条目），也可能是历史原文；
    ``failure_info_for_exit`` 只接受可迭代条目，这里统一归一，解析失败按原文单条。
    """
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
    """原始任务是否留有可归因的失败证据（非空文本/结构化条目）。"""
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
    """从原任务诊断里提取无进展挂起终态证据（无证据返回空 dict）。

    只采信最近一条非过程诊断：``NO_PROGRESS_FAILED`` / ``NO_PROGRESS_EXHAUSTED`` /
    ``STALL_DETECTED`` 等终态码表示任务以挂起收口；重派、心跳升级、reasoning 空转
    等诊断只记录过程，不参与归因。挂起证据的结构化字段随 ``stall_evidence`` 落库。
    """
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
    """只保留可作为终态证据的 task errors（过程诊断不进入终态结论）。

    重派、心跳升级、reasoning 空转等诊断描述的是过程中的中间状态；终态归因与
    补偿文案只采信其之后写入的终态记录。
    """
    return [
        e for e in normalize_task_errors(errors)
        if not (isinstance(e, dict)
                and str(e.get("error_code") or "").upper() in _STALL_DIAGNOSTIC_CODES)
    ]


def _error_kind_for_type(error_type: str) -> str:
    """error_type → 机器可读 error_kind（#6745 三态：挂起/缺收尾/进程退出）。"""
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
    """原始证据缺失时可由「最后已知事件 + 阶段 + 终态三元组」组成的替代证据。"""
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
    """把替代证据写进 message：保留「原始回报丢失」标记并附可诊断字段。"""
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
    """Issue #6511：给失败归因附加原始 task/event 关联与最后已知事件。

    补偿路径必须能在事件详情里追溯「原始 task / 原始 event / 最后已知事件状态」；
    原始证据缺失时由调用方置 ``original_report_missing``，绝不静默丢掉关联。
    """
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
    """系统补偿时优先透传原任务证据，缺失时用替代证据归因（Issue #6511 / #6745）。

    sweeper 级联只知道「任务已终态、事件仍活跃」。归因规则：
    - 原始任务留有 errors/result 证据 → 用原始证据构造归因（保留异常类型/摘要/exit_code）；
      最近一条终态诊断是 ``NO_PROGRESS_*`` / ``STALL_DETECTED`` 时归 ``NoProgressHang``
      并标记可重试，过程诊断（重派/心跳升级）不改写终态归因；
    - 原始证据缺失 → 用 ``last_known_event`` + 阶段 + 终态三元组组成 ``alternative_evidence``，
      message 保留「原始回报丢失」标记并附带替代证据；任务已终态而事件仍活跃且无证据时
      判为无进展挂起（``NoProgressHang``）；
    - 取消终态例外：取消本就没有失败回报，不标记缺失、不写「原始回报丢失」（Issue ）；
    - 两种情况都附加 ``last_known_event`` 与 ``original_task_id`` / ``original_event_seq``。
    """
    _task_status = (task_status or "").strip()
    _cancelled = _task_status == "cancelled"
    _errs = normalize_task_errors(errors)
    _task_result = str(result or "").strip()
    # 结构化 errors 条目（dict）需转成可读文本再归因，否则 str(dict) 会把
    # 异常类型/堆栈摘要压成 Python repr；同时保留其结构化字段。
    # 过程诊断（重派/心跳升级/关闭）只记录历史，不作为终态证据参与归因。
    _errs_attrib = terminal_task_errors(_errs)
    _err_texts: list = []
    _extra: dict = {}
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
            # ：调度侧诊断的根因枚举必须随补偿归因透传，否则终态只剩
            # message，无法区分 timeout / engine_death / worker_death。
            _rc = _normalize_root_cause(entry.get("root_cause"))
            if _rc and "root_cause" not in _extra:
                _extra["root_cause"] = _rc
            _stack = entry.get("traceback") or entry.get("stack") or entry.get("stack_trace")
            if _stack and "stack_summary" not in _extra:
                _extra["stack_summary"] = _clip(_stack, MAX_MESSAGE)
    _stall = stall_evidence(_errs)
    _stalled = bool(original_stalled) if original_stalled is not None else bool(_stall.get("stalled"))
    _lke_status = ""
    if isinstance(last_known_event, dict):
        _lke_status = str(last_known_event.get("status") or "").strip()
    _evidence = _original_error_evidence(_errs_attrib, _task_result)
    _missing = not _evidence and not _cancelled
    if _missing and original_stalled is None and not _stalled:
        # 原任务已终态、事件却仍在活跃态且无任何错误/结论：没有任何回报，只能按
        # 无进展挂起（回报丢失）归因，而不是猜成某类进程退出。
        if (_lke_status in ACTIVE_EVENT_STATUSES
                and str(task_status or "").strip() == "failed"):
            _stalled = True
    if _evidence:
        # 原始 errors 才是根因原文；result_text 在失败任务里可能只是可读摘要或真实结论，
        # 有 errors 时不让它抢占 message，避免又回到「结论覆盖原始错误」。
        info = failure_info_for_exit(
            _err_texts, "" if _err_texts else _task_result, exit_code,
            error_class=error_class)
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
            # ：无进展挂起是「可恢复故障先回队重派」的形态，标记可重试；
            # 重派次数上限仍由调度侧计数器把关，这里只表达处置建议。
            info["retryable"] = True
            if isinstance(_stall, dict) and _stall:
                _detail = {k: v for k, v in _stall.items()
                           if k != "stalled" and v is not None}
                if _detail:
                    info["stall_evidence"] = _detail
        elif not str(info.get("error_kind") or "").strip():
            # 非挂起的原始证据同样补齐机器可读码（process_exit 三态之一）。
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
        info["message"] = (CANCELLED_MESSAGE if _cancelled
                           else _alternative_evidence_message(info, _evidence_map))
        if _stalled and isinstance(_stall, dict) and _stall:
            _detail = {k: v for k, v in _stall.items()
                       if k != "stalled" and v is not None}
            if _detail:
                info["stall_evidence"] = _detail
    return attach_failure_context(
        info, last_known_event=last_known_event,
        original_task_id=original_task_id, original_event_seq=original_event_seq,
        original_report_missing=_missing)


def failure_info_json(info: dict) -> str:
    return json.dumps(info or {}, ensure_ascii=False)


_FRAME_CLASSIFICATION_FIELDS = (
    "error_type", "phase", "error_code", "error_kind",
    "error_class", "retriable", "suggested_action", "action_label",
)


def _frame_error_class(error_frames):
    for frame in (error_frames or []):
        if isinstance(frame, dict) and frame.get("error_class"):
            return str(frame["error_class"])
    return ""


def _structured_frame_classification(error_frames):
    """一手错误帧里的结构化终态分类（Issue #7173）。

    帧显式声明 ``error_type`` / ``phase`` 时直接采信；只带引擎错误码/分类
    （``error_code`` / ``error_kind``）时按同一份引擎词表补全分类。两者都没有
    的帧可能是过程/归因条目，仍按既有退出码与文案归因。信号终止归因帧描述的是
    worker 怎么死的，不是任务的失败分类，排除在外。
    """
    from src.domains.runtime.engine.result_flags import engine_error_frame_hints
    for frame in (error_frames or []):
        if not isinstance(frame, dict):
            continue
        if bool(frame.get("termination_source")):
            continue
        out = {key: frame[key] for key in _FRAME_CLASSIFICATION_FIELDS
               if frame.get(key) not in (None, "")}
        for key, value in engine_error_frame_hints(
                out.get("error_code"), out.get("error_kind")).items():
            out.setdefault(key, value)
        if not (str(out.get("error_type") or "").strip()
                or str(out.get("phase") or "").strip()):
            continue
        return out
    return {}



def _terminated_retry_fields() -> dict:
    """真实信号终止的重试侧：进程被杀不是可重试的上游瞬时故障。"""
    try:
        from src.domains.runtime.engine.transient_retry import TASK_FAILURE
    except Exception:  # noqa: BLE001 - 分类增强失败沿用固定分类
        TASK_FAILURE = "task_failure"
    return _retry_fields(error_class=TASK_FAILURE, retryable=False)

