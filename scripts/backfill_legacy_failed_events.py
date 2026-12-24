#!/usr/bin/env python3
import argparse
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "sessions.db"))

from src.kernel.session_manager import db, db_lock

LEGACY_REASON = "[legacy] 历史失败事件未记录原因（#476 存量标记）"


def _candidate_rows(repo=""):
    sql = ("SELECT seq, payload FROM events WHERE status='failed' "
           "AND (result IS NULL OR TRIM(result)='') AND result NOT LIKE '[legacy]%'")
    params: list = []
    if repo:
        sql += " AND repo_key=?"
        params.append(repo)
    with db_lock:
        c = db.cursor()
        c.execute(sql + " ORDER BY seq", params)
        return c.fetchall()


def main():
    ap = argparse.ArgumentParser(description="标记存量空 result failed 事件为 legacy")
    ap.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    ap.add_argument("--repo", default="", help="限定仓库 repo_key（如 gitcode:owner/repo）")
    args = ap.parse_args()

    rows = _candidate_rows(args.repo)
    print(f"[#476] 候选空 result failed 事件：{len(rows)} 条"
          + (f"（repo={args.repo}）" if args.repo else "（全部仓库）"))
    if not args.apply:
        print("[#476] dry-run 模式，未写入。加 --apply 实际标记。")
        return 0

    ts = datetime.now(timezone.utc).isoformat()
    marked = 0
    with db_lock:
        c = db.cursor()
        for seq, payload_raw in rows:
            payload = {}
            try:
                payload = json.loads(payload_raw or "{}") if payload_raw else {}
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                payload = {}
            if payload.get("_legacy_fail"):
                continue
            payload["_legacy_fail"] = True
            payload["_legacy_marked_at"] = ts
            c.execute(
                "UPDATE events SET result=?, payload=?, exit_code=COALESCE(exit_code, 1), "
                "completed_at=COALESCE(NULLIF(completed_at,''), ?) WHERE seq=?",
                (LEGACY_REASON, json.dumps(payload, ensure_ascii=False), ts, seq))
            marked += 1
        db.commit()
    print(f"[#476] 已标记 {marked} 条 legacy（原因：{LEGACY_REASON}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
