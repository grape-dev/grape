from __future__ import annotations

from typing import Any, Iterator

from src.domains.contracts.account_mirror_sql import (
    InsertPlan,
    UpdatePlan,
    execute_many,
    is_missing_table,
    select_by_ids,
    utc_now,
)
from src.kernel.account_mirror_fields import bound_revert_reason, format_error_detail
from src.kernel.bulk_read import SQL_IN_TERMS

REVERT_PENDING = "pending_compensation"
REVERT_REVERTED = "reverted"


class LedgerRepository:
    def __init__(self, *, domain: str, ledger_table: str):
        self.domain = domain
        self.ledger_table = ledger_table

    def state(self, cur, ids=None, ph: str = "%s") -> dict[str, dict[str, str]]:
        if ids is None:
            cur.execute(
                f"SELECT id, action, pre_image, reverted_at, revert_status, revert_error "
                f"FROM {self.ledger_table}"
            )
            raw_rows = cur.fetchall()
        else:
            raw_rows = select_by_ids(
                cur, self.ledger_table,
                "id, action, pre_image, reverted_at, revert_status, revert_error",
                ids, ph,
            )
        out: dict[str, dict[str, str]] = {}
        for row in raw_rows:
            rid = str(row[0])
            out[rid] = {
                "action": str(row[1] or "insert"),
                "pre_image": row[2] or "",
                "reverted_at": str(row[3] or ""),
                "revert_status": str(row[4] or ""),
                "revert_error": str(row[5] or ""),
            }
        return out

    def write_apply(self, cur, ph: str, updates: list[UpdatePlan],
                    inserts: list[InsertPlan], now: str) -> None:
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
            execute_many(
                cur,
                f"UPDATE {self.ledger_table} SET mirrored_at={ph} WHERE id={ph}",
                touch,
            )
        if update_rows:
            execute_many(
                cur,
                f"UPDATE {self.ledger_table} SET action={ph}, pre_image={ph}, "
                f"mirrored_at={ph}, reverted_at='', revert_status='', revert_error='' "
                f"WHERE id={ph}",
                update_rows,
            )
        if insert_rows:
            execute_many(
                cur,
                f"INSERT INTO {self.ledger_table} "
                "(id, action, pre_image, mirrored_at, reverted_at, revert_status, revert_error) "
                f"VALUES ({ph},{ph},{ph},{ph},'', '', '')",
                insert_rows,
            )

    def iter_revert_rows(self, cur, *, dry_run: bool, ph: str = "?") -> Iterator[list[tuple]]:
        last_id = ""
        page_size = int(SQL_IN_TERMS)
        while True:
            try:
                cur.execute(
                    f"SELECT id, action, pre_image FROM {self.ledger_table} "
                    f"WHERE COALESCE(reverted_at,'')='' AND id>{ph} "
                    f"ORDER BY id ASC LIMIT {page_size}",
                    (last_id,),
                )
                batch = list(cur.fetchall())
            except Exception as exc:
                if dry_run and is_missing_table(exc):
                    return
                raise
            if not batch:
                return
            yield batch
            if len(batch) < page_size:
                return
            last_id = str(batch[-1][0])

    def finalize_revert(self, cur, ph: str, success_ids: list[str],
                        pending: list[tuple[str, str]]) -> None:
        now = utc_now()
        if success_ids:
            execute_many(
                cur,
                f"UPDATE {self.ledger_table} SET reverted_at={ph}, "
                f"revert_status={ph}, revert_error='' WHERE id={ph}",
                [(now, REVERT_REVERTED, rid) for rid in success_ids],
            )
        if pending:
            execute_many(
                cur,
                f"UPDATE {self.ledger_table} SET revert_status={ph}, revert_error={ph} "
                f"WHERE id={ph}",
                [(REVERT_PENDING, bound_revert_reason(reason), rid)
                 for rid, reason in pending],
            )

    def status(self, cur, ph: str, base: dict) -> dict:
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
            if is_missing_table(exc):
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


def reveal_email(domain: str, account_id: str, stored_email: Any) -> Any:
    from src.kernel.account_mirror_fields import reveal_mirrored_email
    return reveal_mirrored_email(domain, account_id, stored_email)