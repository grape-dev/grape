"""场景技能收敛共用口径（Issue #4040）。

202611240002（旧迁移）与 202611260018（新迁移）都要把 repo 级场景/市场模板
节点的 user 档 ``skill_id`` 收敛到 repo/official。此前两份各自维护
``_skill_scope`` / ``_resolve_scope`` / ``_rewrite_nodes`` 副本，口径演进时容易
只改一处（QA 复审判断项）。这里抽出单一实现，两个迁移只保留各自的数据遍历与
「是否补 ``skill_pending``」策略。
"""
from __future__ import annotations

from src.kernel.config import log


def skill_scope(skill_id: int) -> str:
    """返回 skill 的档位（user/repo/official）；读失败/不存在 → 空串。"""
    if not skill_id:
        return ""
    try:
        from src.domains.mgmt.user.db import get_skill_by_id

        row = get_skill_by_id(int(skill_id))
        return str((row or {}).get("scope") or "")
    except Exception as e:  # noqa: BLE001 - 读失败按未知档处理，不阻断收敛
        log.warning(f"scene-skill-repair: read skill scope failed (id={skill_id}): {e}")
        return ""


def resolve_scene_skill_id(skill_name: str, repo_key: str, user_id: int = 0,
                           allow_user: bool = False) -> int:
    """场景语境的按名解析（默认只认 repo→official）。"""
    from src.domains.mgmt.user.db import resolve_skill_id

    return int(resolve_skill_id(skill_name, repo_key=repo_key or "",
                                user_id=user_id if allow_user else 0,
                                allow_user=allow_user) or 0)


def user_only_skill(skill_name: str, repo_key: str) -> bool:
    """名字是否仅命中 user 档（repo/official 均不存在）。"""
    try:
        from src.domains.mgmt.user.db import get_skill_scope_info

        info = get_skill_scope_info(skill_name, repo_key or "")
        return bool(info.get("found")) and not bool(info.get("matched"))
    except Exception as e:  # noqa: BLE001 - 查询失败按「不处理」保守跳过
        log.warning(f"scene-skill-repair: scope lookup failed (name={skill_name}): {e}")
        return False


def merge_stats(stats: dict, part: dict) -> None:
    for k, v in part.items():
        stats[k] = stats.get(k, 0) + int(v or 0)


def rewrite_nodes(nodes: list, *, repo_key: str, allow_user: bool,
                  user_id: int = 0, mark_pending: bool = True) -> tuple[bool, dict]:
    """收敛单行 nodes_json 的技能 id。

    ``mark_pending``：True（新迁移 202611260018）在无法改绑 repo/official 时写
    ``skill_pending=原名``；False（已发布迁移 202611240002）只清 id，pending 语义
    全部交给新迁移，避免已盖章库与全新库行为分叉。
    """
    stats = {"rewritten": 0, "cleared": 0, "filled": 0, "pending_marked": 0,
             "dangling_cleared": 0, "user_corrected": 0, "unresolved": 0}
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
        cur_scope = skill_scope(cur)
        # 悬空 id（技能已删/停用）→ 清 0 后按名重解析，与旧迁移 202611240002 同口径。
        if cur and not cur_scope:
            cur = 0
            node.pop("skill_id", None)
            stats["dangling_cleared"] += 1
            changed = True
        if cur and cur_scope == "user":
            if allow_user:
                continue
            stats["user_corrected"] += 1
            sid = resolve_scene_skill_id(name, repo_key, user_id=user_id,
                                         allow_user=False)
            if sid:
                if int(node.get("skill_id") or 0) != sid:
                    node["skill_id"] = sid
                    stats["filled"] += 1
                    stats["rewritten"] += 1
                node.pop("skill_pending", None)
            else:
                node.pop("skill_id", None)
                stats["unresolved"] += 1
                if mark_pending:
                    if node.get("skill_pending") != name:
                        node["skill_pending"] = name
                    stats["cleared"] += 1
            changed = True
            continue
        if not cur:
            sid = resolve_scene_skill_id(name, repo_key, user_id=user_id,
                                         allow_user=allow_user)
            if sid:
                if int(node.get("skill_id") or 0) != sid:
                    node["skill_id"] = sid
                    stats["filled"] += 1
                    changed = True
                if mark_pending and node.pop("skill_pending", None) is not None:
                    changed = True
            elif not allow_user and user_only_skill(name, repo_key):
                if mark_pending and node.get("skill_pending") != name:
                    node["skill_pending"] = name
                    stats["pending_marked"] += 1
                    changed = True
            continue
        # 已收敛到 repo/official：仅新迁移负责清掉过期 pending。
        if mark_pending and node.pop("skill_pending", None) is not None:
            changed = True
    return changed, stats
