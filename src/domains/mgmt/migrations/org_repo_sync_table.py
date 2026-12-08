"""组织仓库清单枚举同步台账表（迁移 202612070002，Issue #5231）。

背景：组织关联后平台从未枚举该组织的 VCS 命名空间，``grape_t_org_repo_map``
只有「已关联仓库被分析」写入的少数行 —— 用户反馈组织下 247 个仓库不可见。
枚举结果需要有「同步状态/截断/失败原因」的落点，才能在工作台区分
「组织未同步」「组织下无可见仓库」「权限不足」，而不是给一个无原因的空列表。

同型判例（#4088/#785/#995/#4385/#4909）：只把 DDL 加进冻结老轨 ``_NEW_TABLES``
对已盖 legacy-stamp 的存量库无效 → 表永不创建。故注册 safe 迁移，幂等
``CREATE TABLE IF NOT EXISTS``；失败抛出（不盖章、下次启动重试），并带 post_check
（缺列即不盖章）。

表归 mgmt 域（``configs/table_ownership.json`` 登记 owner=mgmt），连接走
``db_pair("mgmt")``；单库拓扑下与 ``session_manager.db`` 同一连接。
"""
from __future__ import annotations

TABLE = "grape_t_org_repo_sync"

#: 与 ``src/domains/mgmt/schema_ddl.py::_ORG_REPO_SYNC_DDL`` 逐字一致（新装库/存量库
#: 口径必须同源；单测 tests/mgmt/test_org_repo_inventory.py 有列定义比对）。
REQUIRED_COLUMNS = (
    "org_id", "provider", "namespace_owner", "status", "reason_code", "reason",
    "fetched", "merged", "created", "pages", "truncated", "synced_at",
    "last_error", "updated_at",
)


def _ddl() -> str:
    from src.domains.mgmt.schema_ddl import _ORG_REPO_SYNC_DDL

    return _ORG_REPO_SYNC_DDL


def ensure_org_repo_sync_table() -> None:
    """建表（幂等）；失败抛出由迁移执行器不盖章重试。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(_ddl())
        db.commit()
    log.info(f"202612070002: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_org_repo_sync_table() -> None:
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
            f"202612070002 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612070002 post_check 通过：{TABLE} 在位")
