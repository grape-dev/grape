from __future__ import annotations

from typing import Any

from src.domains.contracts.account_mirror_ledger import LedgerRepository
from src.domains.contracts.account_mirror_sql import (
    RevertDeletePlan,
    RevertUpdatePlan,
    columns_of,
    ph_for,
    safe_rollback,
    select_by_ids,
)
from src.kernel.account_mirror_fields import (
    ACCOUNT_COLUMNS,
    bound_revert_reason,
    decode_pre_image,
    format_error_detail,
    protect_mirror_row,
)
from src.kernel.config import log
from src.kernel.crypto import EncryptionKeyUnavailable


class RevertService:
    def __init__(self, *, domain: str, account_table: str,
                 ledger: LedgerRepository, batch_write):
        self.domain = domain
        self.account_table = account_table
        self.ledger = ledger
        self.batch_write = batch_write

    def _decode_pre(self, rid: str, pre_image: Any) -> tuple[dict | None, str]:
        if pre_image is None or str(pre_image).strip() == "":
            return None, "pre_image_missing"
        try:
            pre = decode_pre_image(self.domain, rid, pre_image)
        except EncryptionKeyUnavailable:
            return None, "encryption_unavailable"
        if not pre:
            return None, "pre_image_corrupt"
        return pre, ""

    def _pending(self, rid: str, reason: str, pending: list[tuple[str, str]]) -> None:
        bounded = bound_revert_reason(reason)
        pending.append((rid, bounded))
        log.warning(
            f"account_mirror revert domain={self.domain} pending id={rid} reason={bounded}"
        )

    def _plan(self, raw_rows: list[tuple], target_cols: list[str]) -> tuple[
            list[RevertUpdatePlan], list[RevertDeletePlan], list[tuple[str, str]]]:
        allowed = {c for c in ACCOUNT_COLUMNS if c in target_cols and c != "id"}
        updates: list[RevertUpdatePlan] = []
        deletes: list[RevertDeletePlan] = []
        pending: list[tuple[str, str]] = []
        for rid_raw, action, pre_image in raw_rows:
            rid = str(rid_raw)
            if str(action or "insert") == "update":
                pre, reason = self._decode_pre(rid, pre_image)
                if pre is None:
                    self._pending(rid, reason, pending)
                    continue
                extra = set(pre) - allowed - {"id"}
                if extra:
                    self._pending(rid, "pre_image_unknown_columns", pending)
                    continue
                cols = tuple(c for c in ACCOUNT_COLUMNS if c in allowed and c in pre)
                if not cols:
                    self._pending(rid, "pre_image_empty", pending)
                    continue
                raw_values = {c: pre[c] for c in cols}
                try:
                    raw_values = protect_mirror_row(self.domain, rid, raw_values)
                except EncryptionKeyUnavailable:
                    self._pending(rid, "encryption_unavailable", pending)
                    continue
                except Exception as exc:
                    log.warning(
                        f"account_mirror revert domain={self.domain} skipped id={rid} "
                        f"reason=pre_image_protect_failed error={type(exc).__name__}"
                    )
                    self._pending(rid, "pre_image_protect_failed", pending)
                    continue
                updates.append(RevertUpdatePlan(rid, cols, tuple(raw_values[c] for c in cols)))
            else:
                deletes.append(RevertDeletePlan(rid))
        return updates, deletes, pending

    def _existing_ids(self, cur, ids: set[str], ph: str) -> set[str]:
        return {
            str(row[0])
            for row in select_by_ids(cur, self.account_table, "id", ids, ph)
        }

    def _write_updates(self, cur, ph: str, updates: list[RevertUpdatePlan],
                       existing: set[str]) -> tuple[
                           list[RevertUpdatePlan], list[tuple[str, str]]]:
        grouped: dict[tuple[str, ...], list[RevertUpdatePlan]] = {}
        pending: list[tuple[str, str]] = []
        for plan in updates:
            if plan.rid not in existing:
                self._pending(plan.rid, "restore_write_failed:row_not_found", pending)
                continue
            grouped.setdefault(plan.cols, []).append(plan)
        ok: list[RevertUpdatePlan] = []
        for cols, items in grouped.items():
            sets = ",".join(f"{c}={ph}" for c in cols)
            sql = f"UPDATE {self.account_table} SET {sets} WHERE id={ph}"
            batch_ok, batch_failed = self.batch_write(
                cur, sql=sql, items=items,
                params_for=lambda rec: list(rec.values) + [rec.rid],
                failure_reason="restore_write_failed",
            )
            ok.extend(batch_ok)
            for item in batch_failed:
                reason = str(item.get("reason") or "restore_write_failed")
                self._pending(item["id"], reason, pending)
        return ok, pending

    def _write_deletes(self, cur, ph: str, deletes: list[RevertDeletePlan],
                       existing: set[str]) -> tuple[
                           list[RevertDeletePlan], list[tuple[str, str]]]:
        sql = f"DELETE FROM {self.account_table} WHERE id={ph}"
        present: list[RevertDeletePlan] = []
        pending: list[tuple[str, str]] = []
        for rec in deletes:
            if rec.rid not in existing:
                self._pending(rec.rid, "delete_write_failed:row_not_found", pending)
                continue
            present.append(rec)
        batch_ok, batch_failed = self.batch_write(
            cur, sql=sql, items=present,
            params_for=lambda rec: (rec.rid,),
            failure_reason="delete_write_failed",
        )
        for item in batch_failed:
            reason = str(item.get("reason") or "delete_write_failed")
            self._pending(item["id"], reason, pending)
        return list(batch_ok), pending

    def _revert_impl(self, target_db, *, dry_run: bool) -> dict:
        ph = ph_for(target_db)
        cur = target_db.cursor()
        try:
            restored = 0
            deleted = 0
            skipped = 0
            wrote = False
            target_cols: list[str] | None = None
            for raw_rows in self.ledger.iter_revert_rows(cur, dry_run=dry_run, ph=ph):
                if target_cols is None:
                    target_cols = columns_of(cur, self.account_table)
                updates, deletes, pending = self._plan(raw_rows, target_cols)
                if dry_run:
                    restored += len(updates)
                    deleted += len(deletes)
                    skipped += len(pending)
                    continue
                needed = {rec.rid for rec in updates} | {rec.rid for rec in deletes}
                existing = self._existing_ids(cur, needed, ph)
                update_ok, update_pending = self._write_updates(cur, ph, updates, existing)
                delete_ok, delete_pending = self._write_deletes(cur, ph, deletes, existing)
                pending.extend(update_pending)
                pending.extend(delete_pending)
                restored += len(update_ok)
                deleted += len(delete_ok)
                skipped += len(pending)
                success_ids = [rec.rid for rec in update_ok] + [rec.rid for rec in delete_ok]
                self.ledger.finalize_revert(cur, ph, success_ids, pending)
                if success_ids or pending:
                    wrote = True
            if not dry_run and wrote:
                target_db.commit()
            status = "dry_run" if dry_run else ("degraded" if skipped else "ok")
            return {
                "status": status,
                "reverted": restored + deleted,
                "deleted": deleted,
                "restored": restored,
                "skipped": skipped,
                "pending_compensation": skipped,
            }
        finally:
            cur.close()

    def _log(self, out: dict) -> None:
        status = out.get("status") or "error"
        log.info(
            f"account_mirror revert domain={self.domain} status={status} "
            f"reverted={out.get('reverted', 0)} restored={out.get('restored', 0)} "
            f"deleted={out.get('deleted', 0)} skipped={out.get('skipped', 0)}"
        )
        if status in ("degraded", "error"):
            log.warning(
                f"account_mirror revert pending domain={self.domain} status={status} "
                f"skipped={out.get('skipped', 0)} pending={out.get('pending_compensation', 0)}"
            )

    def revert_mirrored_accounts(self, target_db, *, dry_run: bool = False,
                                 emit_observability: bool = True) -> dict:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span(
            "account_mirror.revert", {"domain": self.domain, "dry_run": bool(dry_run)}
        ), feature_profile(
            {"feature": "account_mirror", "operation": "revert", "domain": self.domain}
        ):
            try:
                out = self._revert_impl(target_db, dry_run=dry_run)
            except Exception as exc:
                safe_rollback(target_db)
                out = {
                    "status": "error",
                    "reverted": 0, "deleted": 0, "restored": 0, "skipped": 0,
                    "pending_compensation": 0,
                    "detail": format_error_detail(exc),
                }
            self._log(out)
            if emit_observability:
                from src.kernel import account_mirror_metrics
                account_mirror_metrics.record_operation(
                    self.domain, "revert", out.get("status") or "error",
                    reverted=out.get("reverted", 0), skipped=out.get("skipped", 0),
                    failed=out.get("skipped", 0),
                )
            return out