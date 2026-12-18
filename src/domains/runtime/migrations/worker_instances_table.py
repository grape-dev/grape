"""Worker instance lease table (migration 202612160002, Issue #6759).

One row per registering Worker process, keyed by credential uid + instance key, carrying the
device name, host, working directory, pid and a lease that register/heartbeat refresh.
The credential is referenced by its stable ``credential_uid`` (not the transient row id).
The register route reads it to tell an operator when several live Workers share one
credential and overwrite each other's identity.

New tables must go through ``register_migration``: the frozen legacy track
``_NEW_TABLES`` is not executed on databases already carrying the legacy-stamp, so a
table added only there never appears and the guard would fail open. ``CREATE TABLE IF
NOT EXISTS`` keeps the migration idempotent for both fresh and upgraded databases.
"""
from __future__ import annotations

_TABLE = "grape_t_worker_instances"

# device_name/host_name 是短标识，用 VARCHAR(255) 而非 TEXT：MySQL 8.0.13 之前 TEXT
# 不接受字面量 DEFAULT，且本仓实测 `TEXT NOT NULL DEFAULT ''` 在 8.0.46 上落地成
# `text NOT NULL DEFAULT NULL`（strict 下省略该列的 INSERT 报 1364），同一份 DDL 在
# SQLite 与 MySQL 上默认值语义不一致。workdir 是任意长路径，保持 TEXT 并去掉 DEFAULT：
# record_instance 两条写入路径都显式赋值，不依赖列默认值。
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
