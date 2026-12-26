from __future__ import annotations

from src.kernel.policy_metrics import POLICY_METRIC_KEYS

_TABLE = "grape_t_node_metrics"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    credential_id INTEGER NOT NULL,\n"
    "    metric_key    VARCHAR(64) NOT NULL,\n"
    "    metric_value  BIGINT NOT NULL DEFAULT 0,\n"
    "    updated_at    VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    PRIMARY KEY (credential_id, metric_key)\n"
    ")"
)

__all__ = ["POLICY_METRIC_KEYS", "MIGRATION", "ensure_node_metrics_table",
           "verify_node_metrics_table"]


def ensure_node_metrics_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        db.commit()
    log.info(f"202612210001: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_node_metrics_table() -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    if not ds._table_present(c, _TABLE):
        raise RuntimeError(
            f"202612210001 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202612210001 post_check 通过：{_TABLE} 在位")


MIGRATION = {
    "version": "202612210001",
    "name": "node-metrics-table",
    "kind": "safe",
    "fn": ensure_node_metrics_table,
    "domains": ("runtime",),
    "post_check": verify_node_metrics_table,
}
