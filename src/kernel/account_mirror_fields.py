"""Account mirror field protection helpers.

B2 numeric value-source ledger (Issue #8066):
- MAX_REPORTED_ERRORS: 来源=五源登记：<undecided: 缺错误报告条数的业务或观测要求>；待决策占位，非最终策略值；env GRAPE_ACCOUNT_MIRROR_MAX_REPORTED_ERRORS 可覆盖；未设置时不截断错误条数。
- ERROR_DETAIL_MAX_CHARS: 来源=五源登记：<undecided: 缺错误明细字段长度的观测/日志要求>；待决策占位，非最终策略值；env GRAPE_ACCOUNT_MIRROR_ERROR_DETAIL_MAX_CHARS 可覆盖；未设置时保留完整错误明细。
- REVERT_REASON_MAX_CHARS: 来源=五源登记：<undecided: 缺账本 revert_error 字段长度的存储/观测要求>；待决策占位，非最终策略值；env GRAPE_ACCOUNT_MIRROR_REVERT_REASON_MAX_CHARS 可覆盖；未设置时保留完整原因文本。
"""
from __future__ import annotations

import json
import logging
import os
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
def _env_positive_int(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


MAX_REPORTED_ERRORS: int | None = _env_positive_int(
    "GRAPE_ACCOUNT_MIRROR_MAX_REPORTED_ERRORS"
)
ERROR_DETAIL_MAX_CHARS: int | None = _env_positive_int(
    "GRAPE_ACCOUNT_MIRROR_ERROR_DETAIL_MAX_CHARS"
)
REVERT_REASON_MAX_CHARS: int | None = _env_positive_int(
    "GRAPE_ACCOUNT_MIRROR_REVERT_REASON_MAX_CHARS"
)
_PRE_IMAGE_PURPOSE = "pre_image"


def _has_value(value: Any) -> bool:
    return value is not None and str(value) != ""


def format_error_detail(exc: BaseException) -> str:
    detail = f"{type(exc).__name__}: {exc}"
    if ERROR_DETAIL_MAX_CHARS is None:
        return detail
    return detail[:ERROR_DETAIL_MAX_CHARS]


def bound_revert_reason(reason: Any) -> str:
    text = str(reason or "")
    if REVERT_REASON_MAX_CHARS is None:
        return text
    return text[:REVERT_REASON_MAX_CHARS]


def _protect_columns(domain: str, row_id: str, values: dict, purpose: str) -> dict:
    rid = str(row_id)
    out = {c: values[c] for c in ACCOUNT_COLUMNS if c in values}
    if "email" in out and _has_value(out["email"]):
        out["email"] = crypto.encrypt_field(
            str(out["email"]),
            aad=crypto.mirror_aad(domain, rid, "email", purpose),
        )
    return out


def protect_mirror_row(domain: str, row_id: str, values: dict) -> dict:
    return _protect_columns(domain, row_id, values, "field")


def reveal_mirrored_email(domain: str, row_id: str, stored_email: Any) -> Any:
    if not _has_value(stored_email):
        return stored_email
    return crypto.decrypt_field(
        str(stored_email),
        aad=crypto.mirror_aad(domain, str(row_id), "email", "field"),
    )


def seal_pre_image(domain: str, row_id: str, values: dict) -> dict:
    return _protect_columns(domain, row_id, values, _PRE_IMAGE_PURPOSE)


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


def prepare_mirror_rows(source_columns, source_rows, *, domain: str,
                        protect: bool = True) -> tuple[list[dict], list[dict], int]:
    src_cols = list(source_columns or [])
    raw_rows = list(source_rows or [])
    prepared: list[dict] = []
    errors: list[dict] = []
    skipped = 0
    for raw in raw_rows:
        values = dict(zip(src_cols, raw))
        rid = str(values.get("id") or "")
        if not rid:
            skipped += 1
            errors.append({"id": "", "reason": "missing_id"})
            continue
        try:
            prepared.append(
                protect_mirror_row(domain, rid, values)
                if protect
                else {c: values[c] for c in ACCOUNT_COLUMNS if c in values}
            )
        except EncryptionKeyUnavailable as exc:
            skipped += 1
            errors.append({"id": rid, "reason": "encryption_unavailable"})
            log.warning(
                f"account_mirror prepare skipped domain={domain} id={rid} "
                f"reason=encryption_unavailable error={type(exc).__name__}"
            )
        except Exception as exc:
            skipped += 1
            errors.append({"id": rid, "reason": f"protect_failed:{type(exc).__name__}"})
            log.warning(
                f"account_mirror prepare skipped domain={domain} id={rid} "
                f"reason=protect_failed error={type(exc).__name__}"
            )
    return prepared, errors, skipped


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