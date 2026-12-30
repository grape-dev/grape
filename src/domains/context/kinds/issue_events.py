from __future__ import annotations


def clean_value(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return text if text and text.lower() != "none" else ""


def noteable_type(payload: dict) -> str:
    attrs = payload.get("object_attributes")
    if isinstance(attrs, dict):
        value = clean_value(attrs.get("noteable_type"))
        if value:
            return value.lower()
    return clean_value(payload.get("noteable_type")).lower()


def is_note_payload(payload: dict, event_header: str = "") -> bool:
    kind = clean_value(payload.get("object_kind")).lower()
    if kind == "note":
        return True
    if noteable_type(payload):
        return True
    return "note" in str(event_header or "").lower()


def is_pr_payload(payload: dict, action: str, event_header: str) -> bool:
    for key in ("pull_request", "merge_request"):
        if isinstance(payload.get(key), dict):
            return True
    issue = payload.get("issue")
    if isinstance(issue, dict) and issue.get("pull_request"):
        return True
    if noteable_type(payload) in ("mergerequest", "merge_request", "pullrequest", "pull_request"):
        return True
    haystack = f"{action} {event_header}".lower()
    return "merge_request" in haystack or "pull_request" in haystack


def issue_number_from_payload(payload: dict) -> str:
    issue = payload.get("issue")
    if isinstance(issue, dict):
        for key in ("number", "iid", "id"):
            value = clean_value(issue.get(key))
            if value:
                return value
    attrs = payload.get("object_attributes")
    if isinstance(attrs, dict):
        for key in ("noteable_iid", "noteable_id"):
            value = clean_value(attrs.get(key))
            if value:
                return value
        if not is_note_payload(payload):
            for key in ("iid", "number", "id"):
                value = clean_value(attrs.get(key))
                if value:
                    return value
    for key in ("noteable_iid", "number", "issue_number"):
        value = clean_value(payload.get(key))
        if value:
            return value
    return ""


def is_issue_event(event_header: str, payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    action = str(payload.get("action") or payload.get("object_kind") or "").lower()
    header = str(event_header or "").lower()
    if is_pr_payload(payload, action, header):
        return False
    if is_note_payload(payload, header):
        noteable = noteable_type(payload)
        if noteable and noteable != "issue":
            return False
        if noteable == "issue" or isinstance(payload.get("issue"), dict) or "issue" in header:
            return bool(issue_number_from_payload(payload))
        return False
    if isinstance(payload.get("issue"), dict) or "issue" in header or "issue" in action or payload.get("issue_number"):
        return bool(issue_number_from_payload(payload))
    return False


def issue_action(payload: dict) -> str:
    action = clean_value(payload.get("action")).lower()
    attrs = payload.get("object_attributes")
    if isinstance(attrs, dict):
        attr_action = clean_value(attrs.get("action")).lower()
        if attr_action:
            action = attr_action
    return action
