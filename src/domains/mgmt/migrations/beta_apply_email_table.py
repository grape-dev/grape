from __future__ import annotations

from src.domains.mgmt.schema_ddl import _BETA_APPLY_EMAIL_DDL

TABLE = "grape_t_beta_apply_email"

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

ADDED_COLUMNS = (
    ("status_reason", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("email_cipher", "TEXT NOT NULL DEFAULT ''"),
    ("email_hash", "VARCHAR(64) NOT NULL DEFAULT ''"),
)

DROPPED_COLUMNS = ("email",)


def ensure_beta_apply_email_table() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 mgmt，非本域跳过建表")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    from src.kernel.mysql_compat import get_db_backend

    _mysql = get_db_backend() == "mysql"
    with db_lock:
        c = db.cursor()
        c.execute(_BETA_APPLY_EMAIL_DDL)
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
            except Exception as exc:
                log.warning(f"202611280001 补列跳过 {col}: {exc}")
        for col in DROPPED_COLUMNS:
            if col.lower() not in present:
                continue
            try:
                c.execute(f"ALTER TABLE {TABLE} DROP COLUMN {col}")
                log.info(f"202611280001 {TABLE} 丢弃明文列 {col}")
            except Exception as exc:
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
            except Exception as exc:
                log.warning(f"202611280001 建索引跳过 {name}: {exc}")
        db.commit()
    log.info(f"202611280001 {TABLE} 已在 owner 域（mgmt）就位")


def verify_beta_apply_email_table() -> None:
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
    leaked = [col for col in DROPPED_COLUMNS if col in present]
    if leaked:
        raise RuntimeError(
            f"{TABLE} 明文列 {leaked} 仍在（后置校验失败；不盖章，下次启动重试）")
