from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine.skill_materialize import SKILL_REPULL_CAUSE


TRANSIENT_PATTERNS = [
    r"connection\s*(reset|refused|closed|aborted|failed|failure|error|dropped)",
    r"econnreset|econnrefused|epipe",
    r"broken\s*pipe",
    r"socket\s*hang\s*up",
    r"network\s*(error|failure|exception|unreachable|reset|timeout|timed\s*out|down)",
    r"task_start\s+failed\s+after\s+\d+\s+retr(?:y|ies)",
    r"upstream\s*(unavailable|disconnected|flush\s*error|timed?\s*out|timeout"
    r"|connection\s*(reset|refused|closed|failed|dropped))",
    r"(request|response|upload|download)[\s\S]{0,20}"
    r"(aborted|interrupted|terminated|timed?\s*out|timeout|reset|refused|disconnected)",
    r"\bstream\s*(error|aborted|closed|interrupted|terminated|flush\s*error|unexpectedly)",
    r"(connection|socket|stream|read|network|https?|pool)[\s\S]{0,40}(timeout|timed?\s*out)"
    r"|(timeout|timed?\s*out)[\s\S]{0,40}(connection|socket|stream|read|network|https?|pool)",
    r"(?:http|https|status[_\s]?code|response\s*(?:code)?|exit)[\s\S]{0,30}\b50[234]\b"
    r"|\b50[234]\b[\s\S]{0,30}(?:bad\s*gateway|service\s*unavailable|server\s*error)"
    r"|bad\s*gateway|service\s*unavailable|gateway\s*timeout",
    r"rate\s*limit|too\s*many\s*requests"
    r"|(upstream|provider|model|engine|api)[\s\S]{0,30}overloaded"
    r"|server\s+overloaded[\s\S]{0,30}(retry|requests|unavailable|please)"
    r"|capacity\s*(exceeded|limit)",
    r"(?:http|https|status[_\s]?code|response\s*(?:code)?|error|exit(?:[_\s]?code)?|engine)"
    r"[\s\S]{0,30}\b429\b"
    r"|\b429\b[\s\S]{0,30}(?:slow\s*down|rate\s*limit|too\s*many\s*requests|throttl|retry)",
    r"temporarily\s*unavailable|please\s*retry|retryable",
    r"iam\s*(token|auth|service|error|fail|refresh)|token\s*refresh|认证中心|鉴权中心",
    r"(?:sandbox|云沙箱|cube(?:master)?|process\s*kill(?:ed)?)[\s\S]{0,60}throttl(?:e|ed|ing)"
    r"|throttl(?:e|ed|ing)[\s\S]{0,60}(?:sandbox|云沙箱|cube(?:master)?)"
    r"|no\s*more\s*resource|\b130597\b",
]
_TRANSIENT_RE = re.compile("|".join(TRANSIENT_PATTERNS), re.I)

GATEWAY_DISCONNECTED = "gateway_disconnected"
_GATEWAY_DISCONNECT_RE = re.compile(
    r"gateway\s+disconnected|turn\s+outcome\s+is\s+unknown", re.I)
GATEWAY_PRIVATE_DATA_KEYS = ("gateway_name", "gateway_disconnected", "gateway_session_id")
GATEWAY_DATA_TEXT_KEYS = ("details", "message", "reason", "gateway")


def data_without_private_keys(data):
    if isinstance(data, dict):
        return {k: data_without_private_keys(v) for k, v in data.items()
                if k not in GATEWAY_PRIVATE_DATA_KEYS}
    if isinstance(data, (list, tuple)):
        return [data_without_private_keys(v) for v in data]
    return data


def _gateway_disconnect_in(data, depth: int = 0) -> bool:
    if not isinstance(data, dict):
        return False
    if any(k in data for k in GATEWAY_PRIVATE_DATA_KEYS):
        return True
    for key in GATEWAY_DATA_TEXT_KEYS:
        val = data.get(key)
        if isinstance(val, str):
            if _GATEWAY_DISCONNECT_RE.search(val):
                return True
        elif isinstance(val, dict) and depth == 0 and _gateway_disconnect_in(val, 1):
            return True
    return False


def is_gateway_disconnect(text=None, data=None) -> bool:
    if _gateway_disconnect_in(data):
        return True
    return bool(_GATEWAY_DISCONNECT_RE.search(str(text or "")))


_EMPTY_OUTPUT_SIGNATURE_RE = re.compile(
    r"\bexit(?:ed)?\s*[=:]?\s*0\s+with\s+empty\s+(?:output|text)\b"
    r"|\bexit(?:ed)?\s*[=:]?\s*0\s+with\s+no\s+(?:verified\s+)?output\b"
    r"|\binvalid\s+completion\b[\s\S]{0,160}"
    r"(?:empty\s+(?:output|text)|\b0\s+text\b|\bexit\s*[=:]?\s*0\b"
    r"|model\s+stream\s+anomaly)"
    r"|\bmodel\s+stream\s+anomaly\b"
    r"|exit_code\s*=\s*0[\s\S]{0,12}0\s*文本",
    re.I)


def is_empty_output_signature(text) -> bool:
    return bool(_EMPTY_OUTPUT_SIGNATURE_RE.search(str(text or "")))


def frames_indicate_empty_output(error_frames) -> bool:
    for frame in error_frames or []:
        if not isinstance(frame, dict):
            continue
        if str(frame.get("error_class") or "").strip() == EMPTY_OUTPUT:
            return True
    return False


def frames_indicate_gateway_disconnect(error_frames) -> bool:
    for frame in error_frames or []:
        if not isinstance(frame, dict):
            continue
        if GATEWAY_DISCONNECTED in (frame.get("error_kind"), frame.get("error_class")):
            return True
    return False

