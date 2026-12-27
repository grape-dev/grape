#!/usr/bin/env python3
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.session_manager import db, db_lock

REPORT_TAG = "1011-autopilot-upgrade"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ids(raw) -> list:
    try:
        v = json.loads(raw) if raw else []
        return [int(x) for x in v if str(x).strip().lstrip("-").isdigit()]
    except Exception:
        return []


def _parse_uids(raw) -> list:
    try:
        v = json.loads(raw) if raw else []
        return [str(x) for x in v if str(x).strip()]
    except Exception:
        return []


def _history_uid_map(c, dangling_ids: set) -> "dict | None":
    try:
        rows = c.execute("SELECT pool_engine_ids, pool_engine_uids FROM agent_tasks "
                         "WHERE pool_engine_ids != '' AND pool_engine_uids != ''").fetchall()
    except Exception:
        return None
    hist = {}
    for ids_raw, uids_raw in rows:
        ids, uids = _parse_ids(ids_raw), _parse_uids(uids_raw)
        if len(ids) != len(uids):
            continue
        for rid, uid in zip(ids, uids):
            if rid not in dangling_ids or not uid or len(uid) < 32 or "-" not in uid:
                continue
            hist.setdefault(rid, {})
            hist[rid][uid] = hist[rid].get(uid, 0) + 1
    return hist


def scan() -> dict:
    result = {"scanned_at": _now_iso(), "upgradable": [], "dangling": [],
              "already_uid": 0, "pure_config": 0}
    with db_lock:
        c = db.cursor()
        rows = c.execute("SELECT id, engine_runtime_ids, engine_runtime_uids "
                         "FROM autopilot_tasks").fetchall()
        uid_map = {r[0]: r[1] for r in
                   c.execute("SELECT id, engine_uid FROM agent_runtimes").fetchall()
                   if r[1]}
    for tid, ids_raw, uids_raw in rows:
        uids = _parse_uids(uids_raw)
        if uids:
            result["already_uid"] += 1
            continue
        ids = _parse_ids(ids_raw)
        if not ids:
            result["pure_config"] += 1
            continue
        resolved, dangling = [], []
        for rid in ids:
            uid = uid_map.get(rid)
            (resolved.append(uid) if uid else dangling.append(rid))
        if not dangling:
            result["upgradable"].append({"task_id": tid, "ids": ids, "uids": resolved})
            continue
        with db_lock:
            c = db.cursor()
            hist = _history_uid_map(c, set(dangling))
        recovered, unrecovered = {}, []
        for rid in dangling:
            cand = (hist or {}).get(rid) or {}
            if len(cand) == 1:
                recovered[rid] = next(iter(cand))
            else:
                unrecovered.append({
                    "id": rid,
                    "reason": "conflict" if len(cand) > 1 else
                              ("history_missing" if hist is None or not cand else "none"),
                    "candidates": cand,
                })
        if unrecovered:
            result["dangling"].append({
                "task_id": tid, "ids": ids, "dangling_ids": dangling,
                "resolved_uids": resolved, "recovered": recovered,
                "unrecovered": unrecovered,
                "recover": "partial" if recovered else
                           ("no_history" if hist is None or not hist else "failed"),
            })
        else:
            all_uids = resolved + [recovered[rid] for rid in dangling]
            result["upgradable"].append({"task_id": tid, "ids": ids, "uids": all_uids,
                                         "source": "history",
                                         "recovered_ids": dangling})
    _write_report(result)
    if result["dangling"]:
        print(f"[Issue #1011] dangling engine ids not upgraded: "
              f"{json.dumps(result['dangling'], ensure_ascii=False)}", file=sys.stderr)
    return result


def apply(upgradable: list) -> int:
    n = 0
    with db_lock:
        c = db.cursor()
        for item in upgradable or []:
            uids = json.dumps(item.get("uids") or [])
            c.execute("UPDATE autopilot_tasks SET engine_runtime_uids=?, "
                      "engine_runtime_ids='' WHERE id=?", (uids, item["task_id"]))
            n += c.rowcount
        db.commit()
    return n


def _report_path() -> str:
    try:
        main = [r for r in db.execute("PRAGMA database_list").fetchall() if r[1] == "main"]
        db_file = (main[0][2] or "") if main else ""
    except Exception:
        db_file = ""
    if not db_file or db_file == ":memory:":
        return ""
    return f"{db_file}.{REPORT_TAG}-report.json"


def _write_report(result: dict) -> str:
    path = _report_path()
    if not path:
        return ""
    try:
        payload = {"generated_at": _now_iso(), "issue": REPORT_TAG, "report": result}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return path
    except Exception as e:
        print(f"[Issue #1011] 升格报告落盘失败（不阻断）: {e}", file=sys.stderr)
        return ""


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    result = scan()
    report_file = _report_path()
    print(f"[Issue #1011] scan: already_uid={result['already_uid']} "
          f"upgradable={len(result['upgradable'])} dangling={len(result['dangling'])} "
          f"pure_config={result['pure_config']} report={report_file or '(skipped)'}")
    if dry_run:
        return 0
    n = apply(result["upgradable"])
    print(f"[Issue #1011] upgraded tasks: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
