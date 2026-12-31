from src.kernel.config import log


def broadcast_enabled_value(raw) -> bool:
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return True
        low = s.lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
        try:
            return int(s) != 0
        except ValueError:
            return False
    try:
        return int(raw) != 0
    except (TypeError, ValueError):
        return False


def is_missing_broadcast_column_error(exc) -> bool:
    msg = str(exc or "").lower()
    return "broadcast_enabled" in msg and any(
        k in msg for k in ("no such column", "unknown column", "does not exist"))


def broadcast_member_admissible(runtime_row=None, *, runtime_id=None, name="",
                                broadcast_enabled=None) -> tuple[bool, str]:
    if isinstance(runtime_row, dict):
        runtime_id = runtime_row.get("runtime_id", runtime_row.get("id", runtime_id))
        name = runtime_row.get("name", name) or ""
        broadcast_enabled = runtime_row.get("broadcast_enabled", broadcast_enabled)
    elif runtime_row is not None and broadcast_enabled is None:
        broadcast_enabled = runtime_row
    if broadcast_enabled_value(broadcast_enabled):
        try:
            from src.kernel.runtime_obs_metrics import record_broadcast_admission
            from src.kernel.otel import feature_span
            from src.kernel.profiling import feature_profile
            with feature_span("broadcast.admission",
                              {"runtime_id": str(runtime_id), "outcome": "admit"}):
                with feature_profile({"feature": "broadcast",
                                      "operation": "admission"}):
                    record_broadcast_admission("admit", "ok")
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"broadcast admission observability skipped: {_oe}")
        return True, ""
    try:
        from src.kernel.runtime_obs_metrics import record_broadcast_admission
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("broadcast.admission",
                          {"runtime_id": str(runtime_id), "outcome": "reject"}):
            with feature_profile({"feature": "broadcast",
                                  "operation": "admission"}):
                record_broadcast_admission("reject", "broadcast_disabled")
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"broadcast admission observability skipped: {_oe}")
    label = str(name or runtime_id or "unknown")
    rid = runtime_id if runtime_id is not None else "unknown"
    return False, (
        f"引擎 {label}（runtime_id={rid}）已关闭广播（broadcast_enabled=0），"
        f"不可加入引擎池；请先打开该引擎的广播开关（broadcast_enabled=1），"
        f"或改选参与广播的引擎")