TRANSIENT = "upstream_transient"
INFRA = "infra_transient"
EMPTY_OUTPUT = "empty_output"
DISPATCH_UNREACHABLE = "dispatch_unreachable"
DISPATCH_PERMANENT = "dispatch_unreachable_permanent"
AUTH_CONFIG = "auth_config"
CONFIG_ERROR = "config_error"
QUOTA_EXHAUSTED = "quota_exhausted"
LLM_WAF_BLOCKED = "llm_waf_blocked"
TASK_FAILURE = "task_failure"
SKILL_MATERIALIZE = SKILL_REPULL_CAUSE

# ── ：可恢复 stop_reason（模型自陷，独立于上游抖动）──────────
# 循环守卫（ToolLoopDetected）/ 无进展（NoProgress）是可自愈的「模型自陷」，
# 与 TRANSIENT_PATTERNS 的「上游抖动」语义不同，单独维护白名单，避免两类重试
# 口径混淆。命中后交由同一 attempts/退避/写副作用证据闸门收敛。
RECOVERABLE_STOP = "recoverable_stop_reason"   # 可恢复 stop_reason → 可重试
RECOVERABLE_STOP_REASONS = ("ToolLoopDetected", "NoProgress")
# 文案回放兜底：整词匹配，避免 `NoProgressDetected` 之类被 `NoProgress` 子串误命中。
_RECOVERABLE_STOP_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(_reason) for _reason in RECOVERABLE_STOP_REASONS)
    + r")(?!\w)", re.I)


def recoverable_stop_reason(text) -> str:
    """文本中命中的可恢复 stop_reason（返回规范大小写），未命中返回空串。

    仅作日志/文案回放兜底；结构化 `stop_reason` 走
    `is_recoverable_stop_reason_value` 精确匹配。
    """
    _m = _RECOVERABLE_STOP_RE.search(str(text or ""))
    if not _m:
        return ""
    _hit = _m.group(0).lower()
    for _reason in RECOVERABLE_STOP_REASONS:
        if _reason.lower() == _hit:
            return _reason
    return _m.group(0)


def is_recoverable_stop_reason_value(stop_reason) -> bool:
    """结构化 stop_reason 白名单精确匹配（大小写敏感，供适配层复用）。"""
    return str(stop_reason or "") in RECOVERABLE_STOP_REASONS


def is_recoverable_stop_reason(text) -> bool:
    """文案回放兜底：文本是否整词命中可恢复 stop_reason 白名单。"""
    return bool(recoverable_stop_reason(text))

# ── 轨 C-1：同一 task 24h 内 Model not found ≥2 次 → 配置故障告警 ──
#: 累计计数载体（agent_tasks.errors 的结构化条目，同一 task 只保留一条）
MODEL_CONFIG_ALERT = "MODEL_CONFIG_ALERT"
MODEL_CONFIG_ALERT_WINDOW_SEC = 24 * 3600
MODEL_CONFIG_ALERT_ESCALATE_AT = 2
MODEL_CONFIG_ALERT_LOG_TAG = "[MODEL_CONFIG_ALERT]"

_RETRYABLE = (TRANSIENT, INFRA, EMPTY_OUTPUT, DISPATCH_UNREACHABLE,
              SKILL_MATERIALIZE, RECOVERABLE_STOP, LLM_WAF_BLOCKED)

EXHAUSTED_ERROR_CODES = ("TRANSIENT_RETRY_EXHAUSTED",
                         "DISPATCH_TRANSIENT_RETRY_EXHAUSTED")

SUMMARY_ERROR_CODES = (*EXHAUSTED_ERROR_CODES, "TRANSIENT_RETRY",
                       "CONFIG_ERROR", "QUOTA_EXHAUSTED")


def resolve_failure_retry_record(errors) -> dict:
    _recs = [e for e in (errors or [])
             if isinstance(e, dict) and e.get("error_code") in SUMMARY_ERROR_CODES]
    if not _recs:
        return {}
    _ex = next((e for e in _recs
                if e.get("error_code") in EXHAUSTED_ERROR_CODES),
               _recs[-1])
    return {
        "error_class": _ex.get("error_class") or "",
        "attempts": _ex.get("attempts") or len(_recs),
        "max": _ex.get("max") or len(_recs),
        "reason": _ex.get("reason") or "",
        "error_code": _ex.get("error_code") or "",
        "exhausted": _ex.get("error_code") in EXHAUSTED_ERROR_CODES,
        "stop_reason": _ex.get("stop_reason") or "",
    }


def attach_retry_context(failure_info, record) -> dict:
    """把可恢复 stop_reason 与重试次数附到 failure_info（看板/回放可见）。

    Issue ：耗尽后落终态时，failure_info 需要保留 stop_reason 与 attempts，
    供排障区分「循环守卫耗尽」与普通执行失败。无分类记录时原样返回。
    """
    if not isinstance(failure_info, dict) or not record:
        return failure_info
    _sr = str(record.get("stop_reason") or "").strip()
    if _sr:
        failure_info["stop_reason"] = _sr
    try:
        if record.get("attempts") is not None:
            failure_info["retry_attempts"] = int(record.get("attempts") or 0)
        if record.get("max") is not None:
            failure_info["retry_max"] = int(record.get("max") or 0)
    except (TypeError, ValueError):
        pass
    return failure_info

_NON_TRANSIENT_RECORD_CODES = {
    AUTH_CONFIG: "TRANSIENT_RETRY",
    CONFIG_ERROR: "CONFIG_ERROR",
    QUOTA_EXHAUSTED: "QUOTA_EXHAUSTED",
}

