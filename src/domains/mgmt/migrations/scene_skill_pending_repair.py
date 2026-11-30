"""场景技能按名禁个人档：存量 user 档 skill_id 幂等修复（Issue #4040，迁移 202611260018）。

背景：#979 的 backfill 曾按 ``user→repo→official`` 把同名个人档写进场景节点
``skill_id``；#3789 的 202611240002 把这类 id 清掉但未留下「待重选」信号。
本迁移在 202611240002 之后收口（幂等，可重复执行）：

1. 节点 ``skill_id`` 指向 user 档（按名遗留）：同名存在 repo/official → 改写为
   该档并清 ``skill_pending``；否则清 ``skill_id`` 并置 ``skill_pending=原名``。
   **#4041 口径例外**：显式有效绑定（``allow_user=True`` 判定，scene 行保留
   ``user_kept`` 标记）不改写、不清除——合法显式个人绑定必须原样存活；
2. 节点无 ``skill_id`` 且仅同名 user 档存在（202611240002 已清 id 的历史行）→
   补置 ``skill_pending=原名``；
3. 已收敛到 repo/official 的节点清掉过期 ``skill_pending``。

post_check（``verify_scene_skill_pending``）只做 user 档引用计数**告警**，
不阻断启动（#4041：恢复库/导入 dump 场景合法显式绑定在位是正常状态）。

只改 ``nodes_json``，不删行；连续跑两次结果一致。
``degraded`` 说明：``scene_market`` 的 user 行（repo_key 为空）允许引用本人技能，
不做清除。
"""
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
    """新迁移口径：清/改 id 并负责 ``skill_pending`` 语义。"""
    return _rewrite_nodes_common(nodes, repo_key=repo_key, user_id=user_id,
                                 allow_user=allow_user, mark_pending=True)


def repair_scene_user_skill_ids(conn=None) -> dict:
    """存量场景技能 id 收敛：清悬空 id；有效 user 档显式绑定按 #4041 口径保留。"""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    report = {"scanned_rows": 0, "updated_rows": 0, "rewritten": 0,
              "cleared": 0, "filled": 0, "pending_marked": 0,
              "dangling_cleared": 0, "user_corrected": 0, "unresolved": 0}
    # Issue #4040 QA：读全表 + 计算 + 逐行 UPDATE 必须在同一锁窗口内完成，
    # 否则锁外计算期间其它进程写入会被旧的 nodes_json 覆盖（丢失更新）。
    with db_lock:
        c = conn.cursor()
        rows = c.execute(
            "SELECT id, repo_key, nodes_json FROM devops_pipeline_scene WHERE is_active=1"
        ).fetchall() or []
        try:
            market_rows = c.execute(
                "SELECT id, repo_key, source_user_id, nodes_json FROM scene_market"
            ).fetchall() or []
        except Exception as e:  # noqa: BLE001 - 表缺失时跳过市场模板
            log.warning(f"202611260018: scene_market read failed: {e}")
            market_rows = []

        for row_id, repo_key, nodes_json in rows:
            report["scanned_rows"] += 1
            try:
                nodes = json.loads(nodes_json or "[]")
            except Exception as e:  # noqa: BLE001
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
            except Exception as e:  # noqa: BLE001
                log.warning(f"202611260018: bad nodes_json (market row={row_id}): {e}")
                continue
            if not isinstance(nodes, list) or not nodes:
                continue
            # user 市场行（repo_key 为空）允许引用本人技能（沿用旧迁移 source_user_id）。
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
    """post_check：user 档显式绑定按 #4041 口径放行，只做计数告警不阻断启动。

    user 市场行（repo_key 为空）允许引用本人技能，沿用 source_user_id 口径，不校验。
    """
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
    except Exception as e:  # noqa: BLE001 - 表缺失时市场模板不参与判定
        log.debug(f"202611260018: scene_market post_check skipped: {e}")
    bad = []
    for table, row_id, repo_key, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:  # noqa: BLE001 - 坏 JSON 已在修复阶段记日志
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
    # Issue #4041（主人拍板：显式绑定放行口径获胜）：有效 user 档引用是合法显式
    # 绑定，post_check 只计数告警、不再让启动失败；悬空 id 已在修复阶段清零。
    if bad:
        log.warning(
            "202611260018 post_check note：repo 级场景/市场模板存在 user 档显式绑定 "
            f"{len(bad)} 处（#4041 语义合法，仅记录），示例={bad[:5]}")
    log.info("202611260018 post_check 通过：user 档显式绑定按 #4041 口径放行")
