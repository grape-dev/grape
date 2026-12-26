from __future__ import annotations

_TABLE = "grape_t_worker_instances"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    credential_uid   VARCHAR(36) NOT NULL,\n"
    "    instance_key     VARCHAR(64) NOT NULL,\n"
    "    device_name      VARCHAR(255) NOT NULL DEFAULT '',\n"
    "    host_name        VARCHAR(255) NOT NULL DEFAULT '',\n"
    "    workdir          TEXT NOT NULL,\n"
    "    pid              INTEGER NOT NULL DEFAULT 0,\n"
    "    first_seen_at    VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    last_seen_at     VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    lease_expires_at INTEGER NOT NULL DEFAULT 0,\n"
    "    PRIMARY KEY (credential_uid, instance_key)\n"
    ")"
)


def _ensure_worker_instances_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        db.commit()
    log.info(f"202612160002: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_worker_instances_table() -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    if not ds._table_present(c, _TABLE):
        raise RuntimeError(
            f"202612160002 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202612160002 post_check 通过：{_TABLE} 在位")


MIGRATION = {
    "version": "202612160002",
    "name": "issue6759-worker-instances-table",
    "kind": "safe",
    "fn": _ensure_worker_instances_table,
    "domains": ("runtime",),
    "post_check": _verify_worker_instances_table,
}
