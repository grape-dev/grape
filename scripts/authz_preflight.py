"""authz_preflight：升级前体检 + 可选备份（doctor critical 即阻断）。

用法：
  python scripts/authz_preflight.py --json
  python scripts/authz_preflight.py --backup-out /var/backups/authz.json --apply-backup
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _doctor() -> dict:
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "authz_doctor.py"), "--json"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    try:
        report = json.loads(res.stdout)
    except Exception:  # noqa: BLE001
        report = {"result": "FAIL", "critical": [{"code": "DOCTOR_CRASH",
                                                    "detail": (res.stderr or res.stdout)[:300]}]}
    report["doctor_exit"] = res.returncode
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--backup-out", default="")
    ap.add_argument("--apply-backup", action="store_true")
    ap.add_argument("--force", action="store_true", help="有 warning 也继续")
    args = ap.parse_args()

    report = _doctor()
    blocked = bool(report.get("critical"))
    if report.get("warning") and not args.force:
        blocked = True
    out = {"result": "NO-GO" if blocked else "GO", "doctor": report, "backup": None}
    if not blocked and args.backup_out and args.apply_backup:
        cmd = [sys.executable, str(ROOT / "scripts" / "authz_db_dump.py"),
               "--apply", "--out", args.backup_out]
        if os.environ.get("GRAPE_AUTHZ_DSN"):
            cmd += ["--dsn", os.environ["GRAPE_AUTHZ_DSN"]]
        elif os.environ.get("GRAPE_AUTHZ_DB"):
            cmd += ["--db", os.environ["GRAPE_AUTHZ_DB"]]
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
        out["backup"] = {"exit": r.returncode, "out": args.backup_out,
                         "stderr": r.stderr[-300:]}
        if r.returncode != 0:
            out["result"] = "NO-GO"
            blocked = True
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else out["result"])
    return 2 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())