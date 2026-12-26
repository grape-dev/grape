#!/usr/bin/env python3
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Issue #3740 bot credential backfill "
                    "(managed_repos legacy columns -> grape_t_repo_credentials)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=False,
                      help="只算计划，零写入（默认行为）")
    mode.add_argument("--apply", action="store_true", default=False,
                      help="真正执行回填（幂等：只填空，不覆盖已有 rc 行）")
    ap.add_argument("--verify", action="store_true", default=False,
                    help="输出回填验证报告（缺口 / 覆盖率）")
    ap.add_argument("--stamp", action="store_true", default=False,
                    help="回填完成后在 grape_t_schema_migrations 盖章（下线 checklist ①）")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="以 JSON 输出（默认 JSON；保留开关以便将来切换人读格式）")
    return ap


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    from src.api.db_setup import (
        REPO_BOT_BACKFILL_NAME,
        REPO_BOT_BACKFILL_VERSION,
        backfill_repo_bot_token_columns_to_rc,
        stamp_repo_bot_credential_backfill,
        verify_repo_bot_credential_backfill,
    )

    out = {"mode": "verify" if args.verify and not args.apply else
           ("apply" if args.apply else "dry-run")}

    if args.verify:
        out["verify"] = verify_repo_bot_credential_backfill()

    if args.apply:
        out["backfill"] = backfill_repo_bot_token_columns_to_rc(dry_run=False)
        if not args.verify:
            out["verify"] = verify_repo_bot_credential_backfill()
    elif not args.verify:
        out["backfill"] = backfill_repo_bot_token_columns_to_rc(dry_run=True)

    if args.stamp:
        verify = out.get("verify") or verify_repo_bot_credential_backfill()
        if verify.get("probe_ok") is False:
            out["stamp"] = {"skipped": True,
                            "reason": "managed_repos 探列失败，拒绝盖章（无法证明回填完成）",
                            "error": verify.get("error") or ""}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            print("[error] managed_repos 探列失败，验证/盖章不可信，拒绝执行", file=sys.stderr)
            return 2
        if verify.get("missing"):
            out["stamp"] = {"skipped": True,
                            "reason": "回填缺口非空，拒绝盖章（先 --apply）",
                            "missing_count": len(verify["missing"])}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1
        out["stamp"] = stamp_repo_bot_credential_backfill()
        out["stamp"]["version"] = REPO_BOT_BACKFILL_VERSION
        out["stamp"]["name"] = REPO_BOT_BACKFILL_NAME

    print(json.dumps(out, ensure_ascii=False, indent=2))

    backfill = out.get("backfill") or {}
    verify = out.get("verify") or {}
    for label, payload in (("backfill", backfill), ("verify", verify)):
        if payload.get("probe_ok") is False:
            print(f"[error] {label}: managed_repos 探列失败，拒绝把空结果当成功: "
                  f"{payload.get('error') or ''}", file=sys.stderr)
            return 2
    if verify.get("missing"):
        print(f"[warn] 仍有 {len(verify['missing'])} 个仓库缺 rc bot 行", file=sys.stderr)
        return 1
    if args.apply and backfill.get("filled", 0) == 0 and backfill.get("would_fill", 0):
        print("[warn] planned rows > 0 but nothing written (并发/唯一约束冲突？)",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
