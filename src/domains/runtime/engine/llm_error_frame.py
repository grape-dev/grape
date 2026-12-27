from __future__ import annotations

import re

LLM_UPSTREAM_ERROR = "LLM_UPSTREAM_ERROR"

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
    if not isinstance(result, dict):
        return ""
    if result.get("_error") or result.get("_error_frame"):
        return ""
    code = str(result.get("exit_code") if result.get("exit_code") is not None else 0)
    if code not in ("0", ""):
        return ""
    blob = "\n".join(_texts(result))[:4000]
    if not blob.strip():
        return ""
    for err_code, pat in _PATTERNS:
        if pat.search(blob):
            return err_code
    if re.search(r"\bHTTP\s+(?:4\d\d|5\d\d)\b", blob, re.I) and _HTTP_LLM_HINT.search(blob):
        return LLM_UPSTREAM_ERROR
    return ""


def apply_upstream_llm_error(result) -> dict:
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
