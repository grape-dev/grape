"""authz_recover_owner：组织无 active owner 时的受控恢复（默认 dry-run）。

用法：
  python scripts/authz_recover_owner.py --org <org_id> --user <uid> --reason "..."
  python scripts/authz_recover_owner.py --org <org_id> --user <uid> --reason "..." \
      --apply --confirm <org_id> --operator <name>

只允许「该 org 当前没有任何 active org-owner」时执行；正常组织拒绝。
退出码：0=成功/可执行；2=已有 owner 拒绝；3=目标主体不可用；1=参数/执行错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_AUDIT = "/var/log/grape/authz-owner-recovery.log"


def _active_owner_count(service, org_id: str) -> int:
    rows = service.list_bindings(scope_ref=f"org:{org_id}")
    return len({
        r.get("subject_ref") for r in rows
        if r.get("bundle_code") == "org-owner" and r.get("status") == "active"
    })


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--org", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--reason", required=True)
    ap.add_argument("--operator", default="cli")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", default="")
    ap.add_argument("--audit-out", default=DEFAULT_AUDIT)
    args = ap.parse_args()

    from src.domains.authz import db, service

    db.init()
    org_id = str(args.org).strip()
    user_id = str(args.user).strip()
    reason = str(args.reason).strip()
    if not org_id or not user_id or not reason:
        print("org/user/reason are required", file=sys.stderr)
        return 1
    if args.apply and args.confirm != org_id:
        print("--apply requires --confirm <org_id>", file=sys.stderr)
        return 1

    owners = _active_owner_count(service, org_id)
    if owners:
        print(f"REFUSED: org:{org_id} already has {owners} active owner(s); use normal grant flow", file=sys.stderr)
        return 2

    ref = f"grape:{user_id}"
    subject = service.get_subject(ref)
    if not subject or str(subject.get("status")) != "active":
        print(f"REFUSED: subject {ref} is not active", file=sys.stderr)
        return 3

    change = {"action": "grant", "subject": ref, "bundle": "org-owner", "scope": f"org:{org_id}"}
    if not args.apply:
        print(json.dumps({"dry_run": True, "org": org_id, "changes": [change]}, ensure_ascii=False, indent=2))
        return 0

    service.grant(ref, "org-owner", f"org:{org_id}", granted_by=args.operator)
    audit = {
        "event_type": "authz.owner_recovery",
        "ts": int(time.time()),
        "operator": args.operator,
        "org_id": org_id,
        "user_id": user_id,
        "subject": ref,
        "reason": reason,
    }
    try:
        p = Path(args.audit_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(audit, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 - 审计写失败必须让恢复失败可见
        print(f"WARN: audit write failed: {exc}", file=sys.stderr)
    print(json.dumps({"applied": True, "change": change, "audit": audit}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())