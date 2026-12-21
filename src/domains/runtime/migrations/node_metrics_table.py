"""Dedicated node-metric table for worker prompt-policy counters (migration 202612210001).

Worker 进程最小依赖不含 prometheus_client，也没有 /metrics 端点；policy_metrics 的
累计量通过 ``/api/runtime/heartbeat`` 上报。指标属于观测数据，不写进
``runtime_credentials``（凭据/身份/会话表），单独建通用键值表：

- ``grape_t_node_metrics``：``(credential_id, metric_key)`` 唯一，存累计量 + 更新时间。

心跳侧按 ``credential_id`` 对每个 metric_key upsert；insight scrape 时 join
``runtime_credentials`` 取 device_name/name/last_seen_at，并按 host 导出
``grape_node_policy_*`` 节点序列。以后新增节点指标只需新增 metric_key，不再给
凭据表加列。
"""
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

#: 当前 worker 上报的 prompt policy metric keys（后续可扩展，无需改表结构）。
#: 单一清单来自 src.kernel.policy_metrics.POLICY_METRIC_KEYS，此处保留名称兼容既有引用。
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
