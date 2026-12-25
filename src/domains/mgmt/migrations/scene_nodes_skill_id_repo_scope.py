from __future__ import annotations

import json

from src.kernel.config import log

from src.domains.mgmt.migrations.scene_skill_repair_common import (
    merge_stats as _merge,
    rewrite_nodes as _rewrite_nodes_common,
    skill_scope as _skill_scope,
)


def _rewrite_nodes(nodes: list, *, repo_key: str, user_id: int = 0,
                   allow_user: bool) -> tuple[bool, dict]:
    return _rewrite_nodes_common(nodes, repo_key=repo_key, user_id=user_id,
                                 allow_user=allow_user, mark_pending=False)


def backfill_scene_nodes_skill_id(conn=None) -> dict:
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    report = {"scanned_rows": 0, "updated_rows": 0, "filled": 0,
              "user_corrected": 0, "dangling_cleared": 0, "unresolved": 0,
              "rewritten": 0, "cleared": 0, "pending_marked": 0}
    with db_lock:
        c = conn.cursor()
        rows = c.execute(
            "SELECT id, repo_key, nodes_json FROM devops_pipeline_scene WHERE is_active=1"
        ).fetchall() or []
        try:
            market_rows = c.execute(
                "SELECT id, repo_key, source_user_id, nodes_json FROM scene_market"
            ).fetchall() or []
        except Exception as e:
            log.warning(f"202611240002: scene_market read failed: {e}")
            market_rows = []

    for row_id, repo_key, nodes_json in rows:
        report["scanned_rows"] += 1
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:
            log.warning(f"202611240002: bad nodes_json (scene row={row_id}): {e}")
            continue
        if not isinstance(nodes, list) or not nodes:
            continue
        changed, part = _rewrite_nodes(nodes, repo_key=repo_key or "",
                                       allow_user=False)
        _merge(report, part)
        if changed:
            with db_lock:
                conn.cursor().execute(
                    "UPDATE devops_pipeline_scene SET nodes_json=? WHERE id=?",
                    (json.dumps(nodes, ensure_ascii=False), row_id))
                conn.commit()
            report["updated_rows"] += 1

    for row_id, repo_key, source_user_id, nodes_json in market_rows:
        report["scanned_rows"] += 1
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:
            log.warning(f"202611240002: bad nodes_json (market row={row_id}): {e}")
            continue
        if not isinstance(nodes, list) or not nodes:
            continue
        allow_user = not (repo_key or "")
        changed, part = _rewrite_nodes(nodes, repo_key=repo_key or "",
                                       user_id=int(source_user_id or 0),
                                       allow_user=allow_user)
        _merge(report, part)
        if changed:
            with db_lock:
                conn.cursor().execute(
                    "UPDATE scene_market SET nodes_json=? WHERE id=?",
                    (json.dumps(nodes, ensure_ascii=False), row_id))
                conn.commit()
            report["updated_rows"] += 1

    log.info(
        "202611240002 scene nodes skill_id backfill report: "
        f"scanned_rows={report['scanned_rows']} updated_rows={report['updated_rows']} "
        f"filled={report['filled']} user_corrected={report['user_corrected']} "
        f"dangling_cleared={report['dangling_cleared']} unresolved={report['unresolved']}")
    return report


def verify_repo_scenes_without_user_skill(conn=None) -> None:
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    bad = []
    rows = conn.cursor().execute(
        "SELECT id, repo_key, nodes_json FROM devops_pipeline_scene WHERE is_active=1"
    ).fetchall() or []
    for row_id, repo_key, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:
            log.debug(f"202611240002: bad nodes_json kept out of post_check (scene row={row_id}): {e}")
            continue
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, dict) or node.get("enabled") is False:
                continue
            try:
                sid = int(node.get("skill_id") or 0)
            except (TypeError, ValueError):
                sid = 0
            if sid and _skill_scope(sid) == "user":
                bad.append((row_id, repo_key or "", node.get("id") or node.get("tag") or "",
                            node.get("skill") or "", sid))
    if bad:
        raise RuntimeError(
            "202611240002 post_check 未收敛：repo 级场景仍引用 user 档技能 "
            f"{len(bad)} 处，示例={bad[:5]}")
    log.info("202611240002 post_check 通过：repo 级场景节点无 user 档技能")


MIGRATION = {
    "version": "202611240002",
    "name": "scene-nodes-skill-id-repo-scope",
    "kind": "backfill",
    "fn": backfill_scene_nodes_skill_id,
    "domains": ("mgmt",),
    "post_check": verify_repo_scenes_without_user_skill,
}
