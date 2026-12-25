import os

from src.kernel.session_manager import db
from src.kernel.config import log

_MANAGED_REPOS_LEGACY_COLUMNS = (
    ("bot_github_token", "TEXT DEFAULT ''"),
    ("gitcode_webhook_token", "TEXT DEFAULT ''"),
    ("is_admin", "INTEGER DEFAULT 0"),
    ("bot_gitcode_token", "TEXT DEFAULT ''"),
    ("bot_username", "TEXT DEFAULT ''"),
    ("host_user_id", "INTEGER DEFAULT 0"),
    ("webhook_secret", "TEXT DEFAULT ''"),
    ("bot_token_status", "TEXT DEFAULT ''"),
    ("host_vcs_username", "TEXT DEFAULT ''"),
    ("webhook_url", "TEXT DEFAULT ''"),
)


def _add_column_if_missing(table: str, col: str, ddl: str) -> None:
    try:
        from src.kernel.session_manager import _is_mysql_backend as _is_mysql
        if _is_mysql():
            try:
                db.execute("SET SESSION lock_wait_timeout=5")
            except Exception:
                pass
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    except Exception as _e:
        if "1205" in str(_e):
            raise


def add_legacy_columns() -> None:
    from src.kernel import table_ownership as _own_tbl

    plans = (
        ("managed_repos", _MANAGED_REPOS_LEGACY_COLUMNS),
        ("login_whitelist", (("github_username", "TEXT DEFAULT ''"),)),
    )
    for table, cols in plans:
        if _own_tbl.should_skip(table):
            log.info(f"[DDL_SKIP] `{table}` 补列: owner={_own_tbl.owner_of(table)}，非本域进程跳过")
            continue
        for col, ddl in cols:
            try:
                _add_column_if_missing(table, col, ddl)
            except Exception:
                log.warning(f"{table} 补列跳过（等 metadata lock 超时），下次启动重试")
                break


def cleanup_orphan_credentials() -> None:
    try:
        from src.kernel.mysql_compat import get_db_backend
        is_mysql = get_db_backend() == "mysql"
        while True:
            if is_mysql:
                db.execute("""
                    DELETE FROM user_credentials WHERE user_id IN (
                        SELECT user_id FROM (
                            SELECT uc.user_id FROM user_credentials uc
                            LEFT JOIN grape_accounts ga ON uc.user_id = ga.id
                            WHERE ga.id IS NULL
                            LIMIT 100
                        ) AS __to_delete
                    )
                """)
            else:
                db.execute("""
                    DELETE FROM user_credentials WHERE user_id NOT IN (SELECT id FROM grape_accounts)
                """)
            db.commit()
            if not is_mysql:
                break
            remaining = db.execute("""
                SELECT COUNT(*) FROM user_credentials uc
                LEFT JOIN grape_accounts ga ON uc.user_id = ga.id
                WHERE ga.id IS NULL
            """).fetchone()[0]
            if remaining == 0:
                break
        db.commit()
    except Exception:
        pass


def run() -> None:
    add_legacy_columns()
    cleanup_orphan_credentials()
