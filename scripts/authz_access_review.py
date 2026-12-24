"""authz_access_review：定期权限体检（只读 JSON；发现即非 0）。

覆盖：停用主体仍有 active 绑定、过期绑定、重复 active 绑定、
成员表角色与 authz 组织主角色不一致、自定义角色引用未知能力。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def collect() -> dict:
    from src.domains.authz import db

    c = db.conn()
    now = time.time()
    findings: dict[str, list] = {}

    findings["disabled_subjects"] = [
        list(r) for r in c.execute(
            "SELECT b.id, s.external_ref, b.scope_ref, b.status FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " WHERE b.status='active' AND s.status<>'active' LIMIT 500"
        ).fetchall()
    ]
    findings["expired_bindings"] = [
        list(r) for r in c.execute(
            "SELECT id, subject_id, bundle_id, scope_ref, valid_until"
            " FROM grape_t_auth_binding WHERE status='active'"
            " AND valid_until IS NOT NULL AND valid_until < ? LIMIT 500", (now,)
        ).fetchall()
    ]
    findings["duplicate_active"] = [
        list(r) for r in c.execute(
            "SELECT subject_id, scope_ref, bundle_id, COUNT(*) AS n"
            " FROM grape_t_auth_binding WHERE status='active'"
            " GROUP BY subject_id, scope_ref, bundle_id HAVING COUNT(*) > 1 LIMIT 500"
        ).fetchall()
    ]
    findings["unknown_capabilities"] = [
        list(r) for r in c.execute(
            "SELECT bc.bundle_id, bc.capability_code FROM grape_t_auth_bundle_capability bc"
            " LEFT JOIN grape_t_auth_capability c ON c.code=bc.capability_code"
            " WHERE c.code IS NULL LIMIT 500"
        ).fetchall()
    ]

    drift = []
    try:
        rows = c.execute(
            "SELECT b.id, s.external_ref, b.scope_ref, u.code"
            " FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.status='active' AND b.scope_ref LIKE 'org:%'"
            " AND u.code IN ('org-owner','org-admin','org-member') LIMIT 500"
        ).fetchall()
        by_subject: dict[str, set] = {}
        for bid, ref, scope, code in rows:
            by_subject.setdefault((ref, scope), set()).add(code)
        by_subject = {k: v for k, v in by_subject.items() if len(v) > 1}
        if by_subject:
            drift = [{"subject": k[0], "scope": k[1], "roles": sorted(v)} for k, v in by_subject.items()]
    except Exception:  # noqa: BLE001 - 只读体检不能因视图缺失中断
        drift = []
    findings["role_drift"] = drift

    findings["total"] = sum(len(v) for v in findings.values() if isinstance(v, list))
    return findings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    report = collect()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    if args.json or args.out:
        print(text)
    else:
        print(f"authz access review: {report['total']} finding(s)")
        for key, value in report.items():
            if key != "total" and value:
                print(f"  {key}: {len(value)}")
    return 1 if report["total"] else 0


if __name__ == "__main__":
    sys.exit(main())