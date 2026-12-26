"""Account mirror field protection helpers.

B2 numeric value-source ledger (currently undecided, tracked in Issue #8066):
- MAX_REPORTED_ERRORS = 20 -> <undecided: 需要错误报告条数的业务或观测要求>
- ERROR_DETAIL_MAX_CHARS = 160 -> <undecided: 需要错误明细字段长度的观测/日志要求>
- REVERT_REASON_MAX_CHARS = 120 -> <undecided: 需要账本 revert_error 字段长度的存储/观测要求>
"""
from __future__ import annotations

import json
import logging
from typing import Any

from src.kernel import crypto
from src.kernel.crypto import EncryptionKeyUnavailable

log = logging.getLogger(__name__)

ACCOUNT_COLUMNS = (
    "id", "username", "email", "email_source", "nickname", "avatar_url",
    "status", "token_version", "email_verified", "email_is_placeholder",
    "created_by_oauth", "last_active_at", "last_login_at", "created_at",
    "updated_at",
)
LEDGER_COLUMNS = (
    "id", "action", "pre_image", "mirrored_at", "reverted_at",
    "revert_status", "revert_error",
)
LEDGER_TABLE = "grape_t_account_mirror_ledger"
MIRROR_TABLES = {
    "runtime": "grape_t_runtime_account_mirror",
    "insight": "grape_t_insight_account_mirror",
}
MAX_REPORTED_ERRORS = 20
ERROR_DETAIL_MAX_CHARS = 160
REVERT_REASON_MAX_CHARS = 120
_PRE_IMAGE_PURPOSE = "pre_image"


def _has_value(value: Any) -> bool:
    return value is not None and str(value) != ""


def format_error_detail(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:ERROR_DETAIL_MAX_CHARS]}"


def bound_revert_reason(reason: Any) -> str:
    return str(reason or "")[:REVERT_REASON_MAX_CHARS]


def protect_mirror_row(domain: str, row_id: str, values: dict) -> dict:
    rid = str(row_id)
    out = {c: values[c] for c in ACCOUNT_COLUMNS if c in values}
    if "email" in out and _has_value(out["email"]):
        out["email"] = crypto.encrypt_field(
            str(out["email"]),
            aad=crypto.mirror_aad(domain, rid, "email", "field"),
        )
    return out


def reveal_mirrored_email(domain: str, row_id: str, stored_email: Any) -> Any:
    if not _has_value(stored_email):
        return stored_email
    return crypto.decrypt_field(
        str(stored_email),
        aad=crypto.mirror_aad(domain, str(row_id), "email", "field"),
    )


def seal_pre_image(domain: str, row_id: str, values: dict) -> dict:
    rid = str(row_id)
    out = {c: values[c] for c in ACCOUNT_COLUMNS if c in values}
    if "email" in out and _has_value(out["email"]):
        out["email"] = crypto.encrypt_field(
            str(out["email"]),
            aad=crypto.mirror_aad(domain, rid, "email", _PRE_IMAGE_PURPOSE),
        )
    return out


def open_pre_image(domain: str, row_id: str, values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("pre_image must be an object")
    rid = str(row_id)
    out = dict(values)
    unknown = set(out) - set(ACCOUNT_COLUMNS)
    if unknown:
        raise ValueError("pre_image contains unknown columns")
    if "email" in out and _has_value(out["email"]):
        if not isinstance(out["email"], str) or not out["email"].startswith(
            crypto.MIRROR_ENC_PREFIX
        ):
            raise ValueError("pre_image email is not sealed")
        out["email"] = crypto.decrypt_field(
            out["email"],
            aad=crypto.mirror_aad(domain, rid, "email", _PRE_IMAGE_PURPOSE),
        )
    return out


def encode_pre_image(domain: str, row_id: str, values: dict) -> str:
    return json.dumps(
        seal_pre_image(domain, row_id, values),
        ensure_ascii=False, sort_keys=True, default=str,
    )


def decode_pre_image(domain: str, row_id: str, raw: Any) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        log.warning(f"account_mirror pre_image unreadable id={row_id}: {type(exc).__name__}")
        return None
    try:
        return open_pre_image(domain, row_id, parsed)
    except EncryptionKeyUnavailable:
        raise
    except Exception as exc:
        log.warning(f"account_mirror pre_image unreadable id={row_id}: {type(exc).__name__}")
        return None