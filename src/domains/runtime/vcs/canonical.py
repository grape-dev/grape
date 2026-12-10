from __future__ import annotations

from src.domains.runtime.vcs.card_defaults import (
    DEFAULT_BODY_PATHS,
    DEFAULT_CONTENT_KEY_PATHS,
    DEFAULT_OBJECT_FAMILY_PATHS,
)
from src.domains.runtime.vcs.event_types import (
    ALL_ISSUE_EVENTS,
    ALL_PR_EVENTS,
    ISSUE_ASSIGNED,
    ISSUE_CLOSED,
    ISSUE_COMMENT,
    ISSUE_LABELED,
    ISSUE_OPENED,
    ISSUE_REOPENED,
    ISSUE_UPDATED,
    PR_CLOSED,
    PR_COMMENT,
    PR_MERGED,
    PR_OPENED,
    PR_REVIEW,
    PR_UPDATED,
)

_ACTION_BY_EVENT = {
    ISSUE_OPENED: "open",
    ISSUE_UPDATED: "update",
    ISSUE_CLOSED: "close",
    ISSUE_REOPENED: "reopen",
    ISSUE_ASSIGNED: "update",
    ISSUE_LABELED: "update",
    PR_OPENED: "open",
    PR_UPDATED: "update",
    PR_CLOSED: "close",
    PR_MERGED: "merge",
    PR_REVIEW: "review",
    PR_COMMENT: "comment",
    ISSUE_COMMENT: "comment",
}

_PRESERVE_RAW_ACTIONS = {
    PR_OPENED: ("reopen",),
    PR_UPDATED: ("edited",),
    PR_REVIEW: ("submitted", "created", "dismissed", "edited"),
}

_ISSUE_FAMILY_KEYS = ("issue", "issues", "issue_comment", "note")
_PR_FAMILY_KEYS = ("pull_request", "pull_request_comment", "merge_request",
                   "note", "pull_request_review", "pull_request_review_comment")

_DEFAULT_BODY_PATHS = DEFAULT_BODY_PATHS
_DEFAULT_CONTENT_KEY_PATHS = DEFAULT_CONTENT_KEY_PATHS
_DEFAULT_OBJECT_FAMILY_PATHS = DEFAULT_OBJECT_FAMILY_PATHS


def lookup_path(payload: dict, path: str):
    cur = payload
    for seg in str(path or "").split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur.get(seg)
    return cur


def first_path(payload: dict, paths) -> str:
    for path in paths or ():
        value = lookup_path(payload, path)
        if value is None:
            continue
        text = str(value)
        if text:
            return text
    return ""


def _family_key(action_map: dict, family: str) -> dict:
    keys = _PR_FAMILY_KEYS if family == "pull_request" else _ISSUE_FAMILY_KEYS
    for key in keys:
        sub = action_map.get(key)
        if isinstance(sub, dict):
            return sub
    return {}


def _event_family(event_type: str) -> str:
    if event_type in ALL_PR_EVENTS:
        return "pull_request"
    if event_type in ALL_ISSUE_EVENTS:
        return "issue"
    return ""


_OBJECT_FAMILY_NAMES = {"pull_request": "pr", "issue": "issue"}


def _object_family_name(family: str) -> str:
    return _OBJECT_FAMILY_NAMES.get(family, family)


def _resolve_object_family(payload: dict, specs) -> str:
    for spec in specs or ():
        if isinstance(spec, dict):
            path = spec.get("path", "")
            expected = spec.get("equals")
            value = lookup_path(payload, path)
            if expected is None:
                if value:
                    return "pr"
            elif value is not None and str(value) == str(expected):
                return "pr"
        else:
            if lookup_path(payload, spec):
                return "pr"
    return ""


def _card_declarations(card):
    if card is None:
        return {
            "webhook_action_map": {},
            "webhook_body_paths": _DEFAULT_BODY_PATHS,
            "webhook_content_key_paths": _DEFAULT_CONTENT_KEY_PATHS,
            "webhook_object_family_paths": _DEFAULT_OBJECT_FAMILY_PATHS,
        }
    return {
        "webhook_action_map": getattr(card, "webhook_action_map", {}) or {},
        "webhook_body_paths": getattr(card, "webhook_body_paths", ()) or _DEFAULT_BODY_PATHS,
        "webhook_content_key_paths": getattr(card, "webhook_content_key_paths", ()) or _DEFAULT_CONTENT_KEY_PATHS,
        "webhook_object_family_paths": getattr(card, "webhook_object_family_paths", ()) or _DEFAULT_OBJECT_FAMILY_PATHS,
    }


def _apply_action_map(event_type: str, raw_action: str, action_map: dict) -> str:
    if not action_map or not raw_action:
        return event_type
    family = _event_family(event_type)
    sub = _family_key(action_map, family) if family else {}
    mapped = sub.get(raw_action) if sub else None
    if mapped is None:
        mapped = action_map.get(raw_action)
        if isinstance(mapped, dict):
            mapped = None
    if not mapped or mapped == event_type:
        return event_type
    if event_type in (ISSUE_UPDATED, PR_UPDATED):
        return mapped
    return event_type


def build_canonical(provider: str, evt: dict, raw_action: str = "",
                    card=None) -> dict:
    if not isinstance(evt, dict):
        return evt
    payload = evt.get("payload")
    if not isinstance(payload, dict):
        payload = {}
        evt["payload"] = payload
    if card is None:
        try:
            from src.domains.runtime.vcs.platform_card import get_platform_card
            card = get_platform_card(provider)
        except (ImportError, AttributeError) as e:
            from src.kernel.config import log
            log.warning(f"canonicalize_event: platform card code mismatch for "
                        f"provider={provider!r} ({type(e).__name__}: {e!r}); "
                        f"continuing with empty declarations")
            card = None
        except Exception as e:
            from src.kernel.config import log
            log.warning(f"canonicalize_event: no usable platform card for "
                        f"provider={provider!r} ({type(e).__name__}: {e!r}); "
                        f"continuing with empty declarations")
            card = None
    decl = _card_declarations(card)

    raw_action = str(raw_action or payload.get("_raw_action") or "").lower()
    event_type = str(evt.get("type") or "")
    event_type = _apply_action_map(event_type, raw_action, decl["webhook_action_map"])

    object_family = _resolve_object_family(payload, decl["webhook_object_family_paths"])
    if event_type == ISSUE_COMMENT and object_family == "pr":
        event_type = PR_COMMENT
    if not object_family:
        object_family = _object_family_name(_event_family(event_type))

    canonical_body = first_path(payload, decl["webhook_body_paths"])
    canonical_content_key = first_path(payload, decl["webhook_content_key_paths"])
    canonical_action = _ACTION_BY_EVENT.get(event_type, raw_action)
    if raw_action in _PRESERVE_RAW_ACTIONS.get(event_type, ()):
        canonical_action = raw_action

    evt["type"] = event_type
    evt["canonical_event"] = event_type
    evt["canonical_action"] = canonical_action
    evt["canonical_content_key"] = canonical_content_key
    evt["canonical_body"] = canonical_body
    evt["canonical_object_family"] = object_family
    evt["canonical_actor"] = str(evt.get("actor") or "")
    evt["canonical_repo"] = str(evt.get("repository") or "")

    payload["_raw_action"] = raw_action
    payload["_canonical_event"] = event_type
    payload["_canonical_action"] = canonical_action
    payload["_canonical_content_key"] = canonical_content_key
    payload["_canonical_body"] = canonical_body
    payload["_canonical_object_family"] = object_family
    return evt
