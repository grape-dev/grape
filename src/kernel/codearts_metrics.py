from __future__ import annotations

import logging
import threading
from typing import Any

_log = logging.getLogger(__name__)

OVERRIDDEN_TOTAL_METRIC = "grape_codearts_data_dir_overridden_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []

_OVERRIDDEN_DESC = (
    "codearts tasks started with an installer wrapper that unconditionally "
    "overrides KERNEL_DATA_DIR (per-task write allowlist ineffective) (issue #5370)"
)


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "overridden": Counter(OVERRIDDEN_TOTAL_METRIC, _OVERRIDDEN_DESC,
                                      registry=registry),
            }
        except (ImportError, ValueError):
            return False
        _INSTALLS.append(_inst)
        return True


def reset_installs() -> None:
    with _LOCK:
        _INSTALLS.clear()


def record_overridden() -> None:
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["overridden"].inc()
        except Exception as e:
            _log.debug(f"codearts_metrics: overridden counter inc failed: {e}")