_QUOTA_CODE_MESSAGE_RE = re.compile(
    r"\b42901\b"
    r"|insufficient[\s_-]*quota"
    r"|quota[\s_-]*(?:exhaust\w*|exceed\w*|used[\s_-]*up|limit)"
    r"|(?:额度|配额)[\s\S]{0,12}(?:用完|耗尽|不足|超限|已用尽)"
    r"|(?:用完|耗尽|不足|已用尽)[\s\S]{0,12}(?:额度|配额)",
    re.I)


def is_quota_exhausted_error(text: str) -> bool:
    return bool(_QUOTA_CODE_MESSAGE_RE.search(str(text or "")))


_PERMANENT_CAUSE_RE = re.compile(
    r"validation\s*error|invalid\s*(?:payload|request|argument|parameter|input)"
    r"|\bnot\s*found\b|does\s+not\s+exist|no\s+such\s+(?:file|key|object)"
    r"|unauthorized|forbidden|permission\s*denied|access\s*denied"
    r"|syntax\s*error|type\s*error|assertion\s*error|missing\s+required",
    re.I)


ACTION_REDISPATCH = "redispatch"
ACTION_MANUAL = "manual_intervention"
_ACTION_LABELS = {
    ACTION_REDISPATCH: "可重新派发",
    ACTION_MANUAL: "需人工介入",
}


def is_retryable_error_class(error_class: str) -> bool:
    return (error_class or "") in _RETRYABLE


def failure_action(error_class: str) -> str:
    return ACTION_REDISPATCH if is_retryable_error_class(error_class) else ACTION_MANUAL


def failure_hints(error_class: str) -> dict:
    _action = failure_action(error_class)
    return {
        "retryable": _action == ACTION_REDISPATCH,
        "suggested_action": _action,
        "action_label": _ACTION_LABELS[_action],
    }


def classify_for_failure_info(exit_code, message: str) -> dict:
    _txt = str(message or "").strip()
    if not _txt and exit_code != 0:
        return {"error_class": "", "retryable": False, "suggested_action": ACTION_MANUAL}
    try:
        cls = classify_stream_failure(
            exit_code, _txt, has_output=not (exit_code == 0 or is_empty_output_signature(_txt)))
        out = {"error_class": cls["error_class"]}
        out.update(failure_hints(cls["error_class"]))
        return out
    except Exception:
        return {"error_class": "", "retryable": False, "suggested_action": ACTION_MANUAL}


def _classify_priority_failure(exit_code, _txt: str, has_output: bool):
    # 配置类错误优先（401/token 过期）——即便文本同时带 retry 字样也不盲目重试
    try:
        from src.kernel.token_service import is_auth_401_error
        if _txt and is_auth_401_error(_txt):
            return {"error_class": AUTH_CONFIG, "transient": False, "reason": _txt[:300],
                    "category": "config_error"}, "config_error"
    except Exception:
        pass
    if _txt:
        _low = _txt.lower()
        if ("silent timeout" in _low or "silent_timeout" in _low
                or "no_progress:" in _low or re.search(r"\bno_progress\b", _low)):
            return {"error_class": TASK_FAILURE, "transient": False,
                    "reason": _txt[:300], "category": "timeout"}
    if _txt and SKILL_MATERIALIZE in _txt:
        return {"error_class": SKILL_MATERIALIZE, "transient": True, "reason": _txt[:300],
                "category": "skill_materialize"}, "skill_materialize"
    # 3820：模型名不存在（404 + Model not found）→ config_error，不可重试
    if _txt:
        try:
            from src.domains.runtime.engine.engine_model import is_model_not_found_error
            if is_model_not_found_error(_txt):
                return {"error_class": CONFIG_ERROR, "transient": False, "reason": _txt[:300],
                        "category": "config_error"}, "config_error"
        except Exception as e:
            log.warning(f"transient_retry: model-not-found detection failed: {e}")
    try:
        from src.domains.runtime.engine.model_failure import classify_model_failure
        _mf = classify_model_failure(_txt, exit_code, has_output)
    except Exception as e:
        log.warning(f"transient_retry: model failure classification failed: {e}")
        _mf = {"category": "unknown"}
    _category = _mf.get("category") or "unknown"
    if _category == "llm_waf_blocked":
        return {"error_class": LLM_WAF_BLOCKED, "transient": True,
                "reason": _txt[:300], "category": _category,
                "waf_event_id": _mf.get("waf_event_id", "")}
    if _txt and is_quota_exhausted_error(_txt):
        return {"error_class": QUOTA_EXHAUSTED, "transient": False, "reason": _txt[:300],
                "category": _category}, _category
    # 5068：明确的永久原因优先于传输层动作，避免 "request terminated:
    # validation error" 等被近邻动作误判为瞬时抖动。
    if _txt and _PERMANENT_CAUSE_RE.search(_txt):
        return {"error_class": TASK_FAILURE, "transient": False, "reason": _txt[:300],
                "category": _category}, _category
    # 6583：基础设施失败（sandbox_evict / SIGKILL / exit=-9 / OOM / 执行器不可达）
    # 归入可重试的 infra 层，走退避重派 + 告警，不在首跳直接终态 failed。
    # 6009：配额与永久原因先于 infra 判定，带 infra 特征文本的配额/永久失败
    # 不得被误重试；infra 判定只在两者都不命中后生效。
    try:
        from src.domains.runtime.pipeline.dispatch_closure import (
            classify_dispatch_failure_layer, is_infra_failure)
        _layer = classify_dispatch_failure_layer(
            exit_code=exit_code, error_text=_txt, error_class="")
        if is_infra_failure(_layer):
            return {"error_class": INFRA, "transient": True,
                    "reason": (f"基础设施失败（{_layer.get('detail') or 'infra'}）："
                               f"{_txt[:240]}") if _txt else
                              f"基础设施失败（{_layer.get('detail') or 'infra'}，"
                              f"exit_code={exit_code}）",
                    "category": _category}, _category
    except Exception as _le:
        log.warning(f"transient_retry: infra classification failed: {_le}")
    if _txt and is_gateway_disconnect(_txt):
        return {"error_class": GATEWAY_DISCONNECTED, "transient": False, "reason": _txt[:300],
                "category": _category}, _category
    return None, _category


