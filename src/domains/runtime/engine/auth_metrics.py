"""runtime 域的观测适配层（Issue #6562 QA O-4）。

routes/ 直接 import `domains.insight.observability` 会新增一条跨域直连依赖
（check-arch R4 计入新 pair）。指标调用下沉到域层适配函数，路由侧只依赖本域：
`routes → engine.auth_metrics → insight.observability`，后者是既有先例。
"""
from __future__ import annotations


def record_token_leak(outcome: str) -> None:
    """记录会话 token 泄漏处置结果（revoked / unverified）；失败静默。"""
    try:
        from src.domains.insight.observability import record_session_token_leak
        record_session_token_leak(outcome)
    except Exception:  # noqa: BLE001 - 指标失败不影响业务
        pass