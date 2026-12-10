from __future__ import annotations

from src.kernel.issue_ident import SYNTHETIC_CARD_STAGE

TABLE = "issue"
SYNTHETIC_STAGE = SYNTHETIC_CARD_STAGE
BACKFILL_WHERE = "issue_number='0' AND (stage IS NULL OR TRIM(stage)='' OR stage <> 'synthetic/pr')"


def backfill_synthetic_stage(conn=None) -> None:
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET stage=? WHERE {BACKFILL_WHERE}", (SYNTHETIC_STAGE,))
        conn.commit()


def verify_synthetic_stage(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {BACKFILL_WHERE}")
        row = c.fetchone()
    remaining = int((row or [0])[0] or 0)
    if remaining:
        raise RuntimeError(
            f"202611260006 post_check 未收敛：{TABLE} 仍有 {remaining} 行 0 号非 synthetic/pr"
            "（不盖章，下次启动重试）")
    log.info("202611260006 post_check 通过：合成卡 stage 已回填 synthetic/pr")


MIGRATION = {
    "version": "202611260006",
    "name": "issue4354-synthetic-stage-backfill",
    "kind": "safe",
    "fn": backfill_synthetic_stage,
    "domains": ("runtime",),
    "post_check": verify_synthetic_stage,
}
