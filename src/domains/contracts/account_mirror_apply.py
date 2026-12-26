from __future__ import annotations

from typing import Any

from src.domains.contracts.account_mirror_ledger import LedgerRepository
from src.domains.contracts.account_mirror_sql import (
    InsertPlan,
    UpdatePlan,
    append_errors,
    batch_with_fallback,
    columns_of,
    execute_many,
    ph_for,
    safe_rollback,
    utc_now,
)
from src.kernel.account_mirror_fields import (
    ACCOUNT_COLUMNS,
    MAX_REPORTED_ERRORS,
    encode_pre_image,
    format_error_detail,
    protect_mirror_row,
)
from src.kernel.config import log


class ApplyService:
    def __init__(self, *, domain: str, account_table: str,
                 ledger: LedgerRepository, batch_write):
        self.domain = domain
        self.account_table = account_table
        self.ledger = ledger
        self.batch_write = batch_write

    def _load_target_rows(self, cur) -> tuple[list[str], dict[str, dict]]:
        target_cols = columns_of(cur, self.account_table)
        cur.execute(f"SELECT * FROM {self.account_table}")
        rows: dict[str, dict] = {}
        for raw in cur.fetchall():
            row = dict(zip(target_cols, raw))
            rid = str(row.get("id") or "")
            if rid:
                rows[rid] = row
        return target_cols, rows

    def _init_out(self, dry_run: bool, read_count: int, pre_skipped: int,
                  pre_errors: list[dict] | None) -> dict:
        out = {
            "read": int(read_count),
            "inserted": 0,
            "updated": 0,
            "skipped": int(pre_skipped or 0),
            "failed": int(pre_skipped or 0),
            "dry_run": bool(dry_run),
        }
        if pre_errors:
            out["errors"] = list(pre_errors)[:MAX_REPORTED_ERRORS]
        return out

    def _apply_dry_run(self, cur, rows: list[dict], out: dict) -> None:
        cur.execute(f"SELECT id FROM {self.account_table}")
        existing = {str(r[0]) for r in cur.fetchall()}
        for values in rows:
            rid = str((values or {}).get("id") or "")
            if not rid:
                continue
            if rid in existing:
                out["updated"] += 1
            else:
                out["inserted"] += 1
        out["status"] = "dry_run"

    def _plan_rows(self, rows: list[dict], target_cols: list[str],
                   tgt_rows: dict[str, dict], ledger: dict) -> tuple[
                       list[UpdatePlan], list[InsertPlan], list[dict]]:
        updates: list[UpdatePlan] = []
        inserts: list[InsertPlan] = []
        failed: list[dict] = []
        target_col_set = {c for c in target_cols}
        for raw_values in rows:
            values = dict(raw_values or {})
            rid = str(values.get("id") or "")
            if not rid:
                continue
            prev = ledger.get(rid)
            if rid in tgt_rows:
                cols = tuple(
                    c for c in ACCOUNT_COLUMNS
                    if c in target_col_set and c in values and c != "id"
                )
                active_prev = bool(prev and not str(prev.get("reverted_at") or "").strip())
                pre_text = ""
                if not active_prev:
                    pre_raw = {c: tgt_rows[rid].get(c) for c in cols}
                    try:
                        pre_text = encode_pre_image(self.domain, rid, pre_raw)
                    except Exception as exc:
                        log.warning(
                            f"account_mirror apply domain={self.domain} skipped id={rid} "
                            f"reason=pre_image_protect_failed error={type(exc).__name__}"
                        )
                        failed.append({"id": rid, "reason": "pre_image_protect_failed"})
                        continue
                updates.append(UpdatePlan(rid, values, cols, prev, active_prev, pre_text))
            else:
                cols = tuple(
                    c for c in ACCOUNT_COLUMNS if c in target_col_set and c in values
                )
                inserts.append(InsertPlan(rid, values, cols, prev))
        return updates, inserts, failed

    def _write_update_batches(self, cur, ph: str, updates: list[UpdatePlan]) -> tuple[
            list[UpdatePlan], list[dict]]:
        grouped: dict[tuple[str, ...], list[UpdatePlan]] = {}
        ok: list[UpdatePlan] = []
        failed: list[dict] = []
        for plan in updates:
            if not plan.cols:
                ok.append(plan)
                continue
            grouped.setdefault(plan.cols, []).append(plan)
        for cols, items in grouped.items():
            sets = ",".join(f"{c}={ph}" for c in cols)
            sql = f"UPDATE {self.account_table} SET {sets} WHERE id={ph}"
            batch_ok, batch_failed = self.batch_write(
                cur, sql=sql, items=items,
                params_for=lambda rec: [rec.values.get(c) for c in rec.cols] + [rec.rid],
                failure_reason="update_write_failed",
            )
            ok.extend(batch_ok)
            failed.extend(batch_failed)
        return ok, failed

    def _write_insert_batches(self, cur, ph: str, inserts: list[InsertPlan]) -> tuple[
            list[InsertPlan], list[dict]]:
        grouped: dict[tuple[str, ...], list[InsertPlan]] = {}
        for plan in inserts:
            grouped.setdefault(plan.cols, []).append(plan)
        ok: list[InsertPlan] = []
        failed: list[dict] = []
        for cols, items in grouped.items():
            sql = (
                f"INSERT INTO {self.account_table} ({','.join(cols)}) "
                f"VALUES ({','.join(ph for _ in cols)})"
            )
            batch_ok, batch_failed = self.batch_write(
                cur, sql=sql, items=items,
                params_for=lambda rec: [rec.values.get(c) for c in rec.cols],
                failure_reason="insert_write_failed",
            )
            ok.extend(batch_ok)
            failed.extend(batch_failed)
        return ok, failed

    def _apply_rows_impl(self, prepared_rows: list[dict], target_db, *, dry_run: bool,
                         read_count: int, pre_skipped: int,
                         pre_errors: list[dict] | None) -> dict:
        rows = list(prepared_rows or [])
        out = self._init_out(dry_run, read_count, pre_skipped, pre_errors)
        status = "dry_run" if dry_run else ("degraded" if pre_skipped else "ok")
        ph = ph_for(target_db)
        cur = target_db.cursor()
        try:
            target_cols = columns_of(cur, self.account_table)
            if "id" not in target_cols:
                out["status"] = "error"
                out["detail"] = f"{self.account_table}.id not readable"
                return out
            if dry_run:
                self._apply_dry_run(cur, rows, out)
                return out
            ledger_state = self.ledger.state(cur)
            target_cols, tgt_rows = self._load_target_rows(cur)
            now = utc_now()
            updates, inserts, planning_failed = self._plan_rows(
                rows, target_cols, tgt_rows, ledger_state
            )
            update_ok, update_failed = self._write_update_batches(cur, ph, updates)
            insert_ok, insert_failed = self._write_insert_batches(cur, ph, inserts)
            self.ledger.write_apply(cur, ph, update_ok, insert_ok, now)
            target_db.commit()
            out["updated"] = len(update_ok)
            out["inserted"] = len(insert_ok)
            all_failed = planning_failed + update_failed + insert_failed
            out["skipped"] += len(all_failed)
            out["failed"] += len(all_failed)
            append_errors(out, all_failed)
            out["status"] = "degraded" if (planning_failed or all_failed or pre_skipped) else status
        except Exception as exc:
            safe_rollback(target_db)
            out["status"] = "error"
            out["detail"] = format_error_detail(exc)
        finally:
            cur.close()
        return out

    def _log(self, out: dict) -> None:
        status = out.get("status") or "error"
        log.info(
            f"account_mirror apply domain={self.domain} status={status} read={out.get('read', 0)} "
            f"inserted={out.get('inserted', 0)} updated={out.get('updated', 0)} "
            f"skipped={out.get('skipped', 0)} failed={out.get('failed', 0)}"
        )
        if status in ("degraded", "error"):
            log.warning(
                f"account_mirror apply degraded domain={self.domain} status={status} "
                f"skipped={out.get('skipped', 0)} detail={out.get('detail', '')}"
            )

    def apply_account_rows(self, prepared_rows: list[dict], target_db, *,
                           dry_run: bool = False, read_count: int | None = None,
                           pre_skipped: int = 0, pre_errors: list[dict] | None = None,
                           emit_observability: bool = True) -> dict:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        read_total = len(prepared_rows or []) if read_count is None else int(read_count)
        with feature_span(
            "account_mirror.apply",
            {"domain": self.domain, "dry_run": bool(dry_run)},
        ), feature_profile(
            {"feature": "account_mirror", "operation": "apply", "domain": self.domain}
        ):
            out = self._apply_rows_impl(
                prepared_rows, target_db, dry_run=dry_run, read_count=read_total,
                pre_skipped=pre_skipped, pre_errors=pre_errors,
            )
            self._log(out)
            if emit_observability:
                from src.kernel import account_mirror_metrics
                account_mirror_metrics.record_operation(
                    self.domain, "apply", out.get("status") or "error",
                    read=out.get("read", 0), inserted=out.get("inserted", 0),
                    updated=out.get("updated", 0), skipped=out.get("skipped", 0),
                    failed=out.get("failed", 0),
                )
            return out

    def _prepare_source_rows(self, source_columns, source_rows, *, dry_run: bool) -> tuple[
            list[dict], int, list[dict]]:
        src_cols = list(source_columns or [])
        rows = list(source_rows or [])
        prepared: list[dict] = []
        pre_skipped = 0
        pre_errors: list[dict] = []
        for raw in rows:
            values = dict(zip(src_cols, raw))
            rid = str(values.get("id") or "")
            if not rid:
                continue
            if dry_run:
                prepared.append({c: values[c] for c in ACCOUNT_COLUMNS if c in values})
                continue
            try:
                prepared.append(protect_mirror_row(self.domain, rid, values))
            except Exception as exc:
                pre_skipped += 1
                pre_errors.append({"id": rid, "reason": "encryption_unavailable"})
                log.warning(
                    f"account_mirror apply domain={self.domain} skipped id={rid} "
                    f"reason=encryption_unavailable error={type(exc).__name__}"
                )
        return prepared, pre_skipped, pre_errors

    def mirror_from_source(self, source_columns, source_rows, target_db, *,
                           dry_run: bool = False,
                           emit_observability: bool = True) -> dict:
        rows = list(source_rows or [])
        prepared, pre_skipped, pre_errors = self._prepare_source_rows(
            source_columns, rows, dry_run=dry_run
        )
        return self.apply_account_rows(
            prepared, target_db, dry_run=dry_run, read_count=len(rows),
            pre_skipped=pre_skipped, pre_errors=pre_errors,
            emit_observability=emit_observability,
        )