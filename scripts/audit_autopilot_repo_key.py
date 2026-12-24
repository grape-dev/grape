#!/usr/bin/env python3
"""盘点 repo_key 为空的 autopilot 任务（只读，Issue #7395）。

空 repo_key 的任务无法做仓库归属校验，本脚本只统计与列出清单，供用户决定后续
处置；不迁移、不停用、不写库。

用法（在部署树上跑，需带运行时环境变量以连到目标库）：

    set -a && . /etc/grape/grape.env && set +a
    /root/grape/.venv/bin/python3 scripts/audit_autopilot_repo_key.py
    # 机器可读：--json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_COLUMNS = ("id", "name", "repo_key", "enabled", "cron", "created_by", "created_at")

_SQL = (
    "SELECT id, name, COALESCE(repo_key, ''), COALESCE(enabled, 0), "
    "COALESCE(cron, ''), COALESCE(created_by, 0), COALESCE(created_at, '') "
    "FROM autopilot_tasks WHERE repo_key IS NULL OR TRIM(repo_key)='' ORDER BY id"
)


def fetch_empty_repo_key_tasks(conn) -> list[dict]:
    """查询 repo_key 为空的任务；只读，不提交任何写入。"""
    c = conn.cursor()
    rows = c.execute(_SQL).fetchall()
    return [dict(zip(_COLUMNS, row)) for row in rows]


def main() -> int:
    ap = argparse.ArgumentParser(description="盘点 repo_key 为空的 autopilot 任务（只读）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        rows = fetch_empty_repo_key_tasks(db)

    if args.json:
        print(json.dumps({"total": len(rows), "tasks": rows}, ensure_ascii=False, indent=2))
        return 0

    print(f"repo_key 为空的 autopilot 任务总数={len(rows)}")
    for r in rows:
        print(f"  - task_id={r['id']} name={r['name']!r} repo_key={r['repo_key']!r} "
              f"enabled={r['enabled']} cron={r['cron']!r} "
              f"created_by={r['created_by']} created_at={r['created_at'] or '-'}")
    if rows:
        print("\n上述任务保持现有派发行为（用户拍板不迁移）；访问路径已拒绝操作，"
              "需人工为任务补 repo_key 后恢复。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())