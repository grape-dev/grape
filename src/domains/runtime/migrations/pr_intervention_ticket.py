from __future__ import annotations

from typing import Any

VERSION = "202612160005"
TABLE = "grape_t_pr_intervention_ticket"


def create_pr_intervention_ticket_table(conn: Any = None) -> None:
    from src.domains.runtime.schema_ddl import _PR_INTERVENTION_TICKET_DDL
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        target.cursor().execute(_PR_INTERVENTION_TICKET_DDL)
        target.commit()


def verify_pr_intervention_ticket_table(conn: Any = None) -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    c = target.cursor()
    if not ds._table_present(c, TABLE):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛，缺表: {TABLE}（不盖章，下次启动重试）")
    log.info(f"{VERSION} post_check 通过：PR 介入建单票据表在位")


MIGRATION = {
    "version": VERSION,
    "name": "pr-intervention-ticket-table",
    "kind": "safe",
    "fn": create_pr_intervention_ticket_table,
    "domains": ("runtime",),
    "post_check": verify_pr_intervention_ticket_table,
}
