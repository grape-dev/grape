from __future__ import annotations

import logging
import threading
from typing import Any

PROVIDER_EMPTY_RESPONSE_METRIC = "grape_provider_empty_response_total"
PROVIDER_EMPTY_ENGINE_LABELS = (
    "aishell-dsh", "atomcode", "codearts", "codex", "cursor",
    "dsh", "hermes", "hwcloud", "opencode",
)
PROVIDER_EMPTY_ENGINE_OTHER = "other"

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
                PROVIDER_EMPTY_RESPONSE_METRIC,
                "Provider empty response failures by engine and outcome.",
                ["engine", "outcome"],
                registry=registry,
            )
        except Exception as _e:
            _log.debug(f"provider_empty_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def _norm(value, default: str) -> str:
    v = str(value or "").strip()
    return v if v else default


def _norm_engine(value) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return PROVIDER_EMPTY_ENGINE_OTHER
    head = raw.split(":", 1)[0]
    for label in sorted(PROVIDER_EMPTY_ENGINE_LABELS, key=len, reverse=True):
        if head == label or head.startswith(label + "-") or head.startswith(label + "_"):
            return label
    return PROVIDER_EMPTY_ENGINE_OTHER


def record_provider_empty_response(reason: str = "", *, task_id: str = "",
                                   engine: str = "", tool_count: int = 0,
                                   outcome: str = "") -> None:
    raw_engine = str(engine or "").strip()
    engine_label = _norm_engine(engine)
    outcome_label = _norm(outcome, "empty_response")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["counter"].labels(
                    engine=engine_label, outcome=outcome_label).inc()
            except Exception as _e:
                _log.debug(f"provider_empty_metrics: counter inc failed: {_e}")
    _log.error(
        f"provider_empty_response: task={task_id or '-'} "
        f"engine={raw_engine[:120] or '-'} engine_label={engine_label} "
        f"outcome={outcome_label} "
        f"tool_count={int(tool_count or 0)} "
        f"reason={str(reason or '')[:120]}")
