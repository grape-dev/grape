"""待认领归属台账（迁移 202612160001，Issue #6125）。

要解决的问题
------------
`_get_user_id_by_gitcode` 的两跳解析（身份域 external_identities → unified_user_mapping
provider 列）全 miss 时只打一行 WARNING 就返回 None，调用方把 `issue.user_id` 永久写成 0：
「我的需求」个人看板按 user_id 过滤出现空洞，且 `scope=user` 引擎派发拿到 user_id=0 无法认领。
生产 1 小时 12 条 miss（普通用户 + 7 个 `gcw_*` 机器人账号 + 机器人自身）。

本迁移只建台账，不改任何既有表：

`grape_t_user_attribution_pending`
  (provider, platform_login, repo_key) → 累计 miss 次数 / 首末次时间 / 认领人 / 回填量
  - miss 时 UPSERT 累计（唯一键），不是每来一条事件插一行；
  - 该登录名后续解析成功（登录绑定平台账号、或身份域补行）时按行回填历史归属，
    写回类函数见 `src/domains/mgmt/user/attribution_pending.py`；
  - `repo_key` 进主键：同一登录名在不同仓的 miss 分别回填，回填 SQL 才能按仓收敛。

设计口径（与 Spec 决策表一致）：
- **不建占位账号**：外部登录名不可信，凭空建号会污染 grape_accounts / 身份域；
- **不引入 NULL**：`issue.user_id` 的 0 语义（`mine` 查询 `user_id=? OR user_id=0`）保持不变，
  台账是并行记录，不做破坏性迁移；
- **首末次时间用库内 `datetime('now')`**：与既有台账表同口径（VARCHAR + 可移植方言）。

归属：本表归 mgmt（configs/table_ownership.json）。非 owner 域只经 mgmt public 原语访问。

隐私口径（架构守卫 C1：明文登录名与明文认领人）
- 本表是**内部定位索引**，不是用户资料存储：不对外暴露接口、不参与任何页面展示，
  读写只发生在归属解析与回填两条内部路径。
- `platform_login` 必须明文：它是认领/回填的主键前缀，加密后无法按登录名定位，
  回填能力即失效。同一登录名在 `external_identities` / `grape_user_mapping` 等存量
  表本就明文存放，本表没有引入新的敏感面，只是把「曾经 miss 过的键」留存下来。
- `claimed_user_id` 是平台内部整数用户 id，不是登录凭据/口令/令牌，明文即可定位。
- 保留期：行只增不删，清理窗口与触发条件见 `docs/issue-6125/privacy.md`（待运维按
  生产积压规模定，写入 `<undecided>`，不在此拍数）。

失败语义：DDL 失败一律抛出（执行器约定「抛错=不盖章，下次启动重试」）；post_check 断言表
在位才盖章。幂等：CREATE TABLE IF NOT EXISTS，存量库重跑安全。
"""
from __future__ import annotations

TABLE = "grape_t_user_attribution_pending"

#: 台账 DDL（SQLite 方言书写，MySQL 侧由 mysql_compat 翻译）。
#: 主键顺序 (provider, platform_login, repo_key) 是有意的：
#: - 认领 / 回填按 (provider, platform_login) 前缀扫描，直接走主键前缀；
#: - UPSERT 的冲突目标就是这组列。
#: VARCHAR 而非 TEXT：MySQL 主键不接受 TEXT 列。
PENDING_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    provider         VARCHAR(32)  NOT NULL DEFAULT '',
    platform_login   VARCHAR(191) NOT NULL,
    repo_key         VARCHAR(191) NOT NULL DEFAULT '',
    miss_count       INTEGER      NOT NULL DEFAULT 1,
    first_seen_at    VARCHAR(64)  NOT NULL DEFAULT '',
    last_seen_at     VARCHAR(64)  NOT NULL DEFAULT '',
    claimed_user_id  VARCHAR(64)  NOT NULL DEFAULT '',
    claimed_at       VARCHAR(64)  NOT NULL DEFAULT '',
    backfilled_count INTEGER      NOT NULL DEFAULT 0,
    updated_at       VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (provider, platform_login, repo_key)
)
"""


def ensure_user_attribution_pending(conn=None) -> None:
    """幂等补建待认领台账表（仅 owner 库；重跑安全）。

    新表在迁移前 ``relation_kind`` 为 None（不是「缺所有者」）：只有营销拓扑里本库看到
    同名**视图**才代表「非 owner 域」—— 此时不建基表（视图不能当台账写）。
    """
    from src.api import db_setup as ds
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if relation_kind(c, TABLE) == "view":
            raise ds._NonOwnerObject(
                f"{TABLE} 在本库是跨域视图（非 owner 域），台账口径由 mgmt 库收敛")
        c.execute(PENDING_DDL)
        conn.commit()


def verify_user_attribution_pending(conn=None) -> None:
    """后置校验：台账表在位才盖章（缺表不盖章，下次启动重试）。"""
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    if relation_kind(c, TABLE) is None:
        raise RuntimeError(
            f"202612160001 post_check 未收敛：{TABLE} 不存在（不盖章，下次启动重试）")
    log.info(f"202612160001 post_check 通过：{TABLE} 在位")


def ensure_user_attribution_pending_thin() -> None:
    """注册给 `register_migration(fn=...)` 的零参薄函数（执行器约定 fn 无参）。"""
    ensure_user_attribution_pending()


def verify_user_attribution_pending_thin() -> None:
    """注册给 `register_migration(post_check=...)` 的零参薄函数。"""
    verify_user_attribution_pending()


MIGRATION = {
    "version": "202612160001",
    "name": "user-attribution-pending-ledger",
    "kind": "safe",
    "fn": ensure_user_attribution_pending_thin,
    "domains": ("mgmt",),
    "post_check": verify_user_attribution_pending_thin,
}
