
import os

from src.kernel.self_loop_guard import (
    COMMENT_EVENT_TYPES,
    SELF_LOOP_EVENT_TYPES,
)
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES

OUTBOUND_ISSUE_EVENT_TYPES = (
    "issue_opened", "issue_updated", "issue_closed",
    "issue_reopened", "issue_assigned", "issue_labeled",
)

LEDGER_EVENT_TYPES = SELF_LOOP_EVENT_TYPES | frozenset(OUTBOUND_ISSUE_EVENT_TYPES)

GENERIC_DEDUP_EXEMPT_EVENT_TYPES = (
    frozenset({
        "a2a_event", "admin_action", "assignee_changed", "takeover",
        "cross_scene_handoff", "skill_resolve_failed",
    })
    | COMMENT_EVENT_TYPES
    | frozenset(SYSTEM_TRACE_EVENT_TYPES)
)

PARENT_COMMENT_ID_KEY = "parent_comment_id"
LOOP_DEPTH_KEY = "loop_depth"
MAX_COMMENT_LOOP_DEPTH = 3


def _max_comment_loop_depth() -> int:
    raw = str(os.environ.get("COMMENT_LOOP_MAX_DEPTH") or "").strip()
    if not raw:
        return MAX_COMMENT_LOOP_DEPTH
    try:
        val = int(raw)
    except ValueError:
        return MAX_COMMENT_LOOP_DEPTH
    return val if val > 0 else MAX_COMMENT_LOOP_DEPTH


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def comment_loop_metadata(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    _oa = payload.get("object_attributes")
    _oa = _oa if isinstance(_oa, dict) else {}
    parent = payload.get(PARENT_COMMENT_ID_KEY) or _oa.get(PARENT_COMMENT_ID_KEY)
    depth = payload.get(LOOP_DEPTH_KEY)
    if depth is None:
        depth = _oa.get(LOOP_DEPTH_KEY)
    meta = {}
    if parent:
        meta[PARENT_COMMENT_ID_KEY] = str(parent)
    if depth is not None:
        meta[LOOP_DEPTH_KEY] = _as_int(depth)
    return meta


def is_comment_loop_exceeded(loop_depth) -> bool:
    return _as_int(loop_depth) >= _max_comment_loop_depth()


__all__ = [
    "COMMENT_EVENT_TYPES",
    "SELF_LOOP_EVENT_TYPES",
    "GENERIC_DEDUP_EXEMPT_EVENT_TYPES",
    "OUTBOUND_ISSUE_EVENT_TYPES",
    "LEDGER_EVENT_TYPES",
    "PARENT_COMMENT_ID_KEY",
    "LOOP_DEPTH_KEY",
    "MAX_COMMENT_LOOP_DEPTH",
    "comment_loop_metadata",
    "is_comment_loop_exceeded",
]
