from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from src.kernel.account_mirror_fields import (
    ACCOUNT_COLUMNS,
    MAX_REPORTED_ERRORS,
    bound_revert_reason,
    decode_pre_image,
    encode_pre_image,
    format_error_detail,
    protect_mirror_row,
    reveal_mirrored_email,
)
from src.kernel.config import log
from src.kernel.crypto import EncryptionKeyUnavailable
from src.kernel.db_health import is_sqlite_conn

REVERT_PENDING = "pending_compensation"
REVERT_REVERTED = "reverted"
_BATCH_SAVEPOINT = "account_mirror_batch"


def _ph(db) -> str:
    return "?" if is_sqlite_conn(db) else "%s"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _columns(cur, table: str) -> list[str]:
    cur.execute(f"SELECT * FROM {table} LIMIT 1")
    return [str(d[0]) for d in (getattr(cur, "description", None) or [])]


def _is_missing_table(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg or "doesn't exist" in msg or "1146" in msg


def _executemany(cur, sql: str, rows: list) -> None:
    if hasattr(cur, "executemany"):
        cur.executemany(sql, rows)
    else:
        for params in rows:
            cur.execute(sql, params)


def _safe_rollback(db) -> None:
    try:
        db.rollback()
    except Exception as exc:
        log.warning(f"account_mirror rollback failed error={type(exc).__name__}")


def _append_errors(out: dict, extra: list[dict]) -> None:
    if not extra:
        return
    errors = out.setdefault("errors", [])
    room = MAX_REPORTED_ERRORS - len(errors)
    if room > 0:
        errors.extend(list(extra)[:room])


@dataclass
class _UpdatePlan:
    rid: str
    values: dict
    cols: tuple[str, ...]
    prev: dict | None
    active_prev: bool
    pre_text: str


@dataclass
class _InsertPlan:
    rid: str
    values: dict
    cols: tuple[str, ...]
    prev: dict | None


@dataclass
class _RevertUpdatePlan:
    rid: str
    cols: tuple[str, ...]
    values: tuple


@dataclass
class _RevertDeletePlan:
    rid: str


class AccountMirrorCore:
    def __init__(self, *, domain: str, account_table: str, ledger_table: str):
        self.domain = domain
        self.account_table = account_table
        self.ledger_table = ledger_table

    def _ledger_state(self, cur) -> dict[str, dict[str, str]]:
        cur.execute(
            f"SELECT id, action, pre_image, reverted_at, revert_status, revert_error "
            f"FROM {self.ledger_table}"
        )
        out: dict[str, dict[str, str]] = {}
        for row in cur.fetchall():
            rid = str(row[0])
            out[rid] = {
                "action": str(row[1] or "insert"),
                "pre_image": row[2] or "",
                "reverted_at": str(row[3] or ""),
                "revert_status": str(row[4] or ""),
                "revert_error": str(row[5] or ""),
            }
        return out

    def _load_target_rows(self, cur) -> tuple[list[str], dict[str, dict]]:
        target_cols = _columns(cur, self.account_table)
        cur.execute(f"SELECT * FROM {self.account_table}")
        rows: dict[str, dict] = {}
        for raw in cur.fetchall():
            row = dict(zip(target_cols, raw))
            rid = str(row.get("id") or "")
            if rid:
                rows[rid] = row
        return target_cols, rows

    def _init_apply_out(self, dry_run: bool, read_count: int, pre_skipped: int,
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

    def _plan_apply_rows(self, rows: list[dict], target_cols: list[str],
                         tgt_rows: dict[str, dict], ledger: dict) -> tuple[
                             list[_UpdatePlan], list[_InsertPlan], list[dict]]:
        updates: list[_UpdatePlan] = []
        inserts: list[_InsertPlan] = []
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
                updates.append(_UpdatePlan(rid, values, cols, prev, active_prev, pre_text))
            else:
                cols = tuple(
                    c for c in ACCOUNT_COLUMNS if c in target_col_set and c in values
                )
                inserts.append(_InsertPlan(rid, values, cols, prev))
        return updates, inserts, failed

    def _batch_with_fallback(self, cur, *, sql: str, items: list, params_for,
                             failure_reason: str) -> tuple[list, list[dict]]:
        if not items:
            return [], []
        try:
            cur.execute(f"SAVEPOINT {_BATCH_SAVEPOINT}")
            _executemany(cur, sql, [params_for(item) for item in items])
            cur.execute(f"RELEASE SAVEPOINT {_BATCH_SAVEPOINT}")
            return list(items), []
        except Exception as batch_exc:
            log.warning(
                f"account_mirror batch fallback domain={self.domain} "
                f"reason={failure_reason} error={type(batch_exc).__name__}"
            )
            try:
                cur.execute(f"ROLLBACK TO SAVEPOINT {_BATCH_SAVEPOINT}")
                cur.execute(f"RELEASE SAVEPOINT {_BATCH_SAVEPOINT}")
            except Exception as rb_exc:
                raise batch_exc from rb_exc
            ok: list = []
            failed: list[dict] = []
            for item in items:
                try:
                    cur.execute(sql, params_for(item))
                    ok.append(item)
                except Exception as row_exc:
                    log.warning(
                        f"account_mirror row write failed domain={self.domain} "
                        f"id={item.rid} reason={failure_reason} "
                        f"error={type(row_exc).__name__}"
                    )
                    failed.append({
                        "id": item.rid,
                        "reason": f"{failure_reason}:{type(row_exc).__name__}",
                    })
            return ok, failed

    def _write_update_batches(self, cur, ph: str, updates: list[_UpdatePlan]) -> tuple[
            list[_UpdatePlan], list[dict]]:
        grouped: dict[tuple[str, ...], list[_UpdatePlan]] = {}
        ok: list[_UpdatePlan] = []
        failed: list[dict] = []
        for plan in updates:
            if not plan.cols:
                ok.append(plan)
                continue
            grouped.setdefault(plan.cols, []).append(plan)
        for cols, items in grouped.items():
            sets = ",".join(f"{c}={ph}" for c in cols)
            sql = f"UPDATE {self.account_table} SET {sets} WHERE id={ph}"
            batch_ok, batch_failed = self._batch_with_fallback(
                cur, sql=sql, items=items,
                params_for=lambda rec: [rec.values.get(c) for c in rec.cols] + [rec.rid],
                failure_reason="update_write_failed",
            )
            ok.extend(batch_ok)
            failed.extend(batch_failed)
        return ok, failed

    def _write_insert_batches(self, cur, ph: str, inserts: list[_InsertPlan]) -> tuple[
            list[_InsertPlan], list[dict]]:
        grouped: dict[tuple[str, ...], list[_InsertPlan]] = {}
        for plan in inserts:
            grouped.setdefault(plan.cols, []).append(plan)
        ok: list[_InsertPlan] = []
        failed: list[dict] = []
        for cols, items in grouped.items():
            sql = (
                f"INSERT INTO {self.account_table} ({','.join(cols)}) "
                f"VALUES ({','.join(ph for _ in cols)})"
            )
            batch_ok, batch_failed = self._batch_with_fallback(
                cur, sql=sql, items=items,
                params_for=lambda rec: [rec.values.get(c) for c in rec.cols],
                failure_reason="insert_write_failed",
            )
            ok.extend(batch_ok)
            failed.extend(batch_failed)
        return ok, failed

    def _write_apply_ledger(self, cur, ph: str,
                            updates: list[_UpdatePlan],
                            inserts: list[_InsertPlan], now: str) -> None:
        touch: list[tuple] = []
        update_rows: list[tuple] = []
        insert_rows: list[tuple] = []
        for rec in updates:
            if rec.active_prev:
                touch.append((now, rec.rid))
            elif rec.prev is not None:
                update_rows.append(("update", rec.pre_text, now, rec.rid))
            else:
                insert_rows.append((rec.rid, "update", rec.pre_text, now))
        for rec in inserts:
            if rec.prev is not None:
                update_rows.append(("insert", "", now, rec.rid))
            else:
                insert_rows.append((rec.rid, "insert", "", now))
        if touch:
            _executemany(
                cur,
                f"UPDATE {self.ledger_table} SET mirrored_at={ph} WHERE id={ph}",
                touch,
            )
        if update_rows:
            _executemany(
                cur,
                f"UPDATE {self.ledger_table} SET action={ph}, pre_image={ph}, "
                f"mirrored_at={ph}, reverted_at='', revert_status='', revert_error='' "
                f"WHERE id={ph}",
                update_rows,
            )
        if insert_rows:
            _executemany(
                cur,
                f"INSERT INTO {self.ledger_table} "
                "(id, action, pre_image, mirrored_at, reverted_at, revert_status, revert_error) "
                f"VALUES ({ph},{ph},{ph},{ph},'', '', '')",
                insert_rows,
            )

    def _apply_rows_impl(self, prepared_rows: list[dict], target_db, *, dry_run: bool,
                         read_count: int, pre_skipped: int,
                         pre_errors: list[dict] | None) -> dict:
        rows = list(prepared_rows or [])
        out = self._init_apply_out(dry_run, read_count, pre_skipped, pre_errors)
        status = "dry_run" if dry_run else ("degraded" if pre_skipped else "ok")
        ph = _ph(target_db)
        cur = target_db.cursor()
        try:
            target_cols = _columns(cur, self.account_table)
            if "id" not in target_cols:
                out["status"] = "error"
                out["detail"] = f"{self.account_table}.id not readable"
                return out
            if dry_run:
                self._apply_dry_run(cur, rows, out)
                return out
            ledger = self._ledger_state(cur)
            target_cols, tgt_rows = self._load_target_rows(cur)
            now = _utc_now()
            updates, inserts, planning_failed = self._plan_apply_rows(
                rows, target_cols, tgt_rows, ledger
            )
            update_ok, update_failed = self._write_update_batches(cur, ph, updates)
            insert_ok, insert_failed = self._write_insert_batches(cur, ph, inserts)
            self._write_apply_ledger(cur, ph, update_ok, insert_ok, now)
            target_db.commit()
            out["updated"] = len(update_ok)
            out["inserted"] = len(insert_ok)
            all_failed = planning_failed + update_failed + insert_failed
            out["skipped"] += len(all_failed)
            out["failed"] += len(all_failed)
            _append_errors(out, all_failed)
            out["status"] = "degraded" if (planning_failed or all_failed or pre_skipped) else status
        except Exception as exc:
            _safe_rollback(target_db)
            out["status"] = "error"
            out["detail"] = format_error_detail(exc)
        finally:
            cur.close()
        return out

    def _log_apply(self, out: dict) -> None:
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
            self._log_apply(out)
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

    def _load_revert_rows(self, cur, *, dry_run: bool) -> list[tuple]:
        try:
            cur.execute(
                f"SELECT id, action, pre_image FROM {self.ledger_table} "
                "WHERE COALESCE(reverted_at,'')=''"
            )
            return list(cur.fetchall())
        except Exception as exc:
            if dry_run and _is_missing_table(exc):
                return []
            raise

    def _decode_pre_for_revert(self, rid: str, pre_image: Any) -> tuple[dict | None, str]:
        if pre_image is None or str(pre_image).strip() == "":
            return None, "pre_image_missing"
        try:
            pre = decode_pre_image(self.domain, rid, pre_image)
        except EncryptionKeyUnavailable:
            return None, "encryption_unavailable"
        if not pre:
            return None, "pre_image_corrupt"
        return pre, ""

    def _pending_revert(self, rid: str, reason: str, pending: list[tuple[str, str]]) -> None:
        bounded = bound_revert_reason(reason)
        pending.append((rid, bounded))
        log.warning(
            f"account_mirror revert domain={self.domain} pending id={rid} reason={bounded}"
        )

    def _plan_revert_rows(self, raw_rows: list[tuple], target_cols: list[str]) -> tuple[
            list[_RevertUpdatePlan], list[_RevertDeletePlan], list[tuple[str, str]]]:
        allowed = {c for c in ACCOUNT_COLUMNS if c in target_cols and c != "id"}
        updates: list[_RevertUpdatePlan] = []
        deletes: list[_RevertDeletePlan] = []
        pending: list[tuple[str, str]] = []
        for rid_raw, action, pre_image in raw_rows:
            rid = str(rid_raw)
            if str(action or "insert") == "update":
                pre, reason = self._decode_pre_for_revert(rid, pre_image)
                if pre is None:
                    self._pending_revert(rid, reason, pending)
                    continue
                extra = set(pre) - allowed - {"id"}
                if extra:
                    self._pending_revert(rid, "pre_image_unknown_columns", pending)
                    continue
                cols = tuple(c for c in ACCOUNT_COLUMNS if c in allowed and c in pre)
                if not cols:
                    self._pending_revert(rid, "pre_image_empty", pending)
                    continue
                updates.append(_RevertUpdatePlan(rid, cols, tuple(pre[c] for c in cols)))
            else:
                deletes.append(_RevertDeletePlan(rid))
        return updates, deletes, pending

    def _write_revert_updates(self, cur, ph: str,
                              updates: list[_RevertUpdatePlan]) -> tuple[
                                  list[_RevertUpdatePlan], list[tuple[str, str]]]:
        grouped: dict[tuple[str, ...], list[_RevertUpdatePlan]] = {}
        for plan in updates:
            grouped.setdefault(plan.cols, []).append(plan)
        ok: list[_RevertUpdatePlan] = []
        pending: list[tuple[str, str]] = []
        for cols, items in grouped.items():
            sets = ",".join(f"{c}={ph}" for c in cols)
            sql = f"UPDATE {self.account_table} SET {sets} WHERE id={ph}"
            batch_ok, batch_failed = self._batch_with_fallback(
                cur, sql=sql, items=items,
                params_for=lambda rec: list(rec.values) + [rec.rid],
                failure_reason="restore_write_failed",
            )
            ok.extend(batch_ok)
            for item in batch_failed:
                reason = str(item.get("reason") or "restore_write_failed")
                self._pending_revert(item["id"], reason, pending)
        return ok, pending

    def _write_revert_deletes(self, cur, ph: str,
                              deletes: list[_RevertDeletePlan]) -> tuple[
                                  list[_RevertDeletePlan], list[tuple[str, str]]]:
        sql = f"DELETE FROM {self.account_table} WHERE id={ph}"
        batch_ok, batch_failed = self._batch_with_fallback(
            cur, sql=sql, items=deletes,
            params_for=lambda rec: (rec.rid,),
            failure_reason="delete_write_failed",
        )
        pending: list[tuple[str, str]] = []
        for item in batch_failed:
            reason = str(item.get("reason") or "delete_write_failed")
            self._pending_revert(item["id"], reason, pending)
        return list(batch_ok), pending

    def _finalize_revert_ledger(self, cur, ph: str, success_ids: list[str],
                                pending: list[tuple[str, str]]) -> None:
        now = _utc_now()
        if success_ids:
            _executemany(
                cur,
                f"UPDATE {self.ledger_table} SET reverted_at={ph}, "
                f"revert_status={ph}, revert_error='' WHERE id={ph}",
                [(now, REVERT_REVERTED, rid) for rid in success_ids],
            )
        if pending:
            _executemany(
                cur,
                f"UPDATE {self.ledger_table} SET revert_status={ph}, revert_error={ph} "
                f"WHERE id={ph}",
                [(REVERT_PENDING, bound_revert_reason(reason), rid)
                 for rid, reason in pending],
            )

    def _revert_impl(self, target_db, *, dry_run: bool) -> dict:
        ph = _ph(target_db)
        cur = target_db.cursor()
        try:
            raw_rows = self._load_revert_rows(cur, dry_run=dry_run)
            target_cols = _columns(cur, self.account_table) if raw_rows else []
            updates, deletes, pending = self._plan_revert_rows(raw_rows, target_cols)
            if dry_run:
                restored = len(updates)
                deleted = len(deletes)
                update_ok: list[_RevertUpdatePlan] = list(updates)
                delete_ok: list[_RevertDeletePlan] = list(deletes)
            else:
                update_ok, update_pending = self._write_revert_updates(cur, ph, updates)
                delete_ok, delete_pending = self._write_revert_deletes(cur, ph, deletes)
                pending.extend(update_pending)
                pending.extend(delete_pending)
                restored = len(update_ok)
                deleted = len(delete_ok)
                success_ids = [rec.rid for rec in update_ok] + [rec.rid for rec in delete_ok]
                self._finalize_revert_ledger(cur, ph, success_ids, pending)
                if success_ids or pending:
                    target_db.commit()
            skipped = len(pending)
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

    def _log_revert(self, out: dict) -> None:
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
                _safe_rollback(target_db)
                out = {
                    "status": "error",
                    "reverted": 0, "deleted": 0, "restored": 0, "skipped": 0,
                    "pending_compensation": 0,
                    "detail": format_error_detail(exc),
                }
            self._log_revert(out)
            if emit_observability:
                from src.kernel import account_mirror_metrics
                account_mirror_metrics.record_operation(
                    self.domain, "revert", out.get("status") or "error",
                    reverted=out.get("reverted", 0), skipped=out.get("skipped", 0),
                    failed=out.get("skipped", 0),
                )
            return out

    def _ledger_status(self, cur, ph: str, base: dict) -> dict:
        try:
            cur.execute(f"SELECT COUNT(*) FROM {self.ledger_table}")
            ledger_rows = int((cur.fetchone() or [0])[0] or 0)
            cur.execute(
                f"SELECT COUNT(*) FROM {self.ledger_table} WHERE revert_status={ph}",
                (REVERT_PENDING,),
            )
            pending = int((cur.fetchone() or [0])[0] or 0)
            return {"ok": True, "ledger_rows": ledger_rows, "pending": pending,
                    "ledger_status": "present"}
        except Exception as exc:
            if _is_missing_table(exc):
                return {"ok": True, "ledger_rows": 0, "pending": 0,
                        "ledger_status": "missing",
                        "detail": "ledger table missing"}
            return {
                **base,
                "status": "unknown",
                "ledger_rows": 0,
                "pending_compensation": 0,
                "ledger_status": "unreadable",
                "detail": f"ledger query failed: {format_error_detail(exc)}",
            }

    def _status_impl(self, source_ids, target_db) -> dict:
        ids = {str(x) for x in (source_ids or [])}
        ph = _ph(target_db)
        try:
            cur = target_db.cursor()
            try:
                cur.execute(f"SELECT id FROM {self.account_table}")
                target_ids = {str(r[0]) for r in cur.fetchall()}
                missing = sorted(ids - target_ids)
                base = {
                    "source_rows": len(ids),
                    "target_rows": len(target_ids),
                    "missing": len(missing),
                }
                ledger = self._ledger_status(cur, ph, base)
            finally:
                cur.close()
        except Exception as exc:
            return {"status": "unknown", "detail": format_error_detail(exc)}
        if ledger.get("status") == "unknown":
            return ledger
        pending = int(ledger.get("pending") or 0)
        missing_count = len(missing)
        status = "ok" if missing_count == 0 and pending == 0 \
            and ledger.get("ledger_status") == "present" else "degraded"
        out = {
            "status": status,
            "source_rows": len(ids),
            "target_rows": len(target_ids),
            "missing": missing_count,
            "ledger_rows": int(ledger.get("ledger_rows") or 0),
            "pending_compensation": pending,
        }
        if ledger.get("ledger_status") == "missing":
            out["ledger_status"] = "missing"
            out["detail"] = ledger.get("detail", "ledger table missing")
        return out

    def _log_status(self, out: dict) -> None:
        status = out.get("status") or "unknown"
        log.info(
            f"account_mirror status domain={self.domain} status={status} "
            f"source_rows={out.get('source_rows', 0)} target_rows={out.get('target_rows', 0)} "
            f"missing={out.get('missing', 0)} ledger_rows={out.get('ledger_rows', 0)} "
            f"pending={out.get('pending_compensation', 0)}"
        )
        if status in ("degraded", "unknown"):
            log.warning(
                f"account_mirror status degraded domain={self.domain} status={status} "
                f"detail={out.get('detail', '')}"
            )

    def mirror_status(self, source_ids, target_db, *,
                      emit_observability: bool = True) -> dict:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span("account_mirror.status", {"domain": self.domain}), feature_profile(
            {"feature": "account_mirror", "operation": "status", "domain": self.domain}
        ):
            out = self._status_impl(source_ids, target_db)
            self._log_status(out)
            if emit_observability:
                from src.kernel import account_mirror_metrics
                account_mirror_metrics.record_operation(
                    self.domain, "status", out.get("status") or "unknown",
                    read=out.get("source_rows", 0),
                    skipped=out.get("missing", 0),
                    failed=out.get("missing", 0),
                )
            return out

    def read_mirrored_account_email(self, account_id: str, stored_email: Any) -> Any:
        return reveal_mirrored_email(self.domain, account_id, stored_email)