from __future__ import annotations

import re

CATEGORY_QUOTA = "quota_exhausted"
CATEGORY_TIMEOUT = "upstream_timeout"
CATEGORY_NETWORK = "stream_network"
CATEGORY_LLM_WAF_BLOCKED = "llm_waf_blocked"
CATEGORY_UNKNOWN = "unknown"

LLM_WAF_BLOCKED_CODE = "LLM_WAF_BLOCKED"

RETRYABLE_CATEGORIES = (CATEGORY_TIMEOUT, CATEGORY_NETWORK, CATEGORY_LLM_WAF_BLOCKED)

CATEGORY_LABELS = {
    CATEGORY_QUOTA: "额度耗尽",
    CATEGORY_TIMEOUT: "上游模型超时",
    CATEGORY_NETWORK: "流式连接中断",
    CATEGORY_LLM_WAF_BLOCKED: "LLM 代理被 WAF 拦截",
    CATEGORY_UNKNOWN: "未知失败",
}

LOG_TAG = "[MODEL_FAILURE]"

_WAF_EVENT_ID_RE = re.compile(
    r"(?:Block-Event-Id|waf_event_id)[\"'\s:=]+([A-Za-z0-9._-]+)", re.I)
_WAF_EVENT_TOKEN_RE = re.compile(
    r"\b\d{2}-[A-Za-z0-9]+(?:-[A-Za-z0-9]+){2,}\b")
_WAF_HTML_RE = re.compile(r"<html|<!doctype", re.I)
_WAF_418_RE = re.compile(r"(?:\b418\b|http(?:/[\d.]+)?\s*418|status[\s:=]*418)", re.I)
_WAF_BLOCK_EVENT_RE = re.compile(r"block-event-id", re.I)
_WAF_SERVER_CW_RE = re.compile(
    r"(?:^|[\s\"'{,])server[\"'\s:=]+cw(?:\b|[\s\"'},])", re.I)
_WAF_EXPLICIT_RE = re.compile(r"\bLLM_WAF_BLOCKED\b", re.I)


def detect_cloudwaf_block(text) -> dict:
    raw = str(text or "")
    low = raw.lower()
    has_html = bool(_WAF_HTML_RE.search(raw))
    has_418 = bool(_WAF_418_RE.search(raw))
    has_block_event = bool(_WAF_BLOCK_EVENT_RE.search(raw))
    has_server_cw = bool(_WAF_SERVER_CW_RE.search(raw))
    has_blocked_text = "访问被拦截" in raw
    has_cloudwaf = "cloudwaf" in low
    has_explicit = bool(_WAF_EXPLICIT_RE.search(raw))
    blocked = (
        has_server_cw
        or has_explicit
        or has_block_event
        or (has_html and (has_418 or has_blocked_text or has_cloudwaf))
    )
    if not blocked:
        return {"blocked": False, "event_id": "", "status": 0}
    m = _WAF_EVENT_ID_RE.search(raw) or _WAF_EVENT_TOKEN_RE.search(raw)
    return {
        "blocked": True,
        "event_id": m.group(1) if m and m.lastindex else (m.group(0) if m else ""),
        "status": 418,
    }

_QUOTA_RE = re.compile(
    r"\b42901\b"
    r"|insufficient[\s_-]*quota"
    r"|quota[\s_-]*(?:exhaust\w*|exceed\w*|used[\s_-]*up|limit)"
    r"|(?:额度|配额)[\s\S]{0,12}(?:用完|耗尽|不足|超限|已用尽)"
    r"|(?:用完|耗尽|不足|已用尽)[\s\S]{0,12}(?:额度|配额)",
    re.I)

_TIMEOUT_RE = re.compile(
    r"\btimed?\s*out\b"
    r"|\btimeout\b"
    r"|gateway\s*timeout"
    r"|upstream[\s\S]{0,30}timeout"
    r"|(?:模型|上游|响应|执行)[\s\S]{0,20}超时"
    r"|超时[\s\S]{0,20}(?:模型|上游|响应|执行)"
    r"|returncode\s*=\s*124|exit(?:_|\s)?code\s*=\s*124"
    r"|stopreason\s*=\s*timeout"
    r"|silent[\s\S]{0,20}timeout"
    r"|\b504\b[\s\S]{0,30}(?:gateway|timeout|超时)"
    r"|\b504\b",
    re.I)

_NETWORK_RE = re.compile(
    r"connection\s*(?:reset|refused|closed|aborted|dropped|error|failure)"
    r"|econn(?:reset|refused|aborted|dropped)"
    r"|\bepipe\b|\benotfound\b|\beai_again\b"
    r"|broken\s*pipe|socket\s*hang\s*up|socket\s*closed|socket\s*error"
    r"|network\s*(?:error|unreachable|is\s*unreachable|exception|failure|down)"
    r"|stream\s*(?:error|aborted|closed|interrupted|terminated|failed|reset)"
    r"|unexpected\s*end\s*of\s*(?:stream|file)|premature\s*close|incomplete\s*chunk"
    r"|fetch\s*failed|failed\s*to\s*fetch|tls\s*handshake|ssl\s*error"
    r"|bad\s*gateway|service\s*unavailable"
    r"|\b50[23]\b[\s\S]{0,30}(?:bad\s*gateway|service\s*unavailable)",
    re.I)

_HTTP_STATUS_RE = re.compile(
    r"(?:http(?:/\d(?:\.\d)?)?|status(?:[\s_-]*code)?|response[\s_-]*(?:code)?"
    r"|error[\s_-]*code|rc|exit(?:[\s_-]*code)?)\s*[:=#]?\s*(\d{3})",
    re.I)
