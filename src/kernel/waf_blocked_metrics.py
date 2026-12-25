from __future__ import annotations

import logging
import threading
from typing import Any

WAF_BLOCKED_TOTAL_METRIC = "grape_waf_blocked_total"

_log = logging.getLogger("devops-bot")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                WAF_BLOCKED_TOTAL_METRIC,
                "Runtime reports blocked by CloudWAF (HTTP 418) by status and source.",
                ["status", "source"],
                registry=registry,
            )
        except Exception as _e:
            _log.debug(f"waf_blocked_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def _norm_status(status) -> str:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "418"
    return str(code if code > 0 else 418)


def record_waf_blocked(status=418, source="messages", *, count: int = 1,
                       task_id: str = "", hint: str = "") -> None:
    label_status = _norm_status(status)
    label_source = str(source or "messages").strip() or "messages"
    _n = max(int(count or 1), 1)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["counter"].labels(
                    status=label_status, source=label_source).inc(_n)
            except Exception as _e:
                _log.debug(f"waf_blocked_metrics: counter inc failed: {_e}")
    _log.warning(
        f"waf_blocked: task={task_id or '-'} status={label_status} "
        f"source={label_source} count={_n} hint={str(hint or '')[:160]}")
