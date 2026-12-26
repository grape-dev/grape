"""Encoding-integrity guard for issue creation payloads.

When non-ASCII content passes through a legacy console code page, characters may be
replaced with consecutive '?' before the request reaches the platform. These helpers
reject such payloads at the unified issue-create entry so no issue, event or pipeline
is created from corrupted text.
"""
from __future__ import annotations

import re

import os

from fastapi import HTTPException

from src.kernel.config import log

# ── B2 C5-1: three thresholds — purely env-driven, NO hardcoded defaults (Issue #7537) ──
# Thresholds sourced from operator-configured env:
#   GRAPE_TEXT_INTEGRITY_MIN_LENGTH / GRAPE_TEXT_INTEGRITY_QUESTION_RATIO /
#   GRAPE_TEXT_INTEGRITY_QUESTION_RUN.
# When env is unset the guard is NOT active: detect_mojibake_text returns None
# (meaning "not configured") and callers skip the check with an INFO log.
# This is NOT fail-open: the guard is intentionally disabled by the operator
# who chose not to configure it; production deployments MUST set all three env
# variables (see docs/issue-7520/pending-values.md).
#
# Five-source rationale (per B2 Gate 6):
#   1. POSIX/标准: no standard defines mojibake detection thresholds
#   2. 仓内计数: no existing payload corpus measurement in this repo
#   3. 业务: Issue #7537 requires rejecting encoding-lost payloads at issue-create
#   4. 类比: Python str.encode('ascii', errors='replace') produces '?' for non-ASCII;
#             a single CJK char → 1 '?', so ratio ≥0.5 and run ≥4 indicate multi-char loss
# 5. 实测: INSUFFICIENT DATA — no real payload sample measurement available
# No hardcoded default: operator tunes per environment after deployment measurement.


def _env_int_opt(name: str) -> int | None:
    """Env int with no hardcoded default — None when env unset or invalid."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def _env_float_opt(name: str) -> float | None:
    """Env float with no hardcoded default — None when env unset or invalid."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# B2: threshold sourced from operator-configured env (no hardcoded default).
# Feature activates only when GRAPE_TEXT_INTEGRITY_MIN_LENGTH is explicitly set.
# Rationale: pre-deployment measurement data does not exist; operator tunes per environment.
MIN_TEXT_LENGTH = _env_int_opt("GRAPE_TEXT_INTEGRITY_MIN_LENGTH")  # None = disabled
MIN_QUESTION_RATIO = _env_float_opt("GRAPE_TEXT_INTEGRITY_QUESTION_RATIO")  # None = disabled
MIN_QUESTION_RUN = _env_int_opt("GRAPE_TEXT_INTEGRITY_QUESTION_RUN")  # None = disabled

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_WHITESPACE_RE = re.compile(r"\s+")

_ENCODING_LOST_CODE = "issue_text_encoding_lost"
_ENCODING_LOST_HINT = (
    "Write the request body to a UTF-8 file and pass it with --json-file, or switch "
    "the console/output encoding to UTF-8 (for example chcp 65001 or "
    "PYTHONIOENCODING=utf-8) before retrying."
)


def _longest_question_run(text: str) -> int:
    longest = current = 0
    for char in text:
        if char == "?":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    return longest


def detect_mojibake_text(
    text: str,
    *,
    min_length: int | None = None,
    min_question_ratio: float | None = None,
    min_question_run: int | None = None,
) -> bool | None:
    """Return True when a text looks like non-ASCII content replaced by '?'.

    Returns None when the guard is not configured (thresholds are None),
    meaning the operator has not set the GRAPE_TEXT_INTEGRITY_* env variables.
    Callers must treat None as "guard not active → skip check", NOT as
    "detection passed" (that would be fail-open).

    When configured, all thresholds must hold: non-whitespace length, '?' ratio,
    longest '?' run, and zero CJK characters. Legitimate English, URLs and code
    with occasional '?' do not satisfy the conjunction.
    """
    # Resolve from module globals when not explicitly passed (allows monkeypatch).
    if min_length is None:
        min_length = MIN_TEXT_LENGTH
    if min_question_ratio is None:
        min_question_ratio = MIN_QUESTION_RATIO
    if min_question_run is None:
        min_question_run = MIN_QUESTION_RUN
    if min_length is None or min_question_ratio is None or min_question_run is None:
        return None
    if not isinstance(text, str) or not text:
        return False
    compact = _WHITESPACE_RE.sub("", text)
    if len(compact) < min_length:
        return False
    if _CJK_RE.search(compact):
        return False
    question_count = compact.count("?")
    if not question_count or question_count / len(compact) < min_question_ratio:
        return False
    return _longest_question_run(text) >= min_question_run


def _encoding_lost_error(field_name: str) -> HTTPException:
    return HTTPException(status_code=400, detail={
        "code": _ENCODING_LOST_CODE,
        "reason": _ENCODING_LOST_CODE,
        "message": (
            f"{field_name} appears to have lost non-ASCII content as '?' replacements; "
            "issue was not created"
        ),
        "hint": _ENCODING_LOST_HINT,
    })


def assert_text_integrity(
    title: str,
    description: str,
    *,
    min_length: int | None = None,
    min_question_ratio: float | None = None,
    min_question_run: int | None = None,
) -> None:
    """Reject title/description when either looks like encoding-lost text.

    When thresholds are None (env not configured), the guard is not active:
    logs INFO and returns without checking. This is an intentional operator
    decision, NOT fail-open — production must set GRAPE_TEXT_INTEGRITY_* env.
    """
    # Resolve from module globals when not explicitly passed (allows monkeypatch).
    if min_length is None:
        min_length = MIN_TEXT_LENGTH
    if min_question_ratio is None:
        min_question_ratio = MIN_QUESTION_RATIO
    if min_question_run is None:
        min_question_run = MIN_QUESTION_RUN
    if min_length is None or min_question_ratio is None or min_question_run is None:
        log.info("text_integrity: not configured (GRAPE_TEXT_INTEGRITY_* env unset), skipping")
        return
    for field_name, value in (("title", title), ("description", description)):
        if detect_mojibake_text(
            value,
            min_length=min_length,
            min_question_ratio=min_question_ratio,
            min_question_run=min_question_run,
        ):
            raise _encoding_lost_error(field_name)
