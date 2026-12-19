"""死表退役（DROP）——**不注册启动迁移，需人工确认后执行**。

为什么单独一件：
- ``user_accounts``（D32 之后零读零写，凭据权威是 ``user_credentials`` +
  ``external_identities``）与 ``repo_platform_tokens``（全仓无任何代码引用）都是死表。
  但它们的存量里还躺着明文 PAT / token（实测 user_accounts 26 个值、
  repo_platform_tokens 5 个值）。
- 死表不该再被"写"（任何 UPDATE 都是给死物做手术，语义错误）。正确形态是整表退役：
  先备份，再 DROP。
- DROP 属破坏性 DDL，不进启动迁移自动执行——由管理台/人工在维护窗口跑本函数。

执行前必须：``mysqldump`` 备份该表到受控目录（含凭据，按敏感件管理）。
执行后：``202612190002`` 的 ``missing`` 清单里会自然少掉这些目标；``grape_t_schema_migrations``
不再有任何代码引用它们。

用法（人工）::

    python -c "from src.domains.runtime.migrations.dead_table_retirement import \\
        drop_dead_tables; print(drop_dead_tables(dry_run=True))"
"""
from __future__ import annotations

DEAD_TABLES = ("user_accounts", "repo_platform_tokens")


def _is_missing_schema_error(e: Exception) -> bool:
    """仅把明确的「表不存在」识别为缺失；权限/连接错误必须上抛或记录。"""
    code = e.args[0] if getattr(e, "args", None) else None
    if code in (1054, 1146):
        return True
    text = str(code if code is not None else e).lower()
    return "no such table" in text or "doesn't exist" in text


def drop_dead_tables(dry_run: bool = True) -> dict:
    """DROP 已退役死表。``dry_run=True`` 只报告存在性与行数，不执行 DDL。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    report = {"dry_run": bool(dry_run), "tables": {}, "dropped": [], "error": ""}
    with db_lock:
        c = db.cursor()
        for table in DEAD_TABLES:
            try:
                row = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                rows = int((row or (0,))[0] or 0)
                report["tables"][table] = rows
            except Exception as e:
                if not _is_missing_schema_error(e):
                    raise
                report["tables"][table] = None  # 不存在（或本库非归属）
                continue
            if dry_run:
                continue
            try:
                c.execute(f"DROP TABLE {table}")
                report["dropped"].append(table)
            except Exception as e:  # noqa: BLE001 - 视图/权限不足：记录，不阻断其它表
                report["error"] += f"{table}: {type(e).__name__}; "
        if report["dropped"]:
            db.commit()
    log.warning(
        f"死表退役（dry_run={dry_run}）：tables={report['tables']} "
        f"dropped={report['dropped']} error={report['error'] or '-'}"
    )
    return report