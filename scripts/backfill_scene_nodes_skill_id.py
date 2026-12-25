#!/usr/bin/env python3
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from src.kernel.session_manager import db, db_lock

_SCENE_SQL = ("SELECT id, scene_id, repo_key, nodes_json, COALESCE(created_by, '') "
              "FROM devops_pipeline_scene")
_MARKET_SQL = ("SELECT id, name, COALESCE(repo_key, ''), nodes_json, "
               "COALESCE(source_user_id, 0) FROM scene_market")


def _uid_of_username(username: str) -> int:
    if not username:
        return 0
    try:
        from src.domains.mgmt.public import account_id_by_username_ci_any
        return int(account_id_by_username_ci_any(username) or 0)
    except Exception:
        return 0


def _skill_scope(skill_id: int) -> str:
    try:
        from src.domains.mgmt.public import get_skill_by_id
        _sk = get_skill_by_id(skill_id) or {}
        return str(_sk.get("scope") or "unknown")
    except Exception:
        return "unknown"


def _scan_row(table: str, row_id: int, ident: str, repo_key: str, uid: int,
              nodes_json: str) -> tuple:
    from src.domains.mgmt.user.db import resolve_skill_id
    from src.api.scene_skill_scope import repo_owner_uid
    try:
        nodes = json.loads(nodes_json or "[]")
    except Exception as e:
        print(f"[skip] {table} id={row_id} bad nodes_json: {e}", file=sys.stderr)
        return False, None, []
    if not isinstance(nodes, list):
        return False, None, []
    _uids = []
    for _u in (int(uid or 0), int(repo_owner_uid(repo_key or "") or 0)):
        if _u and _u not in _uids:
            _uids.append(_u)
    changed = False
    candidates = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        name = str(n.get("skill") or "").strip()
        if not name or n.get("skill_id"):
            continue
        sid = int(resolve_skill_id(name, repo_key=repo_key or "",
                                   user_id=0, allow_user=False) or 0)
        if not sid:
            for _u in (_uids or [0]):
                _cand = int(resolve_skill_id(name, repo_key=repo_key or "",
                                             user_id=_u, allow_user=True) or 0)
                if _cand and _skill_scope(_cand) == "user":
                    sid = _cand
                    break
        candidates.append({"table": table, "row_id": row_id, "scene": ident,
                           "repo_key": repo_key, "tag": n.get("tag") or "",
                           "skill": name, "resolved_skill_id": sid,
                           "scope": _skill_scope(sid) if sid else ""})
        if sid:
            n["skill_id"] = sid
            changed = True
    return changed, nodes, candidates


def collect() -> tuple:
    candidates = []
    pending = []
    with db_lock:
        c = db.cursor()
        rows = []
        for table, sql in (("devops_pipeline_scene", _SCENE_SQL),
                           ("scene_market", _MARKET_SQL)):
            try:
                c.execute(sql)
                for r in c.fetchall() or []:
                    rows.append((table, r))
            except Exception as e:
                print(f"[skip] {table} read failed: {e}", file=sys.stderr)
    for table, r in rows:
        if table == "devops_pipeline_scene":
            row_id, ident, repo_key, nodes_json, created_by = r
            uid = _uid_of_username(created_by)
        else:
            row_id, ident, repo_key, nodes_json, source_user_id = r
            uid = int(source_user_id or 0)
        changed, nodes, cand = _scan_row(table, row_id, ident, repo_key or "", uid,
                                         nodes_json)
        candidates.extend(cand)
        if changed and nodes is not None:
            pending.append((table, row_id,
                            json.dumps(nodes, ensure_ascii=False)))
    return candidates, pending


def apply(pending: list) -> int:
    sql = {"devops_pipeline_scene": "UPDATE devops_pipeline_scene SET nodes_json=? WHERE id=?",
           "scene_market": "UPDATE scene_market SET nodes_json=? WHERE id=?"}
    affected = 0
    with db_lock:
        c = db.cursor()
        for table, row_id, nodes_json in pending:
            try:
                c.execute(sql[table], (nodes_json, row_id))
                affected += 1
            except Exception as e:
                print(f"[fail] {table} id={row_id}: {e}", file=sys.stderr)
        db.commit()
    return affected


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Issue #3914 backfill scene node skill_id (default dry-run)")
    parser.add_argument("--apply", action="store_true", help="write back; default dry-run")
    parser.add_argument("--json", action="store_true", help="output candidate list as JSON")
    args = parser.parse_args()

    candidates, pending = collect()
    unresolved = [c for c in candidates if not c["resolved_skill_id"]]
    if args.json:
        print(json.dumps({"candidates": candidates,
                          "rows_to_update": len(pending),
                          "would_update": sum(1 for c in candidates
                                              if c["resolved_skill_id"]),
                          "unresolved": len(unresolved)},
                         ensure_ascii=False, indent=2))
    else:
        print(f"{'table':<24} {'row':>6}  {'scene':<28} {'tag':<8} {'skill':<28} "
              f"{'skill_id':>8}  scope")
        for c in candidates:
            print(f"{c['table']:<24} {c['row_id']:>6}  {str(c['scene'])[:28]:<28} "
                  f"{str(c['tag'])[:8]:<8} {str(c['skill'])[:28]:<28} "
                  f"{c['resolved_skill_id']:>8}  {c['scope']}")
        print(f"\n合计: 候选 {len(candidates)} 节点 / 可回填 "
              f"{sum(1 for c in candidates if c['resolved_skill_id'])} / "
              f"解析不到 {len(unresolved)} / 待写行 {len(pending)}")
    if not args.apply:
        print("dry-run：以上仅为对照清单，确认后加 --apply 执行回填。")
        return 0
    affected = apply(pending)
    print(f"已回填 {affected} 行（幂等：可重复执行）。")
    _re_candidates, left_pending = collect()
    left_unresolved = [c for c in _re_candidates if not c["resolved_skill_id"]]
    if left_pending:
        print(f"[warn] 回填后仍有 {len(left_pending)} 行待写（部分行写失败/并发写入），"
              f"请按 stderr 的 [fail] 行复核后重跑 --apply；已写行不回滚（幂等可重跑）。",
              file=sys.stderr)
        return 1
    print(f"校验：回填后待写行 0（解析不到 {len(left_unresolved)} 个节点保持原样）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