def classify_priority_failure(exit_code, error_text: str, has_output: bool = True) -> dict | None:
    """优先于 empty_output 的分类结果；未命中返回 None。"""
    _txt = (error_text or "").strip()
    _res, _ = _classify_priority_failure(exit_code, _txt, has_output)
    return _res


def classify_stream_failure(exit_code, error_text: str, has_output: bool) -> dict:
    _txt = (error_text or "").strip()
    _res, _category = _classify_priority_failure(exit_code, _txt, has_output)
    if _res is not None:
        return _res
    if _txt and is_empty_output_signature(_txt):
        return {"error_class": EMPTY_OUTPUT, "transient": True, "reason": _txt[:300],
                "category": _category}
    if _txt and _TRANSIENT_RE.search(_txt):
        return {"error_class": TRANSIENT, "transient": True, "reason": _txt[:300],
                "category": _category}
    if exit_code == 0 and not has_output:
        return {"error_class": EMPTY_OUTPUT, "transient": True,
                "reason": f"exit 0 with no verified output (exit_code={exit_code})",
                "category": _category}
    return {"error_class": TASK_FAILURE, "transient": False, "reason": _txt[:300],
            "category": _category}



_GIT_PUSH_RE = re.compile(
    r"(?:^|[;&|()\s`])(?:grape\s+)?git\s+push(?:\s|$)", re.I)
_REPOGIT_PUSH_RE = re.compile(r"\brepogit\b[\s\S]{0,40}\bpush\b", re.I)

_CMD_SEGMENT_RE = re.compile(r"&&|\|\||[;|&\n]")
_ECHO_SEGMENT_RE = re.compile(r"^\s*(?:echo|printf)\b", re.I)
_DRY_RUN_RE = re.compile(r"--dry-run\b", re.I)


def _has_push_evidence(cmd: str) -> bool:
    for seg in _CMD_SEGMENT_RE.split(cmd or ""):
        seg = seg.strip()
        if not seg or _ECHO_SEGMENT_RE.match(seg) or _DRY_RUN_RE.search(seg):
            continue
        if _GIT_PUSH_RE.search(seg) or _REPOGIT_PUSH_RE.search(seg):
            return True
    return False


def has_write_evidence(tool_uses, result_text: str) -> bool:
    if result_text:
        try:
            from src.domains.runtime.event_store import parse_agent_output_json
            _out = parse_agent_output_json(result_text)
            if _out and _out.get("actions") and _out.get("conclusion"):
                return True
        except Exception:
            pass
    try:
        from src.domains.runtime.event_store import _extract_tool_command
    except Exception:
        _extract_tool_command = None
    for _tu in (tool_uses or []):
        if not isinstance(_tu, dict):
            continue
        _cmd = ""
        if _extract_tool_command:
            try:
                _cmd = _extract_tool_command(_tu) or ""
            except Exception:
                _cmd = ""
        if not _cmd:
            _cmd = _tu.get("cmd", "") or ""
        _up = (_cmd or "").upper()
        if (("POST" in _up and any(k in _up for k in ("/COMMENTS", "/PULLS", "/MERGE_REQUESTS")))
                or ("A2A HANDOFF" in _up) or ("POST" in _up and "/API/A2A" in _up)):
            return True
        if _cmd and _has_push_evidence(_cmd):
            return True
    return False


def _collect_tool_uses_from_agent_logs(event_seq) -> list:
    if not event_seq:
        return []
    try:
        from src.domains.runtime.event_store import get_agent_logs
        _logs, _truncated = get_agent_logs(event_seq)
        if not _logs:
            return []
        if _truncated:
            log.debug(f"transient_retry: agent_logs truncated for seq={event_seq}")
        _tus = []
        for _entry in _logs:
            if not isinstance(_entry, dict):
                continue
            if _entry.get("type") != "tool_use":
                continue
            _data = _entry.get("data")
            if isinstance(_data, dict):
                _tus.append(_data)
        return _tus
    except Exception as e:
        log.warning(f"transient_retry: collect tool_uses from agent_logs seq={event_seq} failed: {e}")
        return []



def waf_redispatch_max() -> int:
    try:
        return max(0, min(1, int(os.environ.get(
            "GRAPE_LLM_WAF_REDISPATCH_MAX", "1") or 1)))
    except (TypeError, ValueError):
        return 1


def retry_max() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX
        return GRAPE_TRANSIENT_RETRY_MAX
    except Exception:
        return 3


def retry_base_delay() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_BASE
        return GRAPE_TRANSIENT_RETRY_BASE
    except Exception:
        return 10


def retry_max_delay() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX_DELAY
        return GRAPE_TRANSIENT_RETRY_MAX_DELAY
    except Exception:
        return 300


def retry_budget() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_BUDGET
        return GRAPE_TRANSIENT_RETRY_BUDGET
    except Exception:
        return 900


def _backoff_delay(attempts_before: int) -> int:
    return min(retry_base_delay() * (2 ** max(0, attempts_before)), retry_max_delay())


