#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _read_legacy() -> str:
    from src.kernel import db as _db, db_registry
    meta_tbl = _db.table(_db.SCHEMA_RUNTIME, "meta")
    from src.kernel.security_keyring_store import META_KEY
    with db_registry.read_cursor_for("runtime") as c:
        row = c.execute(
            f"SELECT value FROM {meta_tbl} WHERE `key`=?", (META_KEY,)).fetchone()
    if not row or not row[0]:
        return ""
    return str(row[0])


_MYSQL_ER_NO_SUCH_TABLE = 1146


def _is_missing_table_error(exc: Exception) -> bool:
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and args[0] == _MYSQL_ER_NO_SUCH_TABLE:
        return True
    msg = str(exc).lower()
    return ("no such table" in msg or "doesn't exist" in msg
            or "unknown table" in msg)


def _target_has_row(*, create: bool) -> bool:
    from src.kernel import db_registry
    from src.kernel.security_keyring_store import META_KEY, TABLE_DDL, TABLE_NAME
    if create:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute(TABLE_DDL)
            row = c.execute(
                f"SELECT 1 FROM {TABLE_NAME} WHERE key_name=?", (META_KEY,)).fetchone()
        return row is not None
    with db_registry.read_cursor_for("mgmt") as c:
        try:
            row = c.execute(
                f"SELECT 1 FROM {TABLE_NAME} WHERE key_name=?", (META_KEY,)).fetchone()
        except Exception as e:
            if _is_missing_table_error(e):
                return False
            raise
    return row is not None


def _write_target(raw: str) -> None:
    from src.kernel import db_registry
    from src.kernel.security_keyring_store import META_KEY, TABLE_DDL, TABLE_NAME
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(TABLE_DDL)
        c.execute(
            f"INSERT INTO {TABLE_NAME} (id, key_name, value, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (uuid.uuid4().hex, META_KEY, raw,
             time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())))


def _register_audit_writer() -> None:
    try:
        from src.kernel.security_audit import register_writer
        from src.domains.mgmt.auth.audit import log_audit
        register_writer(log_audit)
    except Exception as e:
        print(f"[legacy-keyring] 警告：审计 writer 未注册：{type(e).__name__}: {e}",
              file=sys.stderr)


def _audit_legacy_move() -> None:
    from src.kernel.security_keyring_store import TABLE_NAME
    from src.kernel.security_audit import emit
    emit("security_keyring_import", {
        "trigger": "legacy_move",
        "applied": True,
        "table": TABLE_NAME,
    })
    try:
        from src.kernel import security_rotation_metrics as _m
        _m.record_keyring_write("migration")
    except Exception:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="搬运遗留 runtime.meta.security_keyring 密文行到 mgmt 新表")
    ap.add_argument("--apply", action="store_true", help="执行写入（默认 dry-run）")
    args = ap.parse_args(argv)
    _register_audit_writer()
    try:
        if _target_has_row(create=bool(args.apply)):
            print("[legacy-keyring] mgmt 目标表已有 security_keyring 行，无需搬运")
            return 0
        raw = _read_legacy()
    except Exception as e:
        print(f"[legacy-keyring] 读取/检查失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if not raw:
        print("[legacy-keyring] runtime.meta 中未找到 security_keyring 遗留行（无需搬运）")
        return 0
    if not raw.startswith("secenc1:"):
        print("[legacy-keyring] 遗留行格式不是 secenc1: 密文，拒绝搬运", file=sys.stderr)
        return 2
    print(f"[legacy-keyring] 找到遗留密文行 len={len(raw)}（不打印内容）")
    if not args.apply:
        print("[legacy-keyring] dry-run 结束；确认后加 --apply 写入 mgmt 目标表")
        return 0
    try:
        _write_target(raw)
        _audit_legacy_move()
    except Exception as e:
        print(f"[legacy-keyring] 写入 mgmt 目标表失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print("[legacy-keyring] 已搬运到 mgmt 目标表（旧 runtime 行保留便于回滚）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
