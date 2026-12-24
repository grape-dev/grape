"""上游 LLM 错误帧识别（任务假成功防线）。

背景：引擎（hermes/opencode）把上游 4xx 当作 assistant 文本输出，ACP 侧
``stopReason=end_turn``、``exit_code=0``，平台据此判 completed——任务显示成功但
一行代码都没产出（实测：``HTTP 403: user daily token limit exceeded``）。

本模块只做**纯文本识别**，不引入网络/DB 依赖：
- 命中「鉴权失败 / 配额耗尽 / 上游 5xx 拒服务」特征 → 返回稳定 error_code；
- 调用方（worker 终态合并处）把它翻成失败帧，服务端按既有 error 通道回填
  ``failure_info``，不再把配置/配额问题记成任务成功。
"""
from __future__ import annotations

import re

LLM_UPSTREAM_ERROR = "LLM_UPSTREAM_ERROR"

# 顺序即优先级：先给最具体的错误码，再退到通用上游错误。
_PATTERNS = (
    ("LLM_QUOTA_EXCEEDED", re.compile(
        r"daily token limit|quota (?:exceeded|exhausted)|insufficient[_ ]quota|"
        r"exceeded your current quota|resource_exhausted", re.I)),
    ("LLM_AUTH_FAILED", re.compile(
        r"api key not found|invalid api key|incorrect api key|"
        r"authentication fails?|unauthorized|\b401\b", re.I)),
    ("LLM_RATE_LIMITED", re.compile(
        r"rate limit|too many requests|\b429\b", re.I)),
)

_HTTP_LLM_HINT = re.compile(
    r"opengw|deepseek|openai|anthropic|gemini|dashscope|qwen|moonshot|"
    r"chat/completions|/v1/messages", re.I)


def _texts(result: dict):
    for key in ("text", "result_text", "error", "message", "summary"):
        v = result.get(key)
        if isinstance(v, str) and v.strip():
            yield v
    for item in (result.get("errors") or []):
        if isinstance(item, str) and item.strip():
            yield item
        elif isinstance(item, dict):
            for key in ("message", "error", "text"):
                v = item.get(key)
                if isinstance(v, str) and v.strip():
                    yield v


def detect_upstream_llm_error(result) -> str:
    """命中上游 LLM 错误特征时返回 error_code，否则返回空串。

    只在「无正常产出」时判定：调用方保证 result 内没有工具调用/文件变更证据，
    或 exit_code 为 0/None（引擎已退出）。
    """
    if not isinstance(result, dict):
        return ""
    if result.get("_error") or result.get("_error_frame"):
        return ""  # 已是失败帧，交给既有通道
    code = str(result.get("exit_code") if result.get("exit_code") is not None else 0)
    if code not in ("0", ""):
        return ""  # 非零退出码本就是失败
    blob = "\n".join(_texts(result))[:4000]
    if not blob.strip():
        return ""
    for err_code, pat in _PATTERNS:
        if pat.search(blob):
            return err_code
    # 通用上游错误：明确带 HTTP 状态 + LLM 供应商线索，避免误判普通业务文本。
    if re.search(r"\bHTTP\s+(?:4\d\d|5\d\d)\b", blob, re.I) and _HTTP_LLM_HINT.search(blob):
        return LLM_UPSTREAM_ERROR
    return ""


def apply_upstream_llm_error(result) -> dict:
    """把识别结果翻成失败帧（幂等；非 dict 原样返回）。"""
    if not isinstance(result, dict):
        return result
    code = detect_upstream_llm_error(result)
    if not code:
        return result
    msg = ""
    for t in _texts(result):
        msg = t
        break
    out = dict(result)
    out["_error"] = f"{code}: {msg[:400]}"
    out["_error_code"] = code
    out["_error_frame"] = True
    out["_started"] = bool(result.get("_started"))
    return out
