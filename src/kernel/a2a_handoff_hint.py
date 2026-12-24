from __future__ import annotations

from typing import Any

CROSS_PIPELINE_HANDOFF_EXAMPLE: dict[str, Any] = {
    "agent": "coding",
    "payload": {
        "repository": "owner/repo",
        "issue_number": "5",
        "target_scene_id": "custom-696e35a0",
        "target_node": "coding",
        "carried_context": {},
    },
}

PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE = "A2A_PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE"

PIPELINE_HANDOFF_PATH = "/api/pipeline/handoff"


def build_handoff_endpoint_hint(*, available_endpoint: str,
                                reason: str = "") -> dict[str, Any]:
    return {
        "available_endpoint": available_endpoint,
        "retry_hint": {
            "action": "retry_available_endpoint",
            "method": "POST",
            "url": available_endpoint,
            "params": {"target_scene_id": "<target scene id>",
                       "target_node": "<target node>"},
            "expected_result": "handoff dispatched against the event process",
        },
        "reason": reason,
    }


def build_mgmt_pipeline_handoff_unavailable(event_base_url: str, *,
                                            detail: str = "") -> dict[str, Any]:
    _base = (event_base_url or "").rstrip("/")
    if not _base:
        return {
            "code": 502,
            "error_code": PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE,
            "error_message": (
                "mgmt 无法解析 event 进程入口"
                + (f"（{detail}）" if detail else "")),
            "message": ("pipeline handoff upstream (event process) endpoint "
                        "could not be resolved"),
            "available_endpoint": None,
            "retry_hint": {
                "action": "resolve_event_endpoint",
                "method": "POST",
                "params": {"target_scene_id": "<target scene id>",
                           "target_node": "<target node>"},
                "expected_result": "handoff dispatched against the event process",
                "guidance": ("set GRAPE_EVENT_URL to the event process base URL "
                             "or register the event service in GSB, then retry"),
            },
            "reason": "event_endpoint_unresolved",
            "example": CROSS_PIPELINE_HANDOFF_EXAMPLE,
        }
    _hint = build_handoff_endpoint_hint(
        available_endpoint=f"{_base}{PIPELINE_HANDOFF_PATH}",
        reason="event_upstream_unavailable")
    _hint["retry_hint"]["headers"] = "keep the original Authorization header"
    return {
        "code": 502,
        "error_code": PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE,
        "error_message": (
            "mgmt 无法把跨流水线 handoff 转发到 event 进程"
            + (f"（{detail}）" if detail else "")),
        "message": "pipeline handoff upstream (event process) is unavailable",
        **_hint,
        "example": CROSS_PIPELINE_HANDOFF_EXAMPLE,
    }