_NAMED_STATUS_RE = re.compile(r"\b(408|409|425|429|500|501|502|503|504|507|508|524|529)\b")


def is_quota_error(text) -> bool:
    return bool(_QUOTA_RE.search(str(text or "")))


def _extract_status(text: str) -> int | None:
    if is_quota_error(text) and re.search(r"\b42901\b", text or ""):
        return 429
    m = _HTTP_STATUS_RE.search(text or "")
    if m:
        try:
            return int(m.group(1))
        except (TypeError, ValueError):
            return None
    m = _NAMED_STATUS_RE.search(text or "")
    if m:
        try:
            return int(m.group(1))
        except (TypeError, ValueError):
            return None
    return None


def classify_model_failure(error_text, exit_code=None, has_output: bool = True) -> dict:
    text = str(error_text or "").strip()
    _waf = detect_cloudwaf_block(text)
    if _waf["blocked"]:
        return {"category": CATEGORY_LLM_WAF_BLOCKED, "retryable": True,
                "upstream_status": 418, "reason": text[:300],
                "waf_event_id": _waf.get("event_id", "")}
    status = _extract_status(text)
    if text and is_quota_error(text):
        return {"category": CATEGORY_QUOTA, "retryable": False,
                "upstream_status": status, "reason": text[:300]}
    if text and _TIMEOUT_RE.search(text):
        return {"category": CATEGORY_TIMEOUT, "retryable": True,
                "upstream_status": status, "reason": text[:300]}
    if text and _NETWORK_RE.search(text):
        return {"category": CATEGORY_NETWORK, "retryable": True,
                "upstream_status": status, "reason": text[:300]}
    if exit_code == 0 and not has_output:
        return {"category": CATEGORY_NETWORK, "retryable": True,
                "upstream_status": status,
                "reason": "exit 0 with no verified output (model stream interrupted)"}
    return {"category": CATEGORY_UNKNOWN, "retryable": False,
            "upstream_status": status, "reason": text[:300]}


def _elapsed_text(elapsed_ms) -> str:
    try:
        ms = int(elapsed_ms)
    except (TypeError, ValueError):
        return ""
    if ms < 0:
        return ""
    if ms < 1000:
        return f"{ms}ms"
    return f"{ms / 1000:.1f}s"


def _status_text(status) -> str:
    try:
        return f"上游响应码 {int(status)}" if status is not None else ""
    except (TypeError, ValueError):
        return ""


def format_user_message(result: dict, *, attempts: int = 0, max_retries: int = 0,
                        elapsed_ms=None, model: str = "",
                        can_resume: bool = True) -> str:
    category = (result or {}).get("category") or CATEGORY_UNKNOWN
    status = (result or {}).get("upstream_status")
    reason = (result or {}).get("reason") or ""
    model_part = f"模型 {model}" if model else ""
    status_part = _status_text(status)
    elapsed_part = _elapsed_text(elapsed_ms)
    meta_parts = [p for p in (model_part, status_part,
                               (f"耗时 {elapsed_part}" if elapsed_part else "")) if p]
    meta = f"（{'，'.join(meta_parts)}）" if meta_parts else ""

    if category == CATEGORY_QUOTA:
        return ("当日模型配额已用尽（公共池免费模型额度已用尽）" + meta +
                "：可在「自定义模型」中配置自己的 API-Key 切换自有模型，"
                "或等待额度刷新（每日零点）后重试（额度类未自动重试）。")
    if category == CATEGORY_TIMEOUT:
        retry_part = (f"已自动重试 {attempts}/{max_retries} 次仍失败" if attempts
                      else "服务端未自动重试")
        resume_part = "会话上下文已保留，可在同一会话继续追问。" if can_resume else ""
        return f"上游瞬时抖动（上游模型响应超时{meta}）：{retry_part}，请稍后重试或简化问题后重发。{resume_part}"
    if category == CATEGORY_LLM_WAF_BLOCKED:
        _eid = (result or {}).get("waf_event_id") or ""
        retry_part = (f"进程内已重试 {attempts}/{max_retries} 次仍被拦截"
                      if attempts else "未自动重试")
        eid_part = f"，WAF 事件 ID {_eid}" if _eid else ""
        return (f"LLM 代理被 WAF 拦截（CloudWAF 418{meta}{eid_part}）：{retry_part}。"
                "请稍后重试或联系管理员处理 WAF 策略。")
    if category == CATEGORY_NETWORK:
        retry_part = (f"已自动重试 {attempts}/{max_retries} 次仍失败" if attempts
                      else "服务端未自动重试")
        resume_part = "会话上下文已保留，可在同一会话继续追问。" if can_resume else ""
        return f"上游瞬时抖动（模型流式连接中断/网络异常{meta}）：{retry_part}，请检查网络后重试。{resume_part}"
    detail = reason or "引擎未返回具体错误"
    return f"模型调用失败{meta}：{detail[:200]}。请稍后重试，或在同一会话继续追问。"


def log_failure(result: dict, *, session_id: str = "", model: str = "",
                elapsed_ms=None, attempts: int = 0, source: str = "",
                log=None) -> None:
    if log is None:
        try:
            from src.kernel.config import log as log
        except Exception:
            return
    category = (result or {}).get("category") or CATEGORY_UNKNOWN
    status = (result or {}).get("upstream_status")
    reason = ((result or {}).get("reason") or "")[:300]
    log.warning(
        f"{LOG_TAG} session_id={session_id or '-'} model={model or '-'} "
        f"category={category} upstream_status={status if status is not None else '-'} "
        f"elapsed_ms={elapsed_ms if elapsed_ms is not None else '-'} "
        f"attempts={attempts} retryable={bool((result or {}).get('retryable'))} "
        f"source={source or '-'} reason={reason}")