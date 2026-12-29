#!/usr/bin/env python3
"""存量 path B 托管仓 Agent 身份运维工具。

子命令：
  inventory  盘点 host_user_id>0 且缺仓库级 bot 凭据的存量托管仓
  repair     批量补齐仓库级 bot 身份；默认 dry-run，加 --execute 才真正执行
  blocked    查看补不齐、被显式阻断的仓库清单

用法：
  python3 scripts/agent_identity_repair.py inventory --provider gitcode
  python3 scripts/agent_identity_repair.py repair --provider gitcode --execute --actor-user-id 1
  python3 scripts/agent_identity_repair.py blocked --provider gitcode
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _wait_for_batch(provider: str, poll_interval: float, timeout: float) -> dict:
    from src.domains.mgmt.user.repo_manager import get_repair_batch_state
    started = time.monotonic()
    while True:
        state = get_repair_batch_state(provider)
        if state.get("status") != "running":
            return state
        if timeout > 0 and (time.monotonic() - started) >= timeout:
            state = dict(state)
            state["timed_out"] = True
            return state
        time.sleep(max(0.0, float(poll_interval or 0)))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("inventory", "repair", "blocked"):
        sp = sub.add_parser(name)
        sp.add_argument("--provider", default="gitcode")
        if name == "repair":
            sp.add_argument("--execute", action="store_true",
                            help="真正执行批量修复；默认 dry-run")
            sp.add_argument("--actor-user-id", default="",
                            help="操作人 user_id，写入审计 operator_id")
            sp.add_argument("--poll-interval", type=float, default=1.0,
                            help="execute 批次状态轮询间隔秒数")
            sp.add_argument("--timeout", type=float, default=0.0,
                            help="execute 等待超时秒数；0 表示不设超时")
    args = ap.parse_args()
    provider = str(args.provider or "gitcode")
    if args.command == "inventory":
        from src.domains.mgmt.user.repo_manager import inventory_owner_fallback_repos
        out = {"provider": provider,
               "repos": inventory_owner_fallback_repos(provider)}
    elif args.command == "blocked":
        from src.domains.mgmt.user.db import get_path_b_blocked_repos
        out = {"provider": provider,
               "blocked_repos": get_path_b_blocked_repos(provider)}
    else:
        actor = str(args.actor_user_id or "").strip()
        if args.execute and not actor:
            ap.error("repair --execute requires --actor-user-id")
        if args.execute:
            from src.domains.mgmt.user.repo_manager import (
                get_repair_batch_state, start_repair_owner_fallback_repos)
            state = start_repair_owner_fallback_repos(
                provider, actor_user_id=actor)
            if state.get("started"):
                state = _wait_for_batch(
                    provider, args.poll_interval, args.timeout)
            else:
                state = get_repair_batch_state(provider) or state
            out = {"mode": "execute", "provider": provider, "batch": state}
        else:
            from src.domains.mgmt.user.repo_manager import repair_owner_fallback_repos
            out = repair_owner_fallback_repos(
                provider, dry_run=True, actor_user_id=actor)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
