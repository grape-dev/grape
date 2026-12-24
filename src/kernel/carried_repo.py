
from __future__ import annotations

import json
from typing import Any, Optional


def _as_mapping(payload: Optional[Any]) -> dict:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def parse_implementation_repo(carried: Optional[Any]) -> dict:
    carried = _as_mapping(carried)
    if not carried:
        return {}
    rk = (carried.get("target_repo_key")
          or carried.get("target_repository")
          or carried.get("implementation_repository") or "")
    if not isinstance(rk, str):
        return {}
    rk = rk.strip()
    if not rk or "/" not in rk:
        return {}
    from src.kernel.repo_key import to_repo_key
    return {"repo_key": to_repo_key(rk), "target": True,
            "branch": str(carried.get("target_branch") or "")}


def implementation_repo_from_event(evt: Optional[dict]) -> dict:
    if not isinstance(evt, dict):
        return {}
    carried = evt.get("carried_context")
    if carried is None:
        payload = evt.get("payload")
        if isinstance(payload, dict):
            carried = payload.get("carried_context")
    return parse_implementation_repo(carried)
