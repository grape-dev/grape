"""runtime_credentials 设备生命周期 advisory 列（迁移 202612270005）。

Issue #7160：长期静默设备需要独立于凭据吊销状态的生命周期标记，供 gap 探测收敛
僵尸 `runtime_silent` 告警：

- `device_state`: active / offline_pending / retired（advisory，不参与派发存活判定）
- `device_state_at`: 状态最近变更时间

幂等：`_ensure_column` 先探列，可重复执行；存量行默认 `active` 与空时间。
"""

TABLE = "runtime_credentials"
COLUMNS = (
    ("device_state", "VARCHAR(24) DEFAULT 'active'"),
    ("device_state_at", "VARCHAR(64) DEFAULT ''"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），device_state 列由 runtime 库补齐")


def add_runtime_credentials_device_state(conn=None) -> None:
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


def verify_runtime_credentials_device_state(conn=None) -> None:
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612270005 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612270005",
    "name": "issue7160-runtime-credentials-device-state",
    "kind": "safe",
    "fn": add_runtime_credentials_device_state,
    "domains": ("runtime",),
    "post_check": verify_runtime_credentials_device_state,
}
