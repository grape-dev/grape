#!/usr/bin/env python3
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Issue #6425 half-hosted (credential_missing) repo audit/mark")
    ap.add_argument("--execute", action="store_true", default=False,
                    help="真正写 host_status=credential_missing（默认 dry-run，只报告）")
    ap.add_argument("--limit", type=int, default=0,
                    help="最多报告/标记多少个候选仓库（0=不限）")
    return ap


def scan_credential_missing(*, dry_run: bool = True, limit: int = 0) -> dict:
    from src.domains.mgmt.user.db import (
        managed_repo_credential_states, set_host_status, get_host_status)

    states = managed_repo_credential_states()
    report = {
        "ok": True,
        "dry_run": bool(dry_run),
        "scanned": len(states),
        "credential_missing": 0,
        "marked": 0,
        "items": [],
    }
    for repo_key, st in sorted(states.items()):
        if not st.get("has_webhook") or st.get("complete"):
            continue
        if st.get("has_push"):
            continue
        report["credential_missing"] += 1
        item = {
            "repo_key": repo_key,
            "missing": st.get("missing", []),
            "prev_status": get_host_status(repo_key),
        }
        if not dry_run:
            try:
                set_host_status(
                    repo_key, "credential_missing", "bind_credential",
                    "仓库托管缺推送凭据（仓库级 Token 或托管人），写仓任务不可用")
                item["marked"] = True
                report["marked"] += 1
            except Exception as e:
                item["mark_error"] = f"{type(e).__name__}: {e}"
        report["items"].append(item)
        if limit and len(report["items"]) >= limit:
            break
    return report


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = scan_credential_missing(
            dry_run=not args.execute, limit=max(0, args.limit))
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                         ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
