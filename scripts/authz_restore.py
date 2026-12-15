"""authz_restore：从 authz_db_dump 的 JSON 恢复 auth 7 表（默认 dry-run）。

用法：
  python scripts/authz_restore.py --file /var/backups/authz.json
  python scripts/authz_restore.py --file ... --apply --confirm restore
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TABLES = [
    "grape_t_auth_subject",
    "grape_t_auth_bundle",
    "grape_t_auth_capability",
    "grape_t_auth_bundle_capability",
    "grape_t_auth_binding",
    "grape_t_auth_meta",
    "grape_t_auth_decision_log",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", default="")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
    dump_target = str(payload.get("target") or "")
    tables = payload.get("tables") or {}
    if not tables:
        print("dump has no tables", file=sys.stderr)
        return 1
    if args.apply and args.confirm != "restore":
        print("--apply requires --confirm restore", file=sys.stderr)
        return 1

    from src.domains.authz import db

    current = db.target()
    if dump_target and dump_target != current and not args.force:
        print(f"target mismatch: dump={dump_target} current={current}; use --force", file=sys.stderr)
        return 1

    plan = {t: len((tables.get(t) or {}).get("rows") or []) for t in TABLES if t in tables}
    if not args.apply:
        print(json.dumps({"dry_run": True, "target": current, "rows": plan}, ensure_ascii=False, indent=2))
        return 0

    db.init()
    c = db.conn()
    try:
        for table in reversed(TABLES):
            c.execute(f"DELETE FROM {table}")
        for table in TABLES:
            rows = (tables.get(table) or {}).get("rows") or []
            for row in rows:
                if not isinstance(row, dict) or not row:
                    continue
                cols = [k for k in row if k]
                sql = (f"INSERT INTO {table} ({', '.join(cols)}) "
                       f"VALUES ({', '.join('?' for _ in cols)})")
                c.execute(sql, tuple(row[k] for k in cols))
        c.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            c._raw.rollback()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        print(f"restore failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"restored": True, "target": current, "rows": plan}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())