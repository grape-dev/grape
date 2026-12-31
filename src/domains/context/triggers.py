from __future__ import annotations

from .kinds.issue_events import (
    is_issue_event,
    is_note_payload,
    issue_action,
    issue_number_from_payload,
)


class IssueKnowledgeTrigger:
    def resolve(self, event_header: str, payload: dict) -> list[str]:
        if not isinstance(payload, dict):
            return []
        if not is_issue_event(event_header, payload):
            return []
        if is_note_payload(payload, event_header):
            return []
        if issue_action(payload) not in ("close", "closed"):
            return []
        number = issue_number_from_payload(payload)
        if not number:
            return []
        return [f"issue:{number}"]
