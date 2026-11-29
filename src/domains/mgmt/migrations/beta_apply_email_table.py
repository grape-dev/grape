"""建 `grape_t_beta_apply_email`（迁移 202611280001，Issue #4481）。

背景：内测申请通过并建号后，要把申请时验证过的邮箱同步到账号安全邮箱
（`grape_accounts.email`，`email_source='user'`）。Grape 可观测的「申请通过」
信号是白名单放行后的 OAuth 建号/登录，因此需要在申请提交时本地留痕
（provider + accountName → 已验证邮箱），登录时按同一关联键认领。

归属：表归 mgmt（写路径 `src/domains/mgmt/auth/beta_apply_email.py` 同域读写），
`domains=("mgmt",)` 只有 mgmt 角色的进程会跑这条。

版本号：202611280001 —— 原取 202611260012，同步集成分支时该号已被
`issue4362-agent-run-columns` 占用（同号异名会被迁移台账判「已执行」而永久跳过，
DDL 永不执行，见 #3759 取号口径），故改用当日段号；本号在集成分支未被占用。

幂等：`CREATE TABLE IF NOT EXISTS`，存量库重跑零写入；新装库口径由
`schema_ddl._BETA_APPLY_EMAIL_DDL` 保证（两侧逐字一致）。
"""
from __future__ import annotations

from src.domains.mgmt.schema_ddl import _BETA_APPLY_EMAIL_DDL

TABLE = "grape_t_beta_apply_email"

# 索引按后端择一：MySQL 不支持 `CREATE INDEX IF NOT EXISTS`，且 TEXT 列建索引必须带
# 前缀长度（否则 1170 "BLOB/TEXT column used in key specification without a key length"）；
# SQLite 支持 IF NOT EXISTS、但不接受前缀长度（created_at(20) 会被当函数调用）。
# 形如 (索引名, MySQL 列定义, SQLite 列定义)。
INDEXES = (
    ("idx_beta_apply_email_created",
     "(created_at(20))", "(created_at)"),
    ("idx_beta_apply_email_status",
     "(status, created_at(20))", "(status, created_at)"),
)

COLUMNS = (
    "id", "account_type", "account_name_key", "account_name", "email_cipher",
    "email_hash", "email_verified", "status", "status_reason", "ip", "created_at",
    "consumed_at",
)

#: 建表后追加列（Issue #4481 复审：`status_reason` 区分冲突成因，决定记录是否展示）。
#: 形如 (列名, 定义)——幂等补列；已存在的库（本 PR 早期构建）也能对齐。
ADDED_COLUMNS = (
    ("status_reason", "VARCHAR(32) NOT NULL DEFAULT ''"),
    # Issue #4481 复审（C1）：邮箱不再明文落库，改为密文 + 等值哈希两列。
    ("email_cipher", "TEXT NOT NULL DEFAULT ''"),
    ("email_hash", "VARCHAR(64) NOT NULL DEFAULT ''"),
)

#: 建表后废弃列（本 PR 早期构建的库里有明文 `email`）。先补新列再丢旧列，
#: 顺序不能反：反了会先丢数据、后补空列，等于把已验证邮箱全部作废。
#: 丢列失败必须抛出（不吞）：吞掉会「盖章 + 留明文列」，与
#: `register_migration` 自查第 2 条（fn 失败要抛出，不要 try/except 吞掉）相反。
DROPPED_COLUMNS = ("email",)


def ensure_beta_apply_email_table() -> None:
    """在 owner 域（mgmt）库建表 + 索引；幂等。失败抛出（不吞）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 mgmt，非本域跳过建表")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    from src.kernel.mysql_compat import get_db_backend

    _mysql = get_db_backend() == "mysql"
    with db_lock:
        c = db.cursor()
        c.execute(_BETA_APPLY_EMAIL_DDL)
        # 幂等补列：`CREATE TABLE IF NOT EXISTS` 不会给已存在的表加列，早期构建的库
        # 需要显式补；补列是纯增列（不 drop/rename/modify），不属危险 DDL。
        if _mysql:
            c.execute(
                "SELECT COLUMN_NAME FROM information_schema.columns "
                "WHERE table_schema=DATABASE() AND table_name=?", (TABLE,))
            present = {str(row[0]).lower() for row in (c.fetchall() or [])}
        else:
            present = {str(row[1]).lower() for row in (c.execute(
                f"PRAGMA table_info({TABLE})").fetchall() or [])}
        for col, ddl in ADDED_COLUMNS:
            if col.lower() in present:
                continue
            try:
                c.execute(f"ALTER TABLE {TABLE} ADD COLUMN {col} {ddl}")
                log.info(f"202611280001 {TABLE} 补列 {col}")
            except Exception as exc:  # noqa: BLE001 - 并发补列/方言差异不阻断建表
                log.warning(f"202611280001 补列跳过 {col}: {exc}")
        for col in DROPPED_COLUMNS:
            if col.lower() not in present:
                continue
            try:
                c.execute(f"ALTER TABLE {TABLE} DROP COLUMN {col}")
                log.info(f"202611280001 {TABLE} 丢弃明文列 {col}")
            except Exception as exc:
                # 不吞：明文列下线失败必须让迁移失败（不盖章、下次启动重试），
                # 否则存量库停在「密文列在位 + 明文 email 残留」而版本号已盖章，
                # 与 verification.md 声明的「明文已下线」不符（复审条件 2）。
                raise RuntimeError(
                    f"202611280001 {TABLE} 明文列 {col} 下线失败: {exc}") from exc
        for name, mysql_cols, sqlite_cols in INDEXES:
            try:
                if _mysql:
                    c.execute(
                        "SELECT COUNT(*) FROM information_schema.statistics "
                        "WHERE table_schema=DATABASE() AND table_name=? AND index_name=?",
                        (TABLE, name),
                    )
                    if int((c.fetchone() or [0])[0] or 0) == 0:
                        c.execute(f"CREATE INDEX {name} ON {TABLE} {mysql_cols}")
                else:
                    c.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {TABLE} {sqlite_cols}")
            except Exception as exc:  # noqa: BLE001 - 索引名冲突等不影响建表
                log.warning(f"202611280001 建索引跳过 {name}: {exc}")
        db.commit()
    log.info(f"202611280001 {TABLE} 已在 owner 域（mgmt）就位")


def verify_beta_apply_email_table() -> None:
    """后置校验：表与四列在位；缺则 raise 不盖章（下次启动重试）。"""
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA table_info({TABLE})").fetchall() or []
    present = {r[1] for r in rows}
    if not present:
        raise RuntimeError(f"{TABLE} 未建立（后置校验失败；不盖章，下次启动重试）")
    missing = [col for col in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"{TABLE} 缺列 {missing}（后置校验失败；不盖章，下次启动重试）")
    # 明文列必须已消失：只断言新列在位而不锁明文列下线，存量库可能停在
    # 「密文列在位 + 明文 email 残留 + 版本号已盖章」，verification.md 对外
    # 声明的「明文已下线」就是假的（架构守护复审条件 2 的另一侧）。
    leaked = [col for col in DROPPED_COLUMNS if col in present]
    if leaked:
        raise RuntimeError(
            f"{TABLE} 明文列 {leaked} 仍在（后置校验失败；不盖章，下次启动重试）")
