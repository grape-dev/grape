#!/usr/bin/env python3
import argparse
import os
import sqlite3
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)


def _issue_ref(task_id) -> str:
    try:
        n = int(task_id or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(ord("a") + r) + s
    return f"autopilot-{s}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写库（默认 dry-run）")
    args = ap.parse_args()
    db_path = os.environ.get("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "sessions.db"))
    c = sqlite3.connect(db_path)

    rows = c.execute(
        "SELECT id, event_seq, repo_key, status FROM agent_tasks "
        "WHERE (issue_id IS NULL OR issue_id='') "
        "AND event_type='autopilot_event' AND agent_type='issue'").fetchall()
    print(f"候选空回链 issue 型任务: {len(rows)}")

    at_map, seq_map = {}, {}
    for exec_id, task_id, agent_task_id in c.execute(
            "SELECT id, task_id, agent_task_id FROM autopilot_executions"):
        if agent_task_id:
            at_map[str(agent_task_id)] = task_id
        seq_map[int(exec_id)] = task_id

    updates, skipped = [], []
    for tid, seq, repo_key, status in rows:
        src = ""
        ap_task_id = at_map.get(str(tid)) or (seq_map.get(int(seq or 0)) if seq else None)
        if ap_task_id:
            ref = _issue_ref(ap_task_id)
            if ref:
                updates.append((ref, tid))
                src = f"autopilot_tasks.id={ap_task_id}"
            else:
                skipped.append((tid, f"autopilot_tasks.id={ap_task_id} 编码失败"))
        else:
            skipped.append((tid, "关联不上 autopilot 任务行（agent_task_id/event_seq 均无映射）"))
        print(f"  {tid} seq={seq} status={status} repo={repo_key} -> "
              f"{src or 'SKIP'}")

    for tid, why in skipped:
        print(f"  SKIP {tid}: {why}（不硬造，保持空）")

    if not args.apply:
        print(f"\ndry-run: 可回填 {len(updates)} 条，跳过 {len(skipped)} 条。加 --apply 执行。")
        return
    if updates:
        with c:
            c.executemany(
                "UPDATE agent_tasks SET issue_id=? WHERE id=? AND (issue_id IS NULL OR issue_id='')",
                updates)
    print(f"\n回填完成: {len(updates)} 条更新, {len(skipped)} 条跳过。")


if __name__ == "__main__":
    main()
