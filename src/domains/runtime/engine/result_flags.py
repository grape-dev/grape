
EMPTY_ERROR_FRAME_REASON = "engine error frame with empty payload"


def result_is_error(result) -> bool:
    if not isinstance(result, dict):
        return False
    return bool(result.get("_error")) or bool(result.get("_error_frame"))


def result_failure_reason(result) -> str:
    if not isinstance(result, dict):
        return ""
    _text = str(result.get("_error") or "").strip()
    if _text:
        return _text
    if not result.get("_error_frame"):
        return ""
    _raw_frame = str(result.get("_raw_frame") or "").strip()
    if _raw_frame:
        return f"{EMPTY_ERROR_FRAME_REASON} (raw={_raw_frame})"
    return EMPTY_ERROR_FRAME_REASON
