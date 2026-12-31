
EMPTY_ERROR_FRAME_REASON = "engine error frame with empty payload"
EMPTY_PAYLOAD_CODE = "empty_payload"

_ENGINE_FRAME_ALIASES = {
    "empty": EMPTY_PAYLOAD_CODE,
    "oom_killed": "oom",
    "oomkilled": "oom",
    "sigkill": "killed",
    "timed_out": "timeout",
}


def canonical_engine_code(value) -> str:
    """把引擎给出的错误码/分类折成词表规范键（大小写、连字符、空格与别名）。

    归一化必须发生在别名解析之后：``sigkill`` / ``oom_killed`` 这类别名先折到
    ``killed`` / ``oom``，否则下游按白名单把未知码收敛成 ``other`` 时，语义在
    判定前就丢了。
    """
    key = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _ENGINE_FRAME_ALIASES.get(key, key)


def _engine_frame_semantics():
    from src.domains.runtime.engine.transient_retry import (
        INFRA,
        TASK_FAILURE,
        TRANSIENT,
    )
    return {
        EMPTY_PAYLOAD_CODE: ("EmptyPayload", "stream", TRANSIENT),
        "oom": ("SandboxEvicted", "terminated", INFRA),
        "killed": ("ProcessKilled", "terminated", TASK_FAILURE),
        "timeout": ("TimeoutError", "timeout", TASK_FAILURE),
        "crash": ("EngineCrash", "execution", TASK_FAILURE),
        "llm_waf_blocked": ("LLM_WAF_BLOCKED", "execution", "llm_waf_blocked"),
        "silent_timeout": ("SilentTimeout", "timeout", TASK_FAILURE),
        "no_progress": ("NoProgressHang", "stalled", TASK_FAILURE),
        "egress_blocked": ("EgressBlocked", "workspace", TASK_FAILURE),
        "skill_materialize_failed": ("SkillMaterializeError", "workspace", TASK_FAILURE),
    }


def engine_error_frame_hints(error_code="", error_kind="") -> dict:
    """引擎错误码/分类 → 结构化终态分类（error_type/phase/重试侧）。

    引擎在载荷关闭前已给出失败分类时以它为准：``fail_task`` 的 exit_code=-1 是
    哨兵、不携带信号证据，不能覆盖已声明的分类。未识别码返回空 dict，交回退出码
    与文案推断。``empty_payload`` 只在没有更具体码时作为兜底分类。
    """
    semantics = _engine_frame_semantics()
    keys = [canonical_engine_code(value) for value in (error_code, error_kind)]
    chosen = next((key for key in keys
                   if key in semantics and key != EMPTY_PAYLOAD_CODE), "")
    if not chosen:
        chosen = next((key for key in keys if key in semantics), "")
    if not chosen:
        return {}
    error_type, phase, error_class = semantics[chosen]
    from src.domains.runtime.engine.transient_retry import failure_hints
    hints = failure_hints(error_class)
    return {
        "error_type": error_type,
        "phase": phase,
        "error_class": error_class,
        "retriable": hints["retryable"],
        "suggested_action": hints["suggested_action"],
        "action_label": hints["action_label"],
    }


def result_is_error(result) -> bool:
    if not isinstance(result, dict):
        return False
    return bool(result.get("_error")) or bool(result.get("_error_frame"))


def result_failure_reason(result) -> str:
    if not isinstance(result, dict):
        return ""
    _text = str(result.get("_error") or "").strip()
    if _text:
        return _text
    if not result.get("_error_frame"):
        return ""
    # 结构化帧自带可读 message（Issue #7173）：优先采用，与归因同源。
    for _frame in (result.get("error_frames") or []):
        if isinstance(_frame, dict):
            _frame_text = str(_frame.get("message") or "").strip()
            if _frame_text:
                return _frame_text
    _raw_frame = str(result.get("_raw_frame") or "").strip()
    if _raw_frame:
        return f"{EMPTY_ERROR_FRAME_REASON} (raw={_raw_frame})"
    return EMPTY_ERROR_FRAME_REASON
