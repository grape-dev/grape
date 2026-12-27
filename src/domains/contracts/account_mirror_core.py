from __future__ import annotations

from typing import Any

from src.domains.contracts.account_mirror_apply import ApplyService
from src.domains.contracts.account_mirror_ledger import (
    REVERT_PENDING,
    REVERT_REVERTED,
    LedgerRepository,
)
from src.domains.contracts.account_mirror_revert import RevertService
from src.domains.contracts.account_mirror_sql import batch_with_fallback
from src.domains.contracts.account_mirror_status import StatusService

__all__ = ["AccountMirrorCore", "REVERT_PENDING", "REVERT_REVERTED"]


class AccountMirrorCore:
    def __init__(self, *, domain: str, account_table: str, ledger_table: str):
        self.domain = domain
        self.account_table = account_table
        self.ledger_table = ledger_table
        self.ledger = LedgerRepository(domain=domain, ledger_table=ledger_table)

        def batch_write(cur, *, sql, items, params_for, failure_reason,
                        require_affected=False):
            return batch_with_fallback(
                self.domain, cur, sql=sql, items=items,
                params_for=params_for, failure_reason=failure_reason,
                require_affected=require_affected,
            )

        self.apply = ApplyService(
            domain=domain, account_table=account_table,
            ledger=self.ledger, batch_write=batch_write,
        )
        self.revert = RevertService(
            domain=domain, account_table=account_table,
            ledger=self.ledger, batch_write=batch_write,
        )
        self.status = StatusService(
            domain=domain, account_table=account_table, ledger=self.ledger,
        )

    def apply_account_rows(self, prepared_rows: list[dict], target_db, *,
                           dry_run: bool = False, read_count: int | None = None,
                           pre_skipped: int = 0, pre_errors: list[dict] | None = None,
                           emit_observability: bool = True) -> dict:
        return self.apply.apply_account_rows(
            prepared_rows, target_db, dry_run=dry_run, read_count=read_count,
            pre_skipped=pre_skipped, pre_errors=pre_errors,
            emit_observability=emit_observability,
        )

    def mirror_from_source(self, source_columns, source_rows, target_db, *,
                           dry_run: bool = False,
                           emit_observability: bool = True) -> dict:
        return self.apply.mirror_from_source(
            source_columns, source_rows, target_db, dry_run=dry_run,
            emit_observability=emit_observability,
        )

    def revert_mirrored_accounts(self, target_db, *, dry_run: bool = False,
                                 emit_observability: bool = True) -> dict:
        return self.revert.revert_mirrored_accounts(
            target_db, dry_run=dry_run, emit_observability=emit_observability
        )

    def mirror_status(self, source_ids, target_db, *,
                      emit_observability: bool = True) -> dict:
        return self.status.mirror_status(
            source_ids, target_db, emit_observability=emit_observability
        )

    def read_mirrored_account_email(self, account_id: str, stored_email: Any) -> Any:
        return self.status.read_mirrored_account_email(account_id, stored_email)