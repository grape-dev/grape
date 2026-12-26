from __future__ import annotations

_TABLE = "grape_t_run_id_registry"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    run_id     VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    task_id    VARCHAR(128) NOT NULL DEFAULT '',\n"
    "    created_at VARCHAR(40) NOT NULL DEFAULT ''\n"
    ")"
)


def _ensure_run_id_registry_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        db.commit()
    log.info(f"202611280004: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_run_id_registry_table() -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    if not ds._table_present(c, _TABLE):
        raise RuntimeError(
            f"202611280004 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202611280004 post_check 通过：{_TABLE} 在位")

