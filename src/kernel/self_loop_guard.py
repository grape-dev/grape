from __future__ import annotations

COMMENT_EVENT_TYPES: frozenset[str] = frozenset({
    "issue_comment",
    "note_hook_pr",
})

SELF_LOOP_EVENT_TYPES: frozenset[str] = COMMENT_EVENT_TYPES | frozenset({
    "issue_updated",
    "issue_closed",
})
