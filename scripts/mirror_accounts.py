#!/usr/bin/env python3
"""把 mgmt 库 grape_accounts 行镜像进其它域库（三库拓扑过渡，幂等可逆）。

镜像只复制账号行，不动 api_tokens，因此不落地任何 Key 或凭据。目标库由
GRAPE_DSN_RUNTIME / GRAPE_DSN_INSIGHT 指定（读 GRAPE_3DB_ENV，缺省 ~/.grape-3db.env）。

用法：
    python scripts/mirror_accounts.py --check      # 只读检查（非 0 表示未镜像齐）
    python scripts/mirror_accounts.py --dry-run    # 预演
    python scripts/mirror_accounts.py              # 执行（可重复）
    python scripts/mirror_accounts.py --revert     # 撤销（按账本恢复原值/删除插入行）
"""
import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import bootstrap_3db as bootstrap  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="grape_accounts 镜像入口")
    ap.add_argument("--env-file", default=None, help="含 GRAPE_DSN_MGMT/RUNTIME/INSIGHT 的 env 文件")
    ap.add_argument("--check", action="store_true", help="只读检查镜像状态")
    ap.add_argument("--dry-run", action="store_true", help="预演，不落库")
    ap.add_argument("--revert", action="store_true",
                    help="按账本撤销镜像（恢复原值/删除插入行；可配合 --dry-run）")
    args = ap.parse_args(argv)

    from src.kernel.config import log
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    import os
    operation = "check" if args.check else ("revert" if args.revert else "apply")
    with feature_span(
        "account_mirror.script",
        {"operation": operation, "dry_run": bool(args.dry_run)},
    ), feature_profile(
        {"feature": "account_mirror", "operation": operation, "entry": "script"}
    ):
        env_path = args.env_file or os.environ.get("GRAPE_3DB_ENV") or os.path.expanduser("~/.grape-3db.env")
        env = bootstrap.load_env_file(env_path)
        if args.check:
            rc = bootstrap._mirror_health(env)
        else:
            rc = bootstrap._run_account_mirror(env, revert=args.revert, dry_run=args.dry_run)
        log.info(
            f"account_mirror script operation={operation} dry_run={bool(args.dry_run)} rc={rc}"
        )
        if rc not in (0,):
            log.warning(
                f"account_mirror script non_ok operation={operation} rc={rc}"
            )
        return rc


if __name__ == "__main__":
    sys.exit(main())