def _planned_retry_wait_budget(attempts_before: int, planned_delay: int = 0) -> int:
    total = max(0, planned_delay)
    for _i in range(max(0, attempts_before)):
        total += _backoff_delay(_i)
    return total


def _retry_budget_exhausted(attempts_before: int, planned_delay: int) -> bool:
    _budget = retry_budget()
    if _budget <= 0:
        return False
    return _planned_retry_wait_budget(attempts_before, planned_delay) > _budget



_CLASS_LABELS = {
    TRANSIENT: "上游瞬时抖动",
    INFRA: "基础设施中断（沙箱驱逐/信号终止/执行器不可达）",
    EMPTY_OUTPUT: "exit 0 空输出（模型流静默中断）",
    DISPATCH_UNREACHABLE: "派发期引擎瞬时不可达",
    GATEWAY_DISCONNECTED: "引擎网关断连（turn 结果未知，需按 session id 确认后续做）",
    DISPATCH_PERMANENT: "派发期引擎配置性不可用",
    RECOVERABLE_STOP: "循环守卫/无进展（可恢复）",
    LLM_WAF_BLOCKED: "LLM 代理被 WAF 拦截（CloudWAF 418）",
    AUTH_CONFIG: "配置类错误（鉴权/凭据）",
    CONFIG_ERROR: "模型配置错误（不可重试）",
    TASK_FAILURE: "任务执行失败",
}


def format_stream_failure_result(error_class: str, attempts: int, max_retries: int,
                                 reason: str = "", exit_code=None,
                                 errors=None, category: str = "",
                                 upstream_status=None, elapsed_ms=None,
                                 model: str = "") -> str:
    from src.domains.runtime.engine.model_failure import (
        CATEGORY_NETWORK, CATEGORY_QUOTA, CATEGORY_TIMEOUT, format_user_message)
    parts = []
    _label = _CLASS_LABELS.get(error_class, "模型流异常")
    _meta = ""
    if model:
        _meta += f"，模型 {model}"
    if upstream_status is not None:
        _meta += f"，上游响应码 {upstream_status}"
    if elapsed_ms is not None:
        try:
            _meta += f"，耗时 {int(elapsed_ms)}ms"
        except (TypeError, ValueError):
            pass
    if category in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
        parts.append(format_user_message(
            {"category": category, "upstream_status": upstream_status,
             "reason": reason},
            attempts=attempts, max_retries=max_retries,
            elapsed_ms=elapsed_ms, model=model))
    elif error_class == QUOTA_EXHAUSTED:
        parts.append(
            "当日模型配额已用尽：等待每日零点刷新额度，或在「自定义模型」配置自己的 "
            "API-Key 后继续使用（未自动重试）")
    elif error_class in (AUTH_CONFIG, CONFIG_ERROR):
        parts.append(f"{_label}，未自动重试")
    elif error_class == RECOVERABLE_STOP:
        parts.append(f"{_label}，自动重试 {attempts}/{max_retries} 次后仍失败")
    elif error_class == LLM_WAF_BLOCKED:
        parts.append(f"{_label}，进程内重试后仍被拦截（自动重派上限 {max_retries or 1} 次）")
    elif attempts:
        parts.append(f"上游瞬时抖动（{_label}），自动重试 {attempts}/{max_retries} 次后仍失败")
    else:
        parts.append(_label)
    if reason:
        parts.append(f"原因: {reason[:200]}")
    if exit_code is not None:
        parts.append(f"exit_code={exit_code}")
    if _meta and category not in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
        parts.append("失败上下文: " + _meta.lstrip("，"))
    _err_brief = "; ".join(str(e)[:160] for e in (errors or [])[:3])[:500]
    if _err_brief:
        parts.append(f"原始错误: {_err_brief}")
    if is_retryable_error_class(error_class):
        parts.append("可重试：建议重新派发后再次执行")
    else:
        parts.append("不可重试：需人工介入（检查代码/凭据/模型配置）")
    return "❌ " + "；".join(parts)


def _notify_retry(task_id, attempt: int, max_retries: int, error_class: str, reason: str):
    try:
        from src.domains.runtime.engine.service import report_messages
        report_messages(task_id, [{
            "type": "task:retry",
            "data": f"上游瞬时抖动（{error_class}），正在自动重试（第 {attempt}/{max_retries} 次）；"
                    f"原因: {reason[:150]}",
        }])
    except Exception as _e:
        log.warning(f"transient_retry: task:retry notify failed for {task_id}: {_e}")



TASK_ERROR_SLOTS = 5

LINKED_WORKTREES_REASON_MAX_CHARS = 300


def parse_task_errors(raw) -> list:
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except Exception:
        return [str(raw)]
    if isinstance(v, list):
        return v
    return [str(v)]


def _pin_codes() -> set:
    codes = {MODEL_CONFIG_ALERT}
    try:
        from src.domains.runtime.handoff_guard import HANDOFF_CARRY_CODES

        codes.update(HANDOFF_CARRY_CODES)
    except Exception:
        pass
    return codes


def _prune_task_errors(entries, slots: int = TASK_ERROR_SLOTS) -> list:
    codes = _pin_codes()
    pinned = [e for e in entries
              if isinstance(e, dict) and e.get("error_code") in codes]
    rest = [e for e in entries
            if not (isinstance(e, dict) and e.get("error_code") in codes)]
    budget = max(0, slots - len(pinned))
    return (rest[-budget:] if budget else []) + pinned


def _append_task_error(task_id, entry: dict):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        errs = parse_task_errors(row[0] if row else None)
        errs.append(entry)
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (json.dumps(_prune_task_errors(errs)), task_id))
        db.commit()


