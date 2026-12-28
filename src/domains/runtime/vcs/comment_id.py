"""Comment id exchange contract (Issue #7497).

A comment id is comparable across create and list only when it is the numeric
upstream id. ``normalize_comment_id`` is the single extraction rule; the ``id``
field retains its original (hex string) form for backward compatibility — callers
that still hold an old hex value are not broken. The numeric id is exposed via
``note_id``; the hex form is also available in ``id_hex`` (and the legacy
``node_id`` / ``hex_id`` aliases).
"""
from __future__ import annotations

import re

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def normalize_comment_id(value) -> int | None:
    """Return the canonical positive integer comment id, or None if unavailable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None
        numeric = int(text)
        return numeric if numeric > 0 else None
    if isinstance(value, dict):
        for key in ("note_id", "id", "comment_id"):
            numeric = normalize_comment_id(value.get(key))
            if numeric is not None:
                return numeric
        return None
    return None


def is_hex_comment_id(value) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and bool(_HEX_RE.match(text)) and not text.isdigit()


def extract_hex_comment_id(value) -> str | None:
    """Return the original non-numeric (hex) comment id carried by a comment object."""
    if not isinstance(value, dict):
        return None
    for key in ("id_hex", "node_id", "hex_id", "discussion_id"):
        raw = value.get(key)
        if is_hex_comment_id(raw):
            return str(raw).strip()
    raw_id = value.get("id")
    if is_hex_comment_id(raw_id):
        return str(raw_id).strip()
    return None


def normalize_comment_record(record, *, ensure_note_id: bool = False):
    """Project one comment object onto the unified id contract.

    Already-conformant records are returned unchanged. The ``id`` field retains
    its original value (hex string when the provider returns one) for backward
    compatibility; the numeric id is exposed via ``note_id``. ``ensure_note_id``
    is kept for API symmetry but ``note_id`` is always populated when a numeric
    id is available.
    """
    if not isinstance(record, dict):
        return record
    numeric = normalize_comment_id(record)
    hex_id = extract_hex_comment_id(record)
    # A14 B1: id retains its original (hex string) form — do NOT override with numeric.
    # The numeric id is exposed via note_id for callers that need it (update/delete).
    changes: dict = {}
    if numeric is not None:
        if ensure_note_id:
            raw_note = record.get("note_id")
            if not (isinstance(raw_note, int) and not isinstance(raw_note, bool)
                    and raw_note == numeric):
                changes["note_id"] = numeric
        else:
            # Always expose note_id when a numeric id is available, even for issues.
            if record.get("note_id") != numeric:
                changes["note_id"] = numeric
    if hex_id:
        for key in ("id_hex", "node_id", "hex_id"):
            if record.get(key) != hex_id:
                changes[key] = hex_id
    if not changes:
        return record
    normalized = dict(record)
    normalized.update(changes)
    return normalized


def normalize_comment_records(resp, *, ensure_note_id: bool = False):
    """Apply ``normalize_comment_record`` to a list or a {comments: [...]} envelope."""
    if isinstance(resp, list):
        return [normalize_comment_record(item, ensure_note_id=ensure_note_id)
                for item in resp]
    if isinstance(resp, dict) and isinstance(resp.get("comments"), list):
        projected = dict(resp)
        projected["comments"] = [
            normalize_comment_record(item, ensure_note_id=ensure_note_id)
            for item in resp["comments"]
        ]
        return projected
    return resp
