#!/usr/bin/env python3
"""Issue #6425：存量「半截托管」仓库巡检 / 标记。

半截托管 = ``managed_repos`` 中 webhook 已建立、但缺推送凭据（仓库级 bot token
与 ``host_user_id`` 托管人都没有）的记录。这类记录此前在前端显示为「已托管」，
但 clone/push 实际不可用。本脚本用与在线判定同一口径
（``managed_repo_credential_states``）扫描：

- 完整      ：webhook + 验签密钥 + 推送凭据齐备，跳过；
- 缺推送凭据：默认只报告；``--execute`` 才写 ``host_status=credential_missing``
  （只标状态，不改凭据、不解除托管，保留可追溯待办）。

默认 dry-run、零写入；``--limit`` 限批，幂等可重跑。数据库由环境变量
（``DEVOPS_DB_PATH`` / MySQL）决定，与主程序同源。

用法::

    python scripts/repair_credential_missing_repos.py              # dry-run 全量
    python scripts/repair_credential_missing_repos.py --limit 50   # 只报告前 50 个
    python scripts/repair_credential_missing_repos.py --execute    # 标记 credential_missing

退出码：0=成功；2=环境/参数错误。
"""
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
    """扫描半截托管仓库；返回可审计报告（不含任何凭据明文）。"""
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
        # 只处理 webhook 已建立但缺推送凭据的「半截托管」；webhook 缺失是另一类诊断，
        # 不在此脚本职责内（避免把 webhook_missing 误标成 credential_missing）。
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
            except Exception as e:  # noqa: BLE001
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
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                         ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())