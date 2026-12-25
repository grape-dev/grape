from __future__ import annotations

DEFAULT_BODY_PATHS = (
    "object_attributes.description",
    "issue.body",
    "changes.body.from",
    "changes.body.to",
)

DEFAULT_CONTENT_KEY_PATHS = (
    "comment.id",
    "object_attributes.id",
)

DEFAULT_OBJECT_FAMILY_PATHS = ()

DEFAULT_REDACT_KEYS = ("password", "hook_password", "webhook_password")

NON_EVENT_TYPE_VALUES = frozenset({"ping", "tag_push", "unknown"})

__all__ = [
    "DEFAULT_BODY_PATHS",
    "DEFAULT_CONTENT_KEY_PATHS",
    "DEFAULT_OBJECT_FAMILY_PATHS",
    "DEFAULT_REDACT_KEYS",
    "NON_EVENT_TYPE_VALUES",
]
