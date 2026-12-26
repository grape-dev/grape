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
        if created:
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
    if isinstance(outer, dict) and "table" in outer and "rows" in outer:
        return outer
    return json.loads(decrypt(text))


def drop_dead_tables(dry_run: bool = True, *, operator_id: "str | int" = 0,
                     backup_dir: str = "") -> dict:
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
                    report["tables"][table] = None
                    continue
                report["tables"][table] = len(rows)
                if dry_run:
                    continue
                path = os.path.join(
                    bdir, f"dead-table-{table}-{time.strftime('%Y%m%d-%H%M%S')}.json")
                try:
                    _export_table(path, table, cols, rows)
                except Exception as e:
                    report["error"] += f"{table}: backup_failed:{type(e).__name__}; "
                    log.error(f"dead table retirement: backup failed for {table}, refuse DROP: {e}")
                    continue
                report["backups"][table] = path
                if not _destructive_ddl(c, f"DROP TABLE {table}", kind_hint="cleanup"):
                    report["error"] += f"{table}: destructive_ddl_blocked; "
                    continue
                report["dropped"].append(table)
    except Exception as e:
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
    except Exception as e:
        log.warning(f"dead table retirement audit failed: {type(e).__name__}: {e}")
    log.warning(
        f"死表退役（dry_run={dry_run}）：tables={report['tables']} "
        f"dropped={report['dropped']} backups={report['backups']} "
        f"error={report['error'] or '-'}"
    )
    if fatal is not None:
        raise fatal
    return report
