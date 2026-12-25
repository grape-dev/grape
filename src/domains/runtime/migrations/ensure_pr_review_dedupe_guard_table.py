from __future__ import annotations

_TABLE = "grape_t_pr_review_dedupe_guard"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    repo_key    TEXT NOT NULL,\n"
    "    dedupe_hash VARCHAR(64) NOT NULL,\n"
    "    dedupe_key  TEXT NOT NULL DEFAULT '',\n"
    "    claim_token VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    created_at  TEXT NOT NULL DEFAULT (datetime('now')),\n"
    "    PRIMARY KEY (repo_key, dedupe_hash)\n"
    ")"
)


def _ensure_pr_review_dedupe_guard_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        db.commit()
    log.info(f"202611260014: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_pr_review_dedupe_guard_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?",
              (_TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"202611260014 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202611260014 post_check 通过：{_TABLE} 在位")


MIGRATION = {
    "version": "202611260014",
    "name": "ensure-pr-review-dedupe-guard-table",
    "kind": "safe",
    "fn": _ensure_pr_review_dedupe_guard_table,
    "domains": ("runtime",),
    "post_check": _verify_pr_review_dedupe_guard_table,
}
