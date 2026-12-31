from __future__ import annotations

DISPATCH_BLOCK_ANOMALY_KEY = "engine_blocked_anomaly"
DISPATCH_BLOCK_UNAVAILABLE_KEY = "engine_blocked_unavailable"
DISPATCH_BLOCK_EXECUTOR_KEY = "engine_blocked_executor"
DISPATCH_BLOCK_CAPACITY_KEY = "engine_blocked_capacity"

_UNAVAILABLE_REASONS = ("health_unavailable", "engine_missing")


def fallback_presentation(reason: str = "") -> dict:
    label_key = (DISPATCH_BLOCK_UNAVAILABLE_KEY
                 if str(reason or "") in _UNAVAILABLE_REASONS
                 else DISPATCH_BLOCK_ANOMALY_KEY)
    return {"label_key": label_key, "detail_key": "", "detail_params": {}}