def record_linked_worktrees_inject_failed(task_id, repo_key, agent_type, reason,
                                          issue_number=""):
    try:
        if task_id:
            _append_task_error(task_id, {
                "error_code": "LINKED_WORKTREES_INJECT_FAILED",
                "repo_key": repo_key,
                "agent_type": agent_type,
                "issue_number": str(issue_number or ""),
                "reason": str(reason)[:LINKED_WORKTREES_REASON_MAX_CHARS]})
    except Exception as _le:
        log.warning(f"linked repos error record failed: {_le}")


def _is_model_config_alert(entry) -> bool:
    return isinstance(entry, dict) and entry.get("error_code") == MODEL_CONFIG_ALERT


def record_model_config_error(task_id, reason: str = "", error_class: str = CONFIG_ERROR) -> dict:
    out = {"count": 0, "escalated": False}
    if not task_id:
        return out
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                return out
            entries = parse_task_errors(row[0])
            prior, kept = None, []
            for entry in entries:
                if _is_model_config_alert(entry):
                    prior = entry
                else:
                    kept.append(entry)
            count, first_seen = 1, now_iso
            escalated, escalated_at = False, ""
            if prior:
                fs = None
                try:
                    fs = datetime.fromisoformat(str(prior.get("first_seen_at") or ""))
                    if fs.tzinfo is None:
                        fs = fs.replace(tzinfo=timezone.utc)
                except Exception:
                    fs = None
                if fs and (now - fs).total_seconds() <= MODEL_CONFIG_ALERT_WINDOW_SEC:
                    count = int(prior.get("count") or 1) + 1
                    first_seen = prior.get("first_seen_at") or now_iso
                    escalated = bool(prior.get("escalated"))
                    escalated_at = str(prior.get("escalated_at") or "")
            newly_escalated = count >= MODEL_CONFIG_ALERT_ESCALATE_AT and not escalated
            if count >= MODEL_CONFIG_ALERT_ESCALATE_AT:
                escalated = True
                escalated_at = escalated_at or now_iso
            kept.append({
                "error_code": MODEL_CONFIG_ALERT,
                "error_class": error_class,
                "count": count,
                "first_seen_at": first_seen,
                "last_seen_at": now_iso,
                "escalated": escalated,
                "escalated_at": escalated_at,
                "window_sec": MODEL_CONFIG_ALERT_WINDOW_SEC,
                "reason": (reason or "")[:200],
            })
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(_prune_task_errors(kept)), task_id))
            db.commit()
    except Exception as e:
        log.warning(f"transient_retry: record model config error failed for {task_id}: {e}")
        return out

    out = {"count": count, "escalated": escalated}
    if newly_escalated:
        log.error(
            f"{MODEL_CONFIG_ALERT_LOG_TAG} task {task_id} 24h 内第 {count} 次 Model not found"
            f" — 模型配置故障（非上游瞬时抖动，不重试）：引擎配置模型名与网关 /v1/models 不一致，"
            f"需运维核对模型清单/引擎默认模型；原因: {(reason or '')[:150]}")
    else:
        log.info(f"transient_retry: task {task_id} model config error #{count}"
                 f" (escalated={escalated})")
    return out


