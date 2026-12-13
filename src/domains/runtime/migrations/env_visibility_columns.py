"""agent_runtimes 环境可见性探针列（Issue #6562）。

背景：worker 模式下 dsh 按变量名清洗子进程 env，`GRAPE_SESSION_TOKEN` 不可见；
平台自检（`executor._check_auth_env_contract`）只能看到进程 env，看不到子进程。
真正的事实只能由执行侧实测后上报，服务端据此做派发准入。

本迁移补三列（新装库由 schema_ddl._AGENT_RUNTIMES_DDL 直接带列，本迁移只服务存量库）：
- ``env_visibility``：探针结果 JSON（键名清单 + 通道/别名是否生效），不存任何令牌值；
- ``env_probe_verdict``：ok / fail / unknown（**只有显式 fail 才拦派发**，缺省空串=未上报，不拦）；
- ``env_probed_at``：探测时间（UTC ISO）；超过 TTL 视为 unknown。

归属：agent_runtimes 归 runtime 域（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 引导器做（字面量登记）。
失败语义对齐 202611280008：非 owner 库（表缺失/跨库只读视图）→ `_NonOwnerObject` 跳过不盖章；
属主域守卫命中 → 显式抛错；post_check 探列齐全才盖章。

版本号 202612120001：本分支基线已占末号 202612090003，按 #3759 口径顺延取当日序号 001。
"""
from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (
    ("env_visibility", "TEXT DEFAULT ''"),
    ("env_probe_verdict", "VARCHAR(16) DEFAULT ''"),
    ("env_probed_at", "VARCHAR(64) DEFAULT ''"),
)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），env_visibility 由 runtime 库补齐")


def add_env_visibility_columns(conn=None) -> None:
    """幂等补三列（存量库首跑/重跑都安全；失败即抛，不盖章）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_env_visibility_columns(conn=None) -> None:
    """后置校验：三列齐全才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612120001 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612120001",
    "name": "issue6562-env-visibility-columns",
    "kind": "safe",
    "fn": add_env_visibility_columns,
    "domains": ("runtime",),
    "post_check": verify_env_visibility_columns,
}
