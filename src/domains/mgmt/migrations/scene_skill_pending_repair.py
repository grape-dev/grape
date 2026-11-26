"""场景技能按名禁个人档：存量 user 档 skill_id 幂等修复（Issue #4040，迁移 202611260015）。

背景：#979 的 backfill 曾按 ``user→repo→official`` 把同名个人档写进场景节点
``skill_id``；#3789 的 202611240002 把这类 id 清掉但未留下「待重选」信号。
本迁移在 202611240002 之后收口（幂等，可重复执行）：

1. 节点 ``skill_id`` 指向 user 档：同名存在 repo/official → 改写为该档并清
   ``skill_pending``；否则清 ``skill_id`` 并置 ``skill_pending=原名``；
2. 节点无 ``skill_id`` 且仅同名 user 档存在（202611240002 已清 id 的历史行）→
   补置 ``skill_pending=原名``；
3. 已收敛到 repo/official 的节点清掉过期 ``skill_pending``。

只改 ``nodes_json``，不删行；连续跑两次结果一致。
``degraded`` 说明：``scene_market`` 的 user 行（repo_key 为空）允许引用本人技能，
不做清除。
"""
from __future__ import annotations

import json

from src.kernel.config import log


def _skill_scope(skill_id: int) -> str:
    if not skill_id:
        return ""
    try:
        from src.domains.mgmt.user.db import get_skill_by_id

        row = get_skill_by_id(int(skill_id))
        return str((row or {}).get("scope") or "")
    except Exception as e:  # noqa: BLE001 - 读失败按未知档处理，不阻断修复
        log.warning(f"202611260015: read skill scope failed (id={skill_id}): {e}")
        return ""


def _resolve_allowed(skill_name: str, repo_key: str, user_id: int = 0,
                     allow_user: bool = False) -> int:
    from src.domains.mgmt.user.db import resolve_skill_id

    return int(resolve_skill_id(skill_name, repo_key=repo_key or "",
                                user_id=user_id if allow_user else 0,
                                allow_user=allow_user) or 0)


def _user_only(skill_name: str, repo_key: str) -> bool:
    """名字是否仅命中 user 档（repo/official 均不存在）。"""
    try:
        from src.domains.mgmt.user.db import get_skill_scope_info

        info = get_skill_scope_info(skill_name, repo_key or "")
        return bool(info.get("found")) and not bool(info.get("matched"))
    except Exception as e:  # noqa: BLE001 - 查询失败按「不处理」保守跳过
        log.warning(f"202611260015: scope lookup failed (name={skill_name}): {e}")
        return False


def _rewrite_nodes(nodes: list, *, repo_key: str, allow_user: bool,
                   user_id: int = 0) -> tuple[bool, dict]:
    stats = {"rewritten": 0, "cleared": 0, "filled": 0, "pending_marked": 0,
             "dangling_cleared": 0}
    changed = False
    for node in nodes or []:
        if not isinstance(node, dict) or node.get("enabled") is False:
            continue
        name = str(node.get("skill") or "").strip()
        if not name:
            continue
        try:
            cur = int(node.get("skill_id") or 0)
        except (TypeError, ValueError):
            cur = 0
        cur_scope = _skill_scope(cur)
        # 悬空 id（技能已删/停用）→ 清 0 后按名重解析，与旧迁移 202611240002 同口径。
        if cur and not cur_scope:
            cur = 0
            node.pop("skill_id", None)
            stats["dangling_cleared"] += 1
            changed = True
        if cur and cur_scope == "user":
            if allow_user:
                continue
            sid = _resolve_allowed(name, repo_key, user_id=user_id,
                                   allow_user=allow_user)
            if sid:
                if int(node.get("skill_id") or 0) != sid:
                    node["skill_id"] = sid
                    stats["rewritten"] += 1
                node.pop("skill_pending", None)
            else:
                node.pop("skill_id", None)
                if node.get("skill_pending") != name:
                    node["skill_pending"] = name
                stats["cleared"] += 1
            changed = True
            continue
        if not cur:
            sid = _resolve_allowed(name, repo_key, user_id=user_id,
                                   allow_user=allow_user)
            if sid:
                node["skill_id"] = sid
                node.pop("skill_pending", None)
                stats["filled"] += 1
                changed = True
            elif not allow_user and _user_only(name, repo_key):
                if node.get("skill_pending") != name:
                    node["skill_pending"] = name
                    stats["pending_marked"] += 1
                    changed = True
            continue
        # 已收敛到 repo/official：清掉过期 pending（若存在）
        if node.pop("skill_pending", None) is not None:
            changed = True
    return changed, stats


def _merge(stats: dict, part: dict) -> None:
    for k, v in part.items():
        stats[k] = stats.get(k, 0) + int(v or 0)


def repair_scene_user_skill_ids(conn=None) -> dict:
    """存量场景 user 档 skill_id 收敛（repo→official 优先 / 清 id + skill_pending）。"""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    report = {"scanned_rows": 0, "updated_rows": 0, "rewritten": 0,
              "cleared": 0, "filled": 0, "pending_marked": 0,
              "dangling_cleared": 0}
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
            log.warning(f"202611260015: scene_market read failed: {e}")
            market_rows = []

        for row_id, repo_key, nodes_json in rows:
            report["scanned_rows"] += 1
            try:
                nodes = json.loads(nodes_json or "[]")
            except Exception as e:  # noqa: BLE001
                log.warning(f"202611260015: bad nodes_json (scene row={row_id}): {e}")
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
                log.warning(f"202611260015: bad nodes_json (market row={row_id}): {e}")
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
        "202611260015 scene skill user-reference repair report: "
        f"scanned_rows={report['scanned_rows']} updated_rows={report['updated_rows']} "
        f"rewritten={report['rewritten']} cleared={report['cleared']} "
        f"filled={report['filled']} pending_marked={report['pending_marked']} "
        f"dangling_cleared={report['dangling_cleared']}")
    return report


def verify_scene_skill_pending(conn=None) -> None:
    """post_check：活跃 repo 场景 / repo 型市场模板节点不得再引用 user 档技能。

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
        log.debug(f"202611260015: scene_market post_check skipped: {e}")
    bad = []
    for table, row_id, repo_key, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:  # noqa: BLE001 - 坏 JSON 已在修复阶段记日志
            log.debug(f"202611260015: bad nodes_json skipped ({table} row={row_id}): {e}")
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
        raise RuntimeError(
            "202611260015 post_check 未收敛：repo 级场景/市场模板仍引用 user 档技能 "
            f"{len(bad)} 处，示例={bad[:5]}")
    log.info("202611260015 post_check 通过：repo 级场景/市场模板节点无 user 档技能")


MIGRATION = {
    "version": "202611260015",
    "name": "scene-skill-user-reference-pending-repair",
    "kind": "backfill",
    "fn": repair_scene_user_skill_ids,
    "domains": ("mgmt",),
    "post_check": verify_scene_skill_pending,
}