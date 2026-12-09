"""公共池模型失败三分类与统一提示（Issue #6009）。

背景：公共池 opencode 免费模型在 Chat 长任务中途失败时，前端统一收敛为
「模型不响应」，用户与运维都无法区分是额度耗尽、上游模型超时还是流式连接
中断。本模块把上游失败文本收敛为三个稳定类别，供：

- ``transient_retry`` 复用同一分类参与重试决策（类别作为附加字段，不改变既有
  ``error_class`` 语义）；
- Chat 失败展示层生成可区分、可行动的专属提示；
- 失败落一条固定签名 ``[MODEL_FAILURE]`` 的结构化日志，含会话 id、模型、
  错误类别、上游响应码与耗时，可按反馈时段直接检索。

设计约束：
- 纯判定、无副作用（日志写入仅由 ``log_failure`` 显式触发）；
- 未知形态回落 ``unknown`` 并保留原始摘要，不误报三类之一；
- 额度类不自动重试；超时/网络属瞬时失败，可有限重试。
"""
from __future__ import annotations

import re

CATEGORY_QUOTA = "quota_exhausted"
CATEGORY_TIMEOUT = "upstream_timeout"
CATEGORY_NETWORK = "stream_network"
CATEGORY_UNKNOWN = "unknown"

#: 可自动重试的瞬时类别（额度类不在内）。
RETRYABLE_CATEGORIES = (CATEGORY_TIMEOUT, CATEGORY_NETWORK)

#: 可被前端/日志稳定消费的错误码标签（避免只靠自然语言匹配）。
CATEGORY_LABELS = {
    CATEGORY_QUOTA: "额度耗尽",
    CATEGORY_TIMEOUT: "上游模型超时",
    CATEGORY_NETWORK: "流式连接中断",
    CATEGORY_UNKNOWN: "未知失败",
}

#: 结构化日志固定签名（Loki/值班可按该 tag + 时间段检索）。
LOG_TAG = "[MODEL_FAILURE]"

# 42901 / insufficient_quota / 额度用完 —— 与 transient_retry 原配额口径一致。
_QUOTA_RE = re.compile(
    r"\b42901\b"
    r"|insufficient[\s_-]*quota"
    r"|quota[\s_-]*(?:exhaust\w*|exceed\w*|used[\s_-]*up|limit)"
    r"|(?:额度|配额)[\s\S]{0,12}(?:用完|耗尽|不足|超限|已用尽)"
    r"|(?:用完|耗尽|不足|已用尽)[\s\S]{0,12}(?:额度|配额)",
    re.I)

# 上游模型超时：只认明确超时语义，避免把普通长任务描述误判为超时。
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

# 流式连接中断/网络异常：连接级或流级关键词。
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
    """额度/配额耗尽判定（42901 / 额度用完 / insufficient_quota）。"""
    return bool(_QUOTA_RE.search(str(text or "")))


def _extract_status(text: str) -> int | None:
    """从上游错误文本提取响应码；42901 归一到 429。"""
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
    """上游失败文本 → 三分类结果。

    返回 ``{category, retryable, upstream_status, reason}``。
    优先级：额度 > 超时 > 网络 > 未知。额度类文案即便同时含 retry/超时词也判额度。
    """
    text = str(error_text or "").strip()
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
    # exit 0 但无可信产出 = 模型流静默中断，与网络断流同属可重试瞬时类。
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
    """按三分类生成用户可读的专属提示（替换统一「模型不响应」）。

    ``attempts > 0`` 表示服务端已自动重试过，提示中体现次数；额度类明确不重试。
    """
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
    """写固定签名结构化失败日志（会话 id/模型/类别/上游响应码/耗时）。"""
    if log is None:
        try:
            from src.kernel.config import log as log  # noqa: F811 - 延迟导入避免循环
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