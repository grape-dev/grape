from __future__ import annotations

_TABLE = "distributed_locks"


def _ensure_distributed_locks_table() -> None:
    from src.domains.runtime.schema_ddl import _DISTRIBUTED_LOCKS_DDL
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DISTRIBUTED_LOCKS_DDL)
        db.commit()
    log.info(f"202612250003: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_distributed_locks_table() -> None:
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        kind = relation_kind(db.cursor(), _TABLE)
    if kind is None:
        raise RuntimeError(f"202612250003 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202612250003 post_check 通过：{_TABLE} 在位 ({kind})")


MIGRATION = {
    "version": "202612250003",
    "name": "ensure-distributed-locks-table",
    "kind": "safe",
    "fn": _ensure_distributed_locks_table,
    "domains": ("runtime",),
    "post_check": _verify_distributed_locks_table,
}
