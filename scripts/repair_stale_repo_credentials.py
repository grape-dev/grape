#!/usr/bin/env python3
"""Issue #5472：存量残留仓库级 bot 凭据的 dry-run 审计 / 分批修复。

托管 → 解除 → 再托管 403 的根因之一是解除托管未清理 ``grape_t_repo_credentials``。
本脚本扫描仓库级 bot 凭据，逐个向 VCS 校验机器人是否仍具备可写权限：

- valid   ：仍可写，保留；
- invalid ：401/403/404 或权限不足 → 默认只报告；``--execute`` 才清理并写审计；
- unknown ：限流/网络/5xx → 不动（避免误删仍有效凭据），下次再扫。

默认 dry-run、零写入；按 ``--limit`` 限批、``--batch-size`` 分批节流，幂等可重跑。
数据库由 ``DEVOPS_DB_PATH`` / MySQL 环境变量决定，与主程序同源。

用法::

    python scripts/repair_stale_repo_credentials.py                 # dry-run 全量
    python scripts/repair_stale_repo_credentials.py --limit 36      # 只报告前 36 个
    python scripts/repair_stale_repo_credentials.py --execute --batch-size 10

退出码：0=成功；2=环境/参数错误。
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Issue #5472 stale repo-level bot credential audit/repair")
    ap.add_argument("--execute", action="store_true", default=False,
                    help="真正清理失效凭据（默认 dry-run，只报告）")
    ap.add_argument("--limit", type=int, default=0,
                    help="最多处理多少个候选仓库（0=不限）")
    ap.add_argument("--batch-size", type=int, default=0,
                    help="每批处理多少个仓库后休息（0=不分批）")
    ap.add_argument("--sleep", type=float, default=0.0,
                    help="每批之间的休眠秒数（限流保护）")
    ap.add_argument("--provider", default="",
                    help="只处理指定平台（如 gitcode/github；空=全部）")
    return ap


def scan_stale_credentials(*, dry_run: bool = True, limit: int = 0,
                           provider: str = "", batch_size: int = 0,
                           sleep_seconds: float = 0.0) -> dict:
    """扫描/修复存量 bot 凭据；返回可审计报告（不含明文 token）。"""
    from src.kernel.repo_key import parse_repo_key
    from src.domains.insight import public as _insight
    from src.domains.mgmt.public import repo_secret_decrypt
    from src.domains.mgmt.user.db import get_managed_repo_bot_username
    from src.domains.mgmt.user.repo_manager import (
        invalidate_stale_bot_credential,
        validate_repo_bot_credential,
    )

    rows = []
    try:
        rows = _insight.list_repo_credential_rows() or []
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"读取凭据表失败: {e}", "items": []}

    candidates = []
    for row in rows:
        # list_repo_credential_rows: (id, repo_key, cred_type, value, updated_at)
        if len(row) < 4:
            continue
        rk = str(row[1] or "")
        if str(row[2] or "") != "bot":
            continue
        _prov, owner, repo = parse_repo_key(rk)
        if provider and _prov != provider:
            continue
        if not (owner and repo):
            continue
        candidates.append({"repo_key": rk, "provider": _prov,
                           "owner": owner, "repo": repo, "value": row[3]})
    candidates.sort(key=lambda x: x["repo_key"])
    if limit and limit > 0:
        candidates = candidates[:limit]

    report = {"mode": "execute" if not dry_run else "dry-run",
              "scanned": 0, "valid": 0, "invalid": 0, "unknown": 0,
              "repaired": 0, "items": []}
    for idx, cand in enumerate(candidates, 1):
        token = ""
        try:
            token = repo_secret_decrypt(cand["value"] or "") or ""
        except Exception as e:  # noqa: BLE001
            report["items"].append({
                "repo_key": cand["repo_key"], "state": "unknown",
                "reason": f"decrypt_failed:{type(e).__name__}",
            })
            report["unknown"] += 1
            continue
        try:
            username = get_managed_repo_bot_username(cand["repo_key"]) or ""
        except Exception:
            username = ""
        try:
            val = validate_repo_bot_credential(
                cand["provider"], token, cand["owner"], cand["repo"], username)
        except Exception as e:  # noqa: BLE001
            val = {"usable": False, "state": "unknown",
                   "reason": f"validate_failed:{type(e).__name__}", "http_code": 0}
        report["scanned"] += 1
        state = str(val.get("state") or "unknown")
        item = {"repo_key": cand["repo_key"], "provider": cand["provider"],
                "state": state, "reason": val.get("reason") or "",
                "http_code": val.get("http_code") or 0}
        if state == "valid":
            report["valid"] += 1
        elif state == "invalid":
            report["invalid"] += 1
            if not dry_run:
                try:
                    item["repair"] = invalidate_stale_bot_credential(
                        cand["repo_key"], cand["provider"],
                        reason=str(val.get("reason") or "credential_invalid"),
                        token=token)
                    report["repaired"] += 1
                except Exception as e:  # noqa: BLE001
                    item["repair_error"] = f"{type(e).__name__}: {e}"
        else:
            report["unknown"] += 1
        report["items"].append(item)
        if batch_size and batch_size > 0 and idx % batch_size == 0 and sleep_seconds > 0:
            time.sleep(sleep_seconds)
    report["ok"] = True
    return report


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = scan_stale_credentials(
            dry_run=not args.execute, limit=max(0, args.limit),
            provider=(args.provider or "").strip(),
            batch_size=max(0, args.batch_size),
            sleep_seconds=max(0.0, args.sleep))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                         ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
