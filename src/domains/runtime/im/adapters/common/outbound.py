"""渠道 outbound 的共享实现（重复项下沉，Issue #7360）。

各渠道的响应头/请求体形状不同，共享函数只收口「同构」部分：打码的键集合、
重试秒数的求值与夹取区间由调用方以显式参数/形状开关传入，协议差异仍留在渠道侧。
"""

from __future__ import annotations

_RETRY_AFTER_MAX = 60.0


def redact_payload(payload: dict, *, keys: tuple[str, ...] = ("token", "bot_token")) -> dict:
    """返回浅拷贝并把敏感键替换为 ``***``；非 dict 入参返回空 dict。"""
    if not isinstance(payload, dict):
        return {}
    redacted = dict(payload)
    for key in keys:
        if key in redacted:
            redacted[key] = "***"
    return redacted


def retry_after_seconds(headers: dict, body: dict, *, body_params: bool = False) -> float:
    """429 重试等待秒数，夹取 [0, 60]。

    ``body_params=True`` 对应 Telegram 形状：``body.parameters.retry_after`` 优先于响应头；
    ``False`` 对应 Slack 形状：响应头 ``Retry-After`` 优先，其次 ``body.retry_after``。
    """
    header_raw = (headers or {}).get("Retry-After") or (headers or {}).get("retry-after")
    body_raw = None
    if isinstance(body, dict):
        if body_params:
            params = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
            body_raw = params.get("retry_after")
        else:
            body_raw = body.get("retry_after")
    if body_params:
        raw = body_raw if body_raw is not None else header_raw
    else:
        raw = header_raw if header_raw is not None else body_raw
    try:
        value = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        value = 1.0
    return max(0.0, min(value, _RETRY_AFTER_MAX))


__all__ = ["redact_payload", "retry_after_seconds"]