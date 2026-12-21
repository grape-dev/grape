"""obs_llm_usage broker 计量列（llm-broker 契约 §7 v1，2026-12-06）。

数据面 meter 上报的网络事实列：引擎行（source=hermes 等）这些列为 NULL，
broker 行（source=llm_broker）填充。加列幂等，owner=insight。

非 owner 库（runtime/mgmt 侧 obs_llm_usage 是跨库视图或表缺失）→ 抛
_NonOwnerObject 不盖章，由 insight 库本迁移收敛（broadcast_enabled_column
同款守卫模式，202611280008 先例）。
"""
from src.kernel.config import log

TABLE = "obs_llm_usage"

# 迁移注册号（db_setup 登记 + post_check 报错共用，杜绝两处手抄漂移）
MIGRATION_VERSION = "202612160010"
COLUMNS = (
    ("domain", "VARCHAR(128) DEFAULT ''"),      # 实际转发上游域（broker 行专有）
    ("status", "INTEGER DEFAULT NULL"),          # 上游状态码
    ("upstream_ms", "INTEGER DEFAULT NULL"),    # 上游首字节耗时
    ("stream_bytes", "INTEGER DEFAULT NULL"),   # 流字节数
    ("client_aborted", "INTEGER DEFAULT NULL"), # 客户端中断（0/1）
)


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），broker 计量列由 insight 库补齐")


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns
    return set(table_columns(c, TABLE))


def add_obs_llm_usage_broker_columns(conn=None) -> None:
    """幂等补列（失败即抛，不盖章——下次启动重试）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            # raise_on_guard=True：域归属守卫命中即抛，防「守卫跳过 → fn 正常返回
            # → 盖章 → 列永不创建」的静默失效（202611280008 同款教训）。
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)


def verify_obs_llm_usage_broker_columns() -> None:
    """后置校验：列齐全才盖章（缺列抛错，不盖章，下次启动重试）。"""
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"obs_llm_usage broker 计量列就位：{[col for col, _ in COLUMNS]}")


# 注册登记（db_setup 用 register_migration(**MIGRATION) 展开注册，drop_same_domain_links
# 同款形态）：版本号单一来源在本模块的 MIGRATION_VERSION，api 层引导器只做接线。
MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "llm-broker-usage-meter-columns",
    "kind": "safe",
    "domains": ("insight",),
    "fn": add_obs_llm_usage_broker_columns,
    "post_check": verify_obs_llm_usage_broker_columns,
}

