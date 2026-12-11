#!/usr/bin/env python3
"""清理 user_repos 中前缀不在用户有效平台集合的缓存行（Issue #6560）。

判据（与写侧 save_user_repos 自愈同口径）：行 ``repo_key`` 的前缀平台 ∉ 用户
「有身份或有 PAT」的平台集合 → 错位/残留行（历史 K4 兜底用他人令牌拉仓写下的
缓存，以及解绑后未清理的行）。**不按「仓 owner 不是本人」删除**——那会误删
协作者仓；只认「前缀平台是否属于该用户」。

默认 dry-run 只出清单；``--apply`` 才删除。身份/PAT 扫描失败（strict）的用户
整户跳过并如实报告，不把「读不出来」当成「没有绑定」。

用法：
    python3 scripts/ops/cleanup_user_repo_platform_misalignment.py            # dry-run
    python3 scripts/ops/cleanup_user_repo_platform_misalignment.py --json     # 结构化
    python3 scripts/ops/cleanup_user_repo_platform_misalignment.py --apply    # 执行
    python3 scripts/ops/cleanup_user_repo_platform_misalignment.py --user <id>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from src.kernel.repo_key import parse_repo_key  # noqa: E402


def _declared_providers(user_id: str) -> set[str]:
    """用户「有身份或有 PAT」的平台集合（与在线自愈同一实现，strict）。

    扫描读不出来时抛 ``PlatformScanError``，由调用方跳过整户——「未知」不得当
    「没绑定」删行。在线写路径（``routes/repos.py::_save_member_repos``）消费同一
    函数，两侧判据不再各写一份。
    """
    from src.domains.mgmt.user.repo_platform_binding import declared_platform_providers
    return set(declared_platform_providers(user_id))


def plan(user_filter: str = "") -> tuple[list[dict], list[dict]]:
    """返回 (待删清单, 跳过的用户)。"""
    from src.domains.mgmt.user import db as user_db

    by_user: dict[str, list[str]] = {}
    for uid, repo_key in user_db.list_user_repo_rows():
        if user_filter and str(uid) != str(user_filter):
            continue
        by_user.setdefault(uid, []).append(repo_key)

    items: list[dict] = []
    skipped: list[dict] = []
    for uid, repo_keys in by_user.items():
        try:
            declared = _declared_providers(uid)
        except Exception as e:  # noqa: BLE001 - 扫描失败=状态未知，整户跳过（PlatformScanError）
            skipped.append({"user_id": uid, "reason": "platform_scan_failed",
                            "error": str(e)[:200], "rows": len(repo_keys)})
            continue
        for repo_key in repo_keys:
            provider = parse_repo_key(repo_key)[0]
            if provider not in declared:
                items.append({"user_id": uid, "repo_key": repo_key,
                              "provider": provider})
    return items, skipped


def _summary(items: list[dict], skipped: list[dict]) -> dict:
    return {
        "rows": len(items),
        "accounts": len({i["user_id"] for i in items}),
        "by_provider": dict(Counter(i["provider"] for i in items)),
        "skipped_accounts": len(skipped),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean misaligned user_repos platform prefixes")
    parser.add_argument("--apply", action="store_true", help="执行删除（默认 dry-run）")
    parser.add_argument("--user", default="", help="只处理指定 user_id")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args()

    items, skipped = plan(args.user)
    result = {"dry_run": not args.apply, "summary": _summary(items, skipped),
              "skipped": skipped}
    if args.apply and items:
        from src.domains.mgmt.user import db as user_db
        removed = user_db.delete_user_repo_keys([(i["user_id"], i["repo_key"]) for i in items])
        result["removed"] = removed
    result["items"] = items

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if not args.apply else "APPLY"
        s = result["summary"]
        print(f"{mode} rows={s['rows']} accounts={s['accounts']} "
              f"by_provider={s['by_provider']} skipped={s['skipped_accounts']}")
        if args.apply:
            print(f"removed={result.get('removed', 0)}")
        for item in items:
            print(json.dumps(item, ensure_ascii=False))
        for item in skipped:
            print("SKIP " + json.dumps(item, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())