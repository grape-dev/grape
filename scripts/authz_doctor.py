"""authz_doctor：升级前体检 / 故障自检（只读）。

退出码：0=PASS；1=有 warning；2=有 critical。`--preflight` 有 critical 即阻断。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TABLES = {
    "grape_t_auth_subject": ("id", "kind", "external_ref", "status"),
    "grape_t_auth_bundle": ("id", "code", "selector", "is_system"),
    "grape_t_auth_bundle_capability": ("bundle_id", "capability_code"),
    "grape_t_auth_binding": ("id", "subject_id", "bundle_id", "scope_ref", "status"),
    "grape_t_auth_capability": ("code", "domain", "resource", "action"),
    "grape_t_auth_meta": ("k", "v"),
    "grape_t_auth_decision_log": (),
}


def _conn():
    from src.domains.authz import db

    c = db.conn()
    c.execute("SELECT 1")
    return c


def _columns(c, table: str) -> set[str]:
    if getattr(c, "dialect", "sqlite") == "mysql":
        rows = c.execute(f"SHOW COLUMNS FROM {table}").fetchall()
        return {str(_val(r)) for r in rows}
    rows = c.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _val(row):
    return list(row.values())[0] if isinstance(row, dict) else row[0]


def _list(row):
    return list(row.values()) if isinstance(row, dict) else list(row)


def _count(c, sql: str, params: tuple = ()) -> int:
    row = c.execute(sql, params).fetchone()
    return int(_val(row) or 0) if row else 0


def _coverage() -> dict:
    from scripts.authz_capability_coverage import catalog_codes, used_capabilities

    used = used_capabilities()
    catalog = catalog_codes()
    missing = sorted(c for c in used if c not in catalog)
    return {"used": len(used), "catalog": len(catalog), "missing": missing}


def run() -> dict:
    c = _conn()
    critical: list[dict] = []
    warning: list[dict] = []
    for table, cols in TABLES.items():
        if getattr(c, "dialect", "sqlite") == "mysql":
            exists = _count(
                c,
                "SELECT COUNT(*) FROM information_schema.tables"
                " WHERE table_schema=DATABASE() AND table_name=?",
                (table,),
            )
        else:
            exists = _count(
                c, "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
            )
        if not exists:
            critical.append({"code": "TABLE_MISSING", "table": table})
            continue
        actual = _columns(c, table)
        for col in cols:
            if col not in actual:
                critical.append({"code": "COLUMN_MISSING", "table": table, "column": col})

    dup = []
    try:
        dup = [_list(r) for r in c.execute(
            "SELECT subject_id, scope_ref, bundle_id, COUNT(*) AS n"
            " FROM grape_t_auth_binding WHERE status='active'"
            " GROUP BY subject_id, scope_ref, bundle_id HAVING COUNT(*) > 1"
        ).fetchall()]
    except Exception as exc:  # noqa: BLE001
        critical.append({"code": "DUPLICATE_CHECK_FAILED", "error": str(exc)[:200]})
    if dup:
        warning.append({"code": "DUPLICATE_ACTIVE_BINDING", "items": dup})

    orphans = []
    try:
        orphans = [_list(r) for r in c.execute(
            "SELECT b.id, b.bundle_id FROM grape_t_auth_binding b"
            " LEFT JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE u.id IS NULL LIMIT 100"
        ).fetchall()]
    except Exception as exc:  # noqa: BLE001
        critical.append({"code": "ORPHAN_CHECK_FAILED", "error": str(exc)[:200]})
    if orphans:
        warning.append({"code": "ORPHAN_BINDING", "items": orphans})

    cov = _coverage()
    if cov["missing"]:
        critical.append({"code": "UNKNOWN_CAPABILITY", "items": cov["missing"]})

    try:
        row = c.execute("SELECT v FROM grape_t_auth_meta WHERE k='binding_version'").fetchone()
        version = str(_val(row)) if row else ""
    except Exception as exc:  # noqa: BLE001
        version = ""
        critical.append({"code": "BINDING_VERSION_UNREADABLE", "error": str(exc)[:200]})
    if not version:
        warning.append({"code": "BINDING_VERSION_EMPTY"})

    return {
        "result": "FAIL" if critical else ("WARN" if warning else "PASS"),
        "critical": critical,
        "warning": warning,
        "coverage": cov,
        "binding_version": version,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--preflight", action="store_true", help="critical 即非 0")
    args = ap.parse_args()
    report = run()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"AUTHZ DOCTOR: {report['result']}")
        for item in report["critical"]:
            print("CRITICAL", item)
        for item in report["warning"]:
            print("WARN", item)
    if report["critical"]:
        return 2
    return 1 if report["warning"] else 0


if __name__ == "__main__":
    sys.exit(main())