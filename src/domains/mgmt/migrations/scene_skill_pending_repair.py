from __future__ import annotations

import json

from src.kernel.config import log

from src.domains.mgmt.migrations.scene_skill_repair_common import (
    merge_stats as _merge,
    rewrite_nodes as _rewrite_nodes_common,
    skill_scope as _skill_scope,
)


def _rewrite_nodes(nodes: list, *, repo_key: str, allow_user: bool,
                   user_id: int = 0) -> tuple[bool, dict]:
    return _rewrite_nodes_common(nodes, repo_key=repo_key, user_id=user_id,
                                 allow_user=allow_user, mark_pending=True)


def repair_scene_user_skill_ids(conn=None) -> dict:
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    report = {"scanned_rows": 0, "updated_rows": 0, "rewritten": 0,
              "cleared": 0, "filled": 0, "pending_marked": 0,
              "dangling_cleared": 0, "user_corrected": 0, "unresolved": 0}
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
            log.warning(f"202611260018: scene_market read failed: {e}")
            market_rows = []

        for row_id, repo_key, nodes_json in rows:
            report["scanned_rows"] += 1
            try:
                nodes = json.loads(nodes_json or "[]")
            except Exception as e:
                log.warning(f"202611260018: bad nodes_json (scene row={row_id}): {e}")
                continue
            if not isinstance(nodes, list) or not nodes:
                continue
            changed, part = _rewrite_nodes(nodes, repo_key=repo_key or "",
                                           allow_user=False)
            _merge(report, part)
            if changed:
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
                log.warning(f"202611260018: bad nodes_json (market row={row_id}): {e}")
                continue
            if not isinstance(nodes, list) or not nodes:
                continue
            allow_user = not (repo_key or "")
            changed, part = _rewrite_nodes(
                nodes, repo_key=repo_key or "", allow_user=allow_user,
                user_id=int(source_user_id or 0))
            _merge(report, part)
            if changed:
                conn.cursor().execute(
                    "UPDATE scene_market SET nodes_json=? WHERE id=?",
                    (json.dumps(nodes, ensure_ascii=False), row_id))
                conn.commit()
                report["updated_rows"] += 1

    log.info(
        "202611260018 scene skill user-reference repair report: "
        f"scanned_rows={report['scanned_rows']} updated_rows={report['updated_rows']} "
        f"rewritten={report['rewritten']} cleared={report['cleared']} "
        f"filled={report['filled']} pending_marked={report['pending_marked']} "
        f"dangling_cleared={report['dangling_cleared']}")
    return report


def verify_scene_skill_pending(conn=None) -> None:
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    rows = [("devops_pipeline_scene",) + tuple(r) for r in (
        c.execute(
            "SELECT id, repo_key, nodes_json FROM devops_pipeline_scene WHERE is_active=1"
        ).fetchall() or [])]
    try:
        rows += [("scene_market",) + tuple(r) for r in (
            c.execute(
                "SELECT id, repo_key, nodes_json FROM scene_market WHERE repo_key IS NOT NULL "
                "AND repo_key<>''"
            ).fetchall() or [])]
    except Exception as e:
        log.debug(f"202611260018: scene_market post_check skipped: {e}")
    bad = []
    for table, row_id, repo_key, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:
            log.debug(f"202611260018: bad nodes_json skipped ({table} row={row_id}): {e}")
            continue
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, dict) or node.get("enabled") is False:
                continue
            try:
                sid = int(node.get("skill_id") or 0)
            except (TypeError, ValueError):
                sid = 0
            if sid and _skill_scope(sid) == "user":
                bad.append((table, row_id, repo_key or "",
                            node.get("id") or node.get("tag") or "",
                            node.get("skill") or "", sid))
    if bad:
        log.warning(
            "202611260018 post_check note：repo 级场景/市场模板存在 user 档显式绑定 "
            f"{len(bad)} 处（#4041 语义合法，仅记录），示例={bad[:5]}")
    log.info("202611260018 post_check 通过：user 档显式绑定按 #4041 口径放行")
