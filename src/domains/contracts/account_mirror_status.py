from __future__ import annotations

from typing import Any

from src.domains.contracts.account_mirror_ledger import LedgerRepository, reveal_email
from src.domains.contracts.account_mirror_sql import ph_for, select_by_ids
from src.kernel.account_mirror_fields import format_error_detail
from src.kernel.config import log


class StatusService:
    def __init__(self, *, domain: str, account_table: str, ledger: LedgerRepository):
        self.domain = domain
        self.account_table = account_table
        self.ledger = ledger

    def _status_impl(self, source_ids, target_db) -> dict:
        ids = {str(x) for x in (source_ids or [])}
        ph = ph_for(target_db)
        try:
            cur = target_db.cursor()
            try:
                cur.execute(f"SELECT COUNT(*) FROM {self.account_table}")
                target_rows = int((cur.fetchone() or [0])[0] or 0)
                present = {
                    str(r[0])
                    for r in select_by_ids(cur, self.account_table, "id", ids, ph)
                }
                missing = sorted(ids - present)
                base = {
                    "source_rows": len(ids),
                    "target_rows": target_rows,
                    "missing": len(missing),
                }
                ledger = self.ledger.status(cur, ph, base)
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
            "target_rows": target_rows,
            "missing": missing_count,
            "ledger_rows": int(ledger.get("ledger_rows") or 0),
            "pending_compensation": pending,
        }
        if ledger.get("ledger_status") == "missing":
            out["ledger_status"] = "missing"
            out["detail"] = ledger.get("detail", "ledger table missing")
        return out

    def _log(self, out: dict) -> None:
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
            self._log(out)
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
        return reveal_email(self.domain, account_id, stored_email)