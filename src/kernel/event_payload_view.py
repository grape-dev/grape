import json

from src.kernel.config import log


def payload_view(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    view = {}
    if payload.get("files"):
        view["files"] = payload["files"]
    if payload.get("guard_impact"):
        view["guard_impact"] = payload["guard_impact"]
    return view


def payload_view_from_json(raw, seq=None) -> dict:
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except Exception as e:
        log.warning(f"event payload view: parse failed seq={seq}: {e}")
        return {}
    return payload_view(payload)
