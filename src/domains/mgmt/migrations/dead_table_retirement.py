"""mgmt 域死表退役（DROP）——**不注册启动迁移，需人工确认后执行**。

为什么单独一件：
- ``user_accounts``（D32 之后零读零写，凭据权威是 ``user_credentials`` +
  ``external_identities``）与 ``repo_platform_tokens``（全仓无任何代码引用）都是死表，
  且都归属 mgmt 域（``configs/table_ownership.json``）。本工具因此放在 mgmt 域，
  经 ``db_registry.transaction_for("mgmt")`` 操作 owner 连接，runtime 进程不触碰
  mgmt 基表。
- 死表不该再被"写"（任何 UPDATE 都是给死物做手术，语义错误）。正确形态是整表退役：
  先导出备份，再 DROP；导出失败拒绝 DROP。
- DROP 属破坏性 DDL，不进启动迁移自动执行——由管理台/人工在维护窗口跑本函数；
  每次执行（含 dry-run 与失败）写 ``log_audit("dead_table_retirement")``。

用法（人工）::

    python -c "from src.domains.mgmt.migrations.dead_table_retirement import \\
        drop_dead_tables; print(drop_dead_tables(dry_run=True))"
"""
from __future__ import annotations

import json
import os
import time

from src.kernel.db_errors import missing_schema

DEAD_TABLES = ("user_accounts", "repo_platform_tokens")


def _default_backup_dir() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "data"))


BACKUP_FORMAT = "grape-dead-table-backup"
BACKUP_VERSION = 1


def _export_table(path: str, table: str, cols: list, rows: list) -> None:
    """导出整表备份（带封套的信封密文 JSON，文件显式 0600）。"""
    from src.domains.mgmt.auth.credential_crypto import encrypt, is_ciphertext

    payload = {
        "table": table,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "columns": cols,
        "rows": [dict(zip(cols, r)) for r in rows],
    }
    raw_json = json.dumps(payload, ensure_ascii=False)
    cipher = encrypt(raw_json)
    if not cipher:
        raise RuntimeError("backup encryption returned empty payload")
    envelope = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "encrypted": bool(is_ciphertext(cipher)),
        "payload": cipher,
    }
    bdir = os.path.dirname(path)
    if bdir:
        created = not os.path.isdir(bdir)
        os.makedirs(bdir, exist_ok=True)
        if created:  # 只收紧本次新建目录，不动既有共享目录权限
            try:
                os.chmod(bdir, 0o700)
            except OSError:
                pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(envelope, f, ensure_ascii=False)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_table_backup(path: str) -> dict:
    """读取死表备份：支持新封套（密文/明文回落）与旧版明文 JSON 备份。"""
    from src.domains.mgmt.auth.credential_crypto import decrypt

    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        outer = json.loads(text)
    except json.JSONDecodeError:
        outer = None
    if isinstance(outer, dict) and outer.get("format") == BACKUP_FORMAT:
        payload = outer.get("payload")
        if not isinstance(payload, str):
            raise ValueError("invalid backup payload")
        if outer.get("encrypted"):
            return json.loads(decrypt(payload))
        return json.loads(payload)
    # 旧版备份：可能是明文 JSON（含表字段），也可能是裸密文
    if isinstance(outer, dict) and "table" in outer and "rows" in outer:
        return outer
    return json.loads(decrypt(text))


def drop_dead_tables(dry_run: bool = True, *, operator_id: "str | int" = 0,
                     backup_dir: str = "") -> dict:
    """DROP 已退役死表。``dry_run=True`` 只报告存在性与行数，不执行 DDL。

    非 dry-run 时先逐表导出 JSON 备份；任何表导出/写盘失败则该表不 DROP 并在
    ``error`` 中记录。审计 detail 只记表名/行数/备份路径/结果，不落凭据值。
    """
    from src.api.db_setup import _destructive_ddl
    from src.domains.mgmt.auth.audit import log_audit
    from src.kernel.config import log
    from src.kernel.db_registry import transaction_for

    report = {"dry_run": bool(dry_run), "tables": {}, "dropped": [],
              "backups": {}, "error": ""}
    bdir = backup_dir or _default_backup_dir()
    fatal: Exception | None = None
    try:
        with transaction_for("mgmt") as c:
            for table in DEAD_TABLES:
                try:
                    c.execute(f"SELECT * FROM {table}")
                    rows = c.fetchall() or []
                    cols = [d[0] for d in (c.description or [])]
                except Exception as e:
                    if not missing_schema(e):
                        raise
                    report["tables"][table] = None  # 不存在（或本库非归属）
                    continue
                report["tables"][table] = len(rows)
                if dry_run:
                    continue
                path = os.path.join(
                    bdir, f"dead-table-{table}-{time.strftime('%Y%m%d-%H%M%S')}.json")
                try:
                    _export_table(path, table, cols, rows)
                except Exception as e:  # noqa: BLE001 - 备份失败必须拒绝 DROP
                    report["error"] += f"{table}: backup_failed:{type(e).__name__}; "
                    log.error(f"dead table retirement: backup failed for {table}, refuse DROP: {e}")
                    continue
                report["backups"][table] = path
                if not _destructive_ddl(c, f"DROP TABLE {table}", kind_hint="cleanup"):
                    report["error"] += f"{table}: destructive_ddl_blocked; "
                    continue
                report["dropped"].append(table)
    except Exception as e:  # noqa: BLE001
        fatal = e
        report["error"] += f"fatal:{type(e).__name__}; "
        log.warning(f"dead table retirement failed: {type(e).__name__}: {e}")

    try:
        log_audit("dead_table_retirement", operator_id=operator_id, detail={
            "dry_run": bool(dry_run), "tables": report["tables"],
            "dropped": list(report["dropped"]), "backups": dict(report["backups"]),
            "result": "ok" if not report["error"] else "error",
            "error": report["error"][:300],
        })
    except Exception as e:  # noqa: BLE001 - 审计失败不改写 DROP 事实
        log.warning(f"dead table retirement audit failed: {type(e).__name__}: {e}")
    log.warning(
        f"死表退役（dry_run={dry_run}）：tables={report['tables']} "
        f"dropped={report['dropped']} backups={report['backups']} "
        f"error={report['error'] or '-'}"
    )
    if fatal is not None:
        raise fatal
    return report
