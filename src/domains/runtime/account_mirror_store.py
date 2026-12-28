"""Runtime-owned thin wrapper over the shared account mirror store core.

Runtime owns the target DB connection and table identity passed by its public
primitives; the shared ``AccountMirrorCore`` executes all SQL only on that
runtime-supplied connection. Runtime never imports mgmt.
"""
from __future__ import annotations

from typing import Any

from src.domains.contracts.account_mirror_core import (
    REVERT_PENDING,
    REVERT_REVERTED,
    AccountMirrorCore,
)
from src.kernel.account_mirror_fields import LEDGER_TABLE as _LEDGER_TABLE

DOMAIN = "runtime"
_ACCOUNT_TABLE = "grape_t_runtime_account_mirror"

_CORE = AccountMirrorCore(
    domain=DOMAIN,
    account_table=_ACCOUNT_TABLE,
    ledger_table=_LEDGER_TABLE,
)


def apply_account_rows(prepared_rows: list[dict], target_db, *, dry_run: bool = False,
                       read_count: int | None = None, pre_skipped: int = 0,
                       pre_errors: list[dict] | None = None,
                       emit_observability: bool = True) -> dict:
    return _CORE.apply_account_rows(
        prepared_rows, target_db, dry_run=dry_run, read_count=read_count,
        pre_skipped=pre_skipped, pre_errors=pre_errors,
        emit_observability=emit_observability,
    )


def mirror_from_source(source_columns, source_rows, target_db, *, dry_run: bool = False,
                       emit_observability: bool = True) -> dict:
    return _CORE.mirror_from_source(
        source_columns, source_rows, target_db, dry_run=dry_run,
        emit_observability=emit_observability,
    )


def revert_mirrored_accounts(target_db, *, dry_run: bool = False,
                             emit_observability: bool = True) -> dict:
    return _CORE.revert_mirrored_accounts(
        target_db, dry_run=dry_run, emit_observability=emit_observability
    )


def mirror_status(source_ids, target_db, *, emit_observability: bool = True) -> dict:
    return _CORE.mirror_status(
        source_ids, target_db, emit_observability=emit_observability
    )


def read_mirrored_account_email(account_id: str, stored_email: Any) -> Any:
    return _CORE.read_mirrored_account_email(account_id, stored_email)


__all__ = [
    "DOMAIN",
    "REVERT_PENDING",
    "REVERT_REVERTED",
    "apply_account_rows",
    "mirror_from_source",
    "mirror_status",
    "read_mirrored_account_email",
    "revert_mirrored_accounts",
]
