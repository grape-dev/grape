from __future__ import annotations


def record_token_leak(outcome: str) -> None:
    try:
        from src.domains.insight.observability import record_session_token_leak
        record_session_token_leak(outcome)
    except Exception:
        pass
