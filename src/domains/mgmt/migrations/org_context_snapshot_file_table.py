"""组织上下文快照正文表（迁移 202612160006，Issue #6570）。

背景：``grape_t_org_context_snapshot`` 只存 manifest，正文落在建快照实例的本地
``WORKSPACE_DIR/context-snapshots/`` 下。downstream 在其它实例按 manifest 读取时，
本地无文件即被静默跳过，组织硬规则（``org-context/rules.md``）整条链路无感降级。

正文随快照落库后，读侧 DB 优先、本地兜底，manifest 每条要么返回正文要么显式
``missing``。表归 mgmt 域（``configs/table_ownership.json`` 登记 owner=mgmt），
连接走 ``db_pair("mgmt")``；单库拓扑下与 ``session_manager.db`` 同一连接。
"""
from __future__ import annotations

TABLE = "grape_t_org_context_snapshot_file"

#: 与 ``src/domains/mgmt/schema_ddl.py::_ORG_CONTEXT_SNAPSHOT_FILE_DDL`` 逐字一致。
REQUIRED_COLUMNS = (
    "snapshot_id", "rel", "section", "size", "hash", "content", "created_at",
)


def _ddl() -> str:
    from src.domains.mgmt.schema_ddl import _ORG_CONTEXT_SNAPSHOT_FILE_DDL

    return _ORG_CONTEXT_SNAPSHOT_FILE_DDL


def ensure_org_context_snapshot_file_table() -> None:
    """建表（幂等）；失败抛出由迁移执行器不盖章重试。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(_ddl())
        db.commit()
    log.info(f"202612160006: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_org_context_snapshot_file_table() -> None:
    """post_check：表在场且关键列齐备才盖章。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    missing = set(REQUIRED_COLUMNS) - cols
    if missing:
        raise RuntimeError(
            f"202612160006 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612160006 post_check 通过：{TABLE} 在位")
