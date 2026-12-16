#!/usr/bin/env python3
"""存量死链行一次性回填（Issue #6702）。

背景：knowledge_sync_loop 在文件不存在时把 obs_key 置哨兵 `__not_found__`（死链终态，
移出 obs_key 为空的扫描集）。该机制上线前已累积的死链行（如 incidents/evidence 运行产物
行）不会经历 sync pass，需本脚本逐行校验后置哨兵收敛。

用法（在服务端执行）：
  cd /opt/grape && python3 scripts/fix_6702_dead_knowledge_links.py [--dry-run]

安全：逐行 stat 校验，仅对确认本地缺失的行置哨兵；文件仍存在的行不动（留给 sync 正常
迁移）；仓库根不在本机（本实例未物化）的行也不动——看不出文件是删了还是只是本机没有。
幂等可重入：已是哨兵的行不在候选集内。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from src.domains.mgmt.knowledge import (  # noqa: E402
    OBS_KEY_NOT_FOUND, knowledge_full_path, knowledge_repo_materialized,
)
from src.kernel.config import log  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="存量 knowledge 死链行回填哨兵（Issue #6702）")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", default=True,
                        help="仅统计与列出目标行，不写库（默认）")
    parser.add_argument("--apply", dest="dry_run", action="store_false",
                        help="实际置哨兵（可重入）")
    args = parser.parse_args()

    with db_lock:
        rows = db.cursor().execute(
            "SELECT id, repo_key, file_path FROM agent_shared_knowledge "
            "WHERE (obs_key='' OR obs_key IS NULL)"
        ).fetchall()

    marked = skipped = unmaterialized = 0
    for rid, repo_key, file_path in rows:
        if not knowledge_repo_materialized(repo_key or ""):
            unmaterialized += 1
            continue
        full = knowledge_full_path(repo_key or "", file_path or "")
        if os.path.isfile(full):
            skipped += 1
            continue
        print(f"id={rid} repo={repo_key} file={file_path} -> {OBS_KEY_NOT_FOUND} ({full})")
        if not args.dry_run:
            with db_lock:
                db.cursor().execute(
                    "UPDATE agent_shared_knowledge SET obs_key=?, "
                    "updated_at=datetime('now') WHERE id=?",
                    (OBS_KEY_NOT_FOUND, rid))
                db.commit()
        marked += 1

    mode = "dry-run" if args.dry_run else "applied"
    print(f"total={len(rows)} dead_marked={marked} (mode={mode}) "
          f"file_exists_left_for_sync={skipped} repo_not_materialized={unmaterialized}")
    if not args.dry_run:
        log.info(f"[knowledge] #6702 backfill marked {marked} dead link rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
