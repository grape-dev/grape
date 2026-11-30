"""agent_runtimes 模型对齐状态三列（迁移 202611270006，Issue #4526 B 档）。

背景：worker 自升级把「模型名与网关 /v1/models 对齐」做成整机硬门——任一
`custom_providers[*].model` 过期即中止安装，worker 永久停版（实测 3 天 69 次重试）。
修复后安装期只 WARN，真正防护移到「该引擎接活」：worker 注册期对 hermes/opencode
各自校验并上报结论，服务端落本迁移新增的三列，平台可查询：

- `model_alignment`：`ok|misaligned|unreachable|skipped`（空闲=空串未上报）；
- `model_alignment_reason`：差异文案（配置 vs 可用列表 / 跳过原因 / 连续失败次数）；
- `model_checked_at`：最近一次检查时间（UTC ISO）。

`misaligned` 由 `engine.model_alignment.apply_registration_state` 把**该引擎**置
`healthy=0`，同机其它引擎与整机代码升级不受影响（服务端 engine_select 只挑 healthy）。

归属：agent_runtimes 归 runtime（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 引导器做。新装库由
schema_ddl._AGENT_RUNTIMES_DDL 直接带列，本迁移只服务存量库。

失败语义（Issue #4526 复审 Required，对齐 202611260007 / 202611240007 口径）：
- 非 owner 库（表缺失 / 跨库只读视图）→ `_NonOwnerObject`，执行器跳过**不盖章**，
  由 runtime 库收敛后下次启动重试；
- 属主域守卫命中（`_ensure_column` 的 `_owned_skip`）→ `raise_on_guard=True` 显式抛错，
  **不允许**「静默跳过 + 照样盖章」（2026-11-18 category_dict 事故形态）；
- `post_check` 同样先过 owner/基表守卫，再用 `ddl_safety.table_columns` 探列（双后端），
  缺列抛错不盖章。

版本号：基线 weekly-13-zj 尖端已占用 202611270001/003/004/005（005 =
feedback-issue-dedupe-quota，合入 PR #2420 时与基线撞号后改号），
`grep -oE 'version="[0-9]{12}"' src/api/db_setup.py | sort -u | tail -1` 核对，
本迁移取下一个空闲号 202611270006——同号会被台账判「已执行」而永久跳过 DDL。
"""
from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (
    ("model_alignment", "VARCHAR(32) DEFAULT ''"),
    ("model_alignment_reason", "VARCHAR(255) DEFAULT ''"),
    ("model_checked_at", "VARCHAR(64) DEFAULT ''"),
)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA（MySQL 下 PRAGMA 不成立）。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），模型对齐三列由 runtime 库补齐")


def add_model_alignment_columns(conn=None) -> None:
    """幂等补列（VARCHAR 带 DEFAULT '' 可走 INSTANT；失败即抛，不盖章）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            # raise_on_guard=True：域归属守卫命中即抛，避免「守卫跳过 → fn 正常返回
            # → 迁移盖章 → 列永不创建也不再重试」的静默失效。
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_model_alignment_columns(conn=None) -> None:
    """后置校验：三列在位才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.domains.runtime.engine import model_alignment as ma
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    # post_check 也须拦截守卫命中：否则 fn 被跳过时 post_check 若只看列存在，
    # 在「表不在本库」的拓扑里会取到跨库视图列而误判通过。
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202611270006 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    ma.verify_alignment_columns(conn)
