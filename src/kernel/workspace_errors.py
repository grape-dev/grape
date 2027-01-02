from __future__ import annotations

import re
from enum import Enum


class WorkspaceErrorCode(str, Enum):
    """Workspace failure codes shared by preflight errors and failure_info.

    Member names use upper-case enum identifiers; values are the wire-level
    ``error_type`` contract strings consumed by task diagnostics.
    """

    GIT_DISK_FULL = "GIT_DISK_FULL"
    WORKSPACE_NO_SPACE = "WORKSPACE_NO_SPACE"
    CREDENTIAL_UNAVAILABLE = "CREDENTIAL_UNAVAILABLE"
    DELIVERY_FAILED = "DELIVERY_FAILED"
    WORKSPACE_PATH = "workspace_path"
    WORKSPACE_PERMISSION = "workspace_permission"


CAPACITY_ERROR_CODES = frozenset((
    WorkspaceErrorCode.GIT_DISK_FULL.value,
    WorkspaceErrorCode.WORKSPACE_NO_SPACE.value,
))

_CAPACITY_ERRNO_PATTERNS = (
    ("ENOSPC", re.compile(
        r"\bENOSPC\b|no space left on device|not enough space|"
        r"insufficient (?:disk )?space|disk full",
        re.IGNORECASE)),
    ("EDQUOT", re.compile(
        r"\bEDQUOT\b|disk quota exceeded|quota exceeded",
        re.IGNORECASE)),
    ("EIO", re.compile(
        r"\bEIO\b|input/output error|i/o error|file write error|"
        r"unable to write (?:new )?(?:loose object|index|pack).*|"
        r"unpack-objects failed|fatal: write error|write error:",
        re.IGNORECASE)),
)


def capacity_errno_reason(text) -> str:
    if text is None:
        return ""
    raw = (getattr(text, "stderr", "") or "") + "\n" + (getattr(text, "stdout", "") or "")
    if not isinstance(text, str):
        text = raw if raw.strip() else ""
    s = str(text or "")
    if not s:
        return ""
    for label, pattern in _CAPACITY_ERRNO_PATTERNS:
        if pattern.search(s):
            return label
    return ""


def is_capacity_error_code(code) -> bool:
    return str(code or "").strip() in CAPACITY_ERROR_CODES


__all__ = [
    "WorkspaceErrorCode",
    "CAPACITY_ERROR_CODES",
    "capacity_errno_reason",
    "is_capacity_error_code",
]
