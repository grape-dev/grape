"""task_messages.tool_call_id 补列（登记式迁移 202611260004，Issue #3819）。

背景
----
Issue #3819 把 `tool_finish` 事件由 str 改为 dict（text/tool/tool_call_id），并在
`task_log_stream._to_payload` 透传 `tool_call_id`，但只覆盖了**实时 SSE fanout**：
页面刷新/断线重连的补发、跨 master DB 尾随、`GET /messages` 回源都走
`list_task_messages`，而 `task_messages` 表没有该列 → 前端拿不到 id，无法按 id
把 `tool_use` 与 `tool_finish` join 起来。

契约收敛（PR 审查 Required 1 选择方案①）：`task_messages` 增 `tool_call_id` 列，
`_normalize_message` / `list_task_messages` / `list_task_messages_recent` 全链路透传，
持久化回源与实时 fanout 口径一致。前端按可选字段处理（旧行空串）。

为什么必须走登记式迁移
----------------------
新装库由 `src/domains/runtime/schema_ddl.py::_TASK_MESSAGES_DDL` 直接带列；存量库
启动只跑 `register_migration`（legacy 轨道已盖 stamp 202610300001，整段不执行）。
因此补列必须登记，否则运行代码 SELECT 该列会 1054。

失败语义：补列失败向上抛（不盖章、下次启动重试）；`post_check` 断言列存在才盖章。
非 owner 域（mgmt/insight 只看到跨库视图）抛 `_NonOwnerObject`，执行器跳过且不盖章，
等 runtime owner 库补列后视图自然收敛。

幂等：`_ensure_column` 先探列，可重复执行；`VARCHAR(128) DEFAULT ''` 在 MySQL 侧可
走 INSTANT 补列（不触发 COPY 重建），SQLite 侧只是 ADD COLUMN。
"""
from __future__ import annotations

TABLE = "task_messages"
COLUMN = "tool_call_id"
COLUMN_DDL = "VARCHAR(128) DEFAULT ''"  # 与 schema_ddl._TASK_MESSAGES_DDL 逐字一致

MIGRATION_VERSION = "202611260004"
MIGRATION_NAME = "issue3819-task-messages-tool-call-id"


def _db_setup():
    """延迟取 db_setup（避免启动期循环导入：db_setup 在文件末尾才 import 本模块）。"""
    from src.api import db_setup

    return db_setup


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 是跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    ds = _db_setup()
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），"
            f"tool_call_id 列由 runtime 库补齐")


def add_task_messages_tool_call_id(conn=None) -> None:
    """幂等补 task_messages.tool_call_id（存量库首跑/重跑都安全）。"""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    ds = _db_setup()
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        conn.commit()


def verify_task_messages_tool_call_id(conn=None) -> None:
    """后置校验：列存在才盖章；缺失即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    if COLUMN not in _columns_of(c):
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {COLUMN}"
            f"（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE}.{COLUMN} 已存在")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": add_task_messages_tool_call_id,
    "domains": ("runtime",),
    "post_check": verify_task_messages_tool_call_id,
}