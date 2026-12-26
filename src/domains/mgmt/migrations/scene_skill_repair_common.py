from __future__ import annotations

from src.kernel.config import log


def skill_scope(skill_id: int) -> str:
    if not skill_id:
        return ""
    try:
        from src.domains.mgmt.user.db import get_skill_by_id

        row = get_skill_by_id(int(skill_id))
        return str((row or {}).get("scope") or "")
    except Exception as e:
        log.warning(f"scene-skill-repair: read skill scope failed (id={skill_id}): {e}")
        return ""


def resolve_scene_skill_id(skill_name: str, repo_key: str, user_id: int = 0,
                           allow_user: bool = False) -> int:
    from src.domains.mgmt.user.db import resolve_skill_id

    return int(resolve_skill_id(skill_name, repo_key=repo_key or "",
                                user_id=user_id if allow_user else 0,
                                allow_user=allow_user) or 0)


def user_only_skill(skill_name: str, repo_key: str) -> bool:
    try:
        from src.domains.mgmt.user.db import get_skill_scope_info

        info = get_skill_scope_info(skill_name, repo_key or "")
        return bool(info.get("found")) and not bool(info.get("matched"))
    except Exception as e:
        log.warning(f"scene-skill-repair: scope lookup failed (name={skill_name}): {e}")
        return False


def merge_stats(stats: dict, part: dict) -> None:
    for k, v in part.items():
        stats[k] = stats.get(k, 0) + int(v or 0)


def rewrite_nodes(nodes: list, *, repo_key: str, allow_user: bool,
                  user_id: int = 0, mark_pending: bool = True) -> tuple[bool, dict]:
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
        if cur and not cur_scope:
            cur = 0
            node.pop("skill_id", None)
            stats["dangling_cleared"] += 1
            changed = True
        if cur and cur_scope == "user":
            if allow_user:
                continue
            stats["user_kept"] = stats.get("user_kept", 0) + 1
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
        if mark_pending and node.pop("skill_pending", None) is not None:
            changed = True
    return changed, stats
