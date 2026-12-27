
import logging
import os

DEFAULT_PROBE_INTERVAL_SECONDS = 1800
_PROBE_INTERVAL_MIN = 1
_PROBE_INTERVAL_MAX = 86400

log = logging.getLogger("devops-bot")


def resolve_probe_interval_seconds() -> int:
    raw = (os.environ.get("RUNTIME_PROBE_INTERVAL") or "").strip()
    if not raw:
        return DEFAULT_PROBE_INTERVAL_SECONDS
    try:
        value = int(raw)
    except ValueError:
        log.warning(f"RUNTIME_PROBE_INTERVAL 非法值 '{raw}'（非整数），"
                    f"回退默认 {DEFAULT_PROBE_INTERVAL_SECONDS}s")
        return DEFAULT_PROBE_INTERVAL_SECONDS
    if value < _PROBE_INTERVAL_MIN or value > _PROBE_INTERVAL_MAX:
        log.warning(f"RUNTIME_PROBE_INTERVAL 非法值 '{raw}'（超出 1~86400 范围），"
                    f"回退默认 {DEFAULT_PROBE_INTERVAL_SECONDS}s")
        return DEFAULT_PROBE_INTERVAL_SECONDS
    return value