def _do_requeue(task_id, expected_started_at=None):
    from src.domains.runtime.engine.service import release_busy_slot
    from src.domains.runtime.engine.takeover import (
        EXPECT_NO_GENERATION, terminate_for_requeue_safe)
    _exp_gen = (None if expected_started_at is None
                else (expected_started_at or EXPECT_NO_GENERATION))
    terminate_for_requeue_safe(task_id, reason="transient_retry_requeue",
                               actor="transient_retry", revoke_worker=False,
                               expected_started_at=_exp_gen)
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, attempts, errors "
                      "FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                log.warning(f"transient_retry: task {task_id} vanished, skip requeue")
                return
            runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, attempts_hint, _prior_errors = row
            _archived = []
            _carried = []
            try:
                _pe = json.loads(_prior_errors) if _prior_errors else []
                if isinstance(_pe, list):
                    _pin = _pin_codes()
                    _carried = [e for e in _pe
                                if isinstance(e, dict) and e.get("error_code") in _pin]
                    _archived = [e for e in _pe if not (
                        isinstance(e, dict) and str(e.get("error_code", "")).startswith("TRANSIENT_RETRY"))
                        and not (isinstance(e, dict) and e.get("error_code") in _pin)]
            except Exception:
                pass
            _tag = pool_tag or (agent_type or "")
            _pool_agent_type = pool_agent_type or (agent_type or "")
            from src.domains.runtime.engine.service import _queued_baseline_set_fragment
            _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
            _where = "id=? AND status='running'"
            _tail: tuple = (task_id,)
            if expected_started_at is not None:
                _where += " AND COALESCE(started_at,'')=?"
                _tail = (task_id, str(expected_started_at or ""))
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, "
                "attempts=attempts+1, stream_ended=0, self_reported=0, "
                "exit_code=NULL, result_text='', pool_tag=?, pool_agent_type=?, created_at=?, "
                "errors=?"
                f"{_qbs_sql} "
                f"WHERE {_where}",
                (_tag, _pool_agent_type,
                 datetime.now(timezone.utc).isoformat(),
                 json.dumps(_carried + [{
                     "error_code": "TRANSIENT_RETRY",
                     "attempts": (attempts_hint or 0) + 1,
                     "retryable": True,
                     "suggested_action": ACTION_REDISPATCH,
                     "note": "prior-round errors archived to event agent_logs; "
                             "cleared to keep the 5-slot list from filling with "
                             "retry records and feeding stale transient keywords "
                             "back into classification; "
                             "MODEL_CONFIG_ALERT(counter) is carried over (#3822)"}]))
                + _qbs_param + _tail)
            ret = c.rowcount > 0
            if ret:
                if runtime_id:
                    try:
                        release_busy_slot(runtime_id, cursor=c)
                    except Exception as _e:
                        log.warning(f"transient_retry: release_busy_slot {runtime_id} failed: {_e}")
                if event_seq:
                    try:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            (f"上游瞬时抖动，正在自动重试（重试计数见任务 errors）", event_seq))
                    except Exception as _e:
                        log.warning(f"transient_retry: sync event pending failed {task_id}: {_e}")
            db.commit()
    except Exception as _exc:
        log.warning(f"transient_retry: requeue DB error for task {task_id}: {_exc}", exc_info=True)
        try:
            _entry = json.dumps([{"error_code": "TRANSIENT_RETRY_SKIPPED",
                                  "reason": f"requeue transaction failed: {str(_exc)[:150]}"}])
            c2 = db.cursor()
            c2.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_entry, task_id))
            db.commit()
        except Exception as _pe:
            log.warning(f"transient_retry: skipped-retry record failed for {task_id}: {_pe}")
        return
    if ret:
        log.info(f"transient_retry: task {task_id} requeued for retry")
        if _archived:
            try:
                from src.domains.runtime.engine.service import report_messages
                report_messages(task_id, [{
                    "type": "log",
                    "data": "重试轮次归档（前轮诊断）: " + json.dumps(_archived, ensure_ascii=False)[:600],
                }])
            except Exception as _ae:
                log.warning(f"transient_retry: archive to agent_logs failed for {task_id}: {_ae}")
    else:
        try:
            with db_lock:
                _cur = db.cursor().execute(
                    "SELECT status, attempts FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            _final = (_cur[0] if _cur else "vanished") or "unknown"
            _sched_attempt = ((_cur[1] if _cur and len(_cur) > 1 else 0) or 0) + 1
            log.warning(f"transient_retry: requeue skipped for task {task_id} "
                        f"(terminal during backoff, status={_final})")
            _append_task_error(task_id, {
                "error_code": "TRANSIENT_RETRY_SKIPPED",
                "scheduled_attempt": _sched_attempt,
                "reason": f"scheduled retry attempt {_sched_attempt} did not run: task "
                          f"reached terminal state '{_final}' during backoff window"})
        except Exception as _e:
            log.warning(f"transient_retry: skipped-retry record failed for {task_id}: {_e}")


def retry_transient_task(task_id, exit_code, error_text: str, has_output: bool = False,
                          tool_uses=None, result_text: str = "",
                          delivery_out: dict | None = None,
                          error_frames=None) -> bool:
    if not task_id:
        return False
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status, attempts, errors, event_seq, started_at "
                            "FROM agent_tasks WHERE id=?",
                            (task_id,)).fetchone()
        if not row:
            return False
        status, attempts, _stored_errors, event_seq, _started_snap = row
        if status == "queued":
            log.info(f"transient_retry: task {task_id} already queued, treat as requeued")
            return True
        if status != "running":
            return False
    except Exception as e:
        log.warning(f"transient_retry: load task {task_id} failed: {e}")
        return False
    if not (error_text or "").strip() and _stored_errors:
        try:
            _se = json.loads(_stored_errors)
            if isinstance(_se, list):
                _se = [e for e in _se if not (
                    isinstance(e, dict) and str(e.get("error_code", "")).startswith("TRANSIENT_RETRY"))]
            error_text = " ".join(str(e) for e in _se) if isinstance(_se, list) else str(_se)
        except Exception:
            error_text = str(_stored_errors)

    _cls = classify_stream_failure(exit_code, error_text, has_output)
    _cls_class = _cls.get("error_class")
    _priority_failure = (
        _cls_class in (AUTH_CONFIG, SKILL_MATERIALIZE, CONFIG_ERROR, QUOTA_EXHAUSTED)
        or (_cls_class == TASK_FAILURE and bool(_PERMANENT_CAUSE_RE.search(error_text or ""))))
    # 结构化归因帧优先于文本签名：拍平文案受 300 字符预算截断，长 message 下网关
    # 断连签名（在 error.data 里）会被裁掉而回落成瞬时分类 → 自动重派与「turn 可能
    # 已完成、不要再发一遍」相悖。帧里的 error_class 是收尾侧同一判定的原始结论。
    if (frames_indicate_gateway_disconnect(error_frames)
            and _cls_class != GATEWAY_DISCONNECTED and not _priority_failure):
        _cls = {"error_class": GATEWAY_DISCONNECTED, "transient": False,
                "reason": _cls.get("reason") or "",
                "category": _cls.get("category") or "unknown"}
    elif (frames_indicate_empty_output(error_frames)
            and _cls_class != EMPTY_OUTPUT and not _priority_failure
            and _cls_class != GATEWAY_DISCONNECTED):
        _cls = {"error_class": EMPTY_OUTPUT, "transient": True,
                "reason": _cls.get("reason") or (error_text or "")[:300],
                "category": _cls.get("category") or "unknown"}
    if not _cls["transient"]:
        if _cls["error_class"] in _NON_TRANSIENT_RECORD_CODES:
            _record_code = _NON_TRANSIENT_RECORD_CODES[_cls["error_class"]]
            try:
                _append_task_error(task_id, {
                    "error_code": _record_code,
                    "error_class": _cls["error_class"],
                    "reason": _cls["reason"][:200],
                    "note": "classified non-transient; not retried"})
            except Exception as e:
                log.warning(f"transient_retry: record config error failed for {task_id}: {e}")
            if _cls["error_class"] == CONFIG_ERROR:
                record_model_config_error(task_id, _cls["reason"])
        return False
    _effective_tool_uses = tool_uses
    if not _effective_tool_uses and event_seq:
        _effective_tool_uses = _collect_tool_uses_from_agent_logs(event_seq)
    if has_write_evidence(_effective_tool_uses, result_text):
        if _cls["error_class"] == LLM_WAF_BLOCKED:
            try:
                _append_task_error(task_id, {
                    "error_code": "LLM_WAF_BLOCKED_NO_REDISPATCH",
                    "error_class": _cls["error_class"],
                    "waf_event_id": _cls.get("waf_event_id", ""),
                    "reason": _cls["reason"][:200],
                    "note": "external write evidence present; automatic redispatch skipped"})
            except Exception as _we:
                log.warning(f"transient_retry: record waf no-redispatch failed for "
                            f"{task_id}: {_we}")
            log.info(f"transient_retry: task {task_id} {_cls['error_class']} with write "
                     f"evidence, no auto-redispatch")
            return False
        if has_output:
            from src.domains.runtime.engine.delivery_verify import (
                delivery_unverified_error_entry, is_delivery_unverified,
                verify_task_delivery)
            _dv = verify_task_delivery(task_id)
            if is_delivery_unverified(_dv):
                if delivery_out is not None:
                    delivery_out.update(_dv)
                try:
                    _append_task_error(task_id, delivery_unverified_error_entry(_dv))
                except Exception:
                    pass
                log.warning(f"transient_retry: task {task_id} transient degrade blocked "
                            f"by coding delivery verify (code={_dv.get('code')})")
                return False
            if _dv and _dv.get("pending_recheck"):
                from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
                try:
                    _append_task_error(task_id, pending_recheck_entry(_dv))
                except Exception as e:
                    log.warning(f"transient_retry: pending recheck record failed for "
                                f"{task_id}: {e}")
            _degrade_note = (f"收尾瞬时故障降级为完成：实质产出已留痕，收尾动作遇"
                             f"{_cls['error_class']}（{_cls['reason'][:150]}），未重试")
            try:
                _append_task_error(task_id, {
                    "error_code": "TRANSIENT_DEGRADED_COMPLETED",
                    "error_class": _cls["error_class"],
                    "reason": _cls["reason"][:200],
                    "note": "substantive work delivered (write evidence); tail-action "
                            "transient failure does not overturn it"})
            except Exception:
                pass
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute(
                        "UPDATE agent_tasks SET status='completed', exit_code=0, "
                        "result_text=COALESCE(NULLIF(result_text,''), ?), "
                        "stream_ended=1, completed_at=? "
                        "WHERE id=? AND status='running'",
                        (_degrade_note,
                         datetime.now(timezone.utc).isoformat(), task_id))
                    db.commit()
                log.info(f"transient_retry: task {task_id} {_cls['error_class']} with "
                         f"write evidence → degraded to completed (no retry)")
                return True
            except Exception as e:
                log.warning(f"transient_retry: degrade-to-completed failed for {task_id}: {e}")
                return False
        log.info(f"transient_retry: task {task_id} {_cls['error_class']} but has write "
                 f"evidence, no auto-retry")
        return False
    _attempts = attempts or 0
    _is_waf = _cls["error_class"] == LLM_WAF_BLOCKED
    _eff_retry_max = waf_redispatch_max() if _is_waf else retry_max()
    _planned_delay = _backoff_delay(_attempts)
    _budget_exhausted = _retry_budget_exhausted(_attempts, _planned_delay)
    if _attempts >= _eff_retry_max or _budget_exhausted:
        _hints = failure_hints(_cls["error_class"])
        _reason = _cls["reason"][:200]
        if _budget_exhausted and _attempts < _eff_retry_max:
            _reason = (f"retry budget exhausted ({retry_budget()}s) before attempt "
                       f"{_attempts + 1}; {_reason}")[:200]
        _append_task_error(task_id, {
            "error_code": "TRANSIENT_RETRY_EXHAUSTED",
            "attempts": _attempts, "max": _eff_retry_max,
            "error_class": _cls["error_class"],
            "waf_event_id": _cls.get("waf_event_id", ""),
            "stop_reason": _cls.get("stop_reason", ""),
            "reason": _reason,
            "budget_exhausted": bool(_budget_exhausted),
            "budget_sec": retry_budget(),
            "max_delay_sec": retry_max_delay(),
            **_hints})
        log.info(f"transient_retry: task {task_id} retry exhausted "
                 f"(attempts={_attempts}, max={_eff_retry_max}, class={_cls['error_class']}, "
                 f"budget_exhausted={_budget_exhausted})")
        return False

    _append_task_error(task_id, {
        "error_code": "TRANSIENT_RETRY", "attempts": _attempts + 1,
        "max": _eff_retry_max, "error_class": _cls["error_class"],
        "waf_event_id": _cls.get("waf_event_id", ""),
        "stop_reason": _cls.get("stop_reason", ""),
        "reason": _cls["reason"][:200],
        **failure_hints(_cls["error_class"])})
    _notify_retry(task_id, _attempts + 1, _eff_retry_max,
                  _cls["error_class"], _cls["reason"])
    _delay = _planned_delay
    log.info(f"transient_retry: task {task_id} {(_cls['error_class'])} -> retry in {_delay}s "
             f"(attempt {_attempts + 1}/{_eff_retry_max}, budget={retry_budget()}s)")
    t = threading.Timer(_delay, _do_requeue, args=(task_id, _started_snap))
    t.daemon = True
    t.start()
    return True
