
from __future__ import annotations

from typing import Optional

REASON_NOT_IN_SCENE = "not_in_scene"
REASON_NODE_DISABLED = "node_disabled"
REASON_SKILL_UNRESOLVABLE = "skill_unresolvable"


def _attach_node_scope_checks(nodes: list, repo_key: str,
                             scene_id: str = "", operator_id="",
                             cache: dict | None = None) -> list:
    result = []
    _cache: dict = cache if cache is not None else {}
    for node in nodes or []:
        if not isinstance(node, dict):
            result.append(node)
            continue
        item = dict(node)
        item.update(_node_scope_check(node, repo_key, scene_id,
                                      operator_id=operator_id, cache=_cache))
        result.append(item)
    return result


def _node_scope_suggestion(result: dict) -> str:
    if result.get("ok"):
        return ""
    from src.api.scene_skill_scope import format_rebind_hint
    _scope = result.get("skill_scope") or result.get("actual_scope") or ""
    _parts = []
    if _scope == "user":
        _parts.append("将技能 scope 调整为 repo")
    _parts.append(format_rebind_hint(
        result.get("rebind_candidates"),
        fallback="改绑已存在的 repo 或 official 级技能"))
    _parts.append("在场景编辑中显式选择技能以落 skill_id")
    return "；".join(_parts)


def _node_scope_check(node: dict, repo_key: str, scene_id: str = "",
                     cache: dict | None = None, operator_id="") -> dict:
    from src.api.scene_skill_scope import evaluate
    result = evaluate(node, repo_key, "repo", scene_id=scene_id,
                      operator_id=operator_id, on_transient="allow",
                      cache=cache)
    _node_soul = str(node.get("soul") or "").strip()
    if not str(node.get("skill") or "").strip() and _node_soul:
        result = dict(result)
        result["ok"] = True
        result["reason"] = "节点使用自定义 Soul，无技能绑定"
        result["source"] = "soul"
    _scope = result.get("skill_scope")
    if _scope is None:
        _scope = result.get("actual_scope") or ""
    _owner = result.get("owner")
    if _owner is None:
        _owner = result.get("owner_id") or ""
    _is_user = result.get("is_user_skill")
    if _is_user is None:
        _is_user = _scope == "user"
    return {
        "resolvable": bool(result["ok"]),
        "skill_scope": _scope,
        "skill_owner": _owner,
        "is_user_skill": _is_user,
        "scope_check": {
            "ok": bool(result["ok"]),
            "skill": result.get("skill") or "",
            "actual_scope": _scope,
            "skill_scope": _scope,
            "owner": _owner,
            "is_user_skill": _is_user,
            "expected_scope": result.get("expected_scope") or "repo",
            "reason": result.get("reason") or "",
            "source": result.get("source") or "",
            "suggestion": _node_scope_suggestion(result),
            "rebind_candidates": list(result.get("rebind_candidates") or []),
        },
    }


def dispatchable_roles(node) -> list:
    from src.api.pipeline_constants import DISPATCHABLE_AGENTS
    if not isinstance(node, dict):
        return []
    roles: list = []
    for name in (node.get("id"), node.get("tag")):
        role = str(name or "").strip()
        if role and role in DISPATCHABLE_AGENTS and role not in roles:
            roles.append(role)
    return roles


def node_dispatch_names(node) -> list:
    names = dispatchable_roles(node)
    if isinstance(node, dict):
        nid = str(node.get("id") or "").strip()
        if nid and nid not in names:
            names.append(nid)
    return names


def empty_scene_targets(scene_id: str) -> dict:
    return {"scene_id": scene_id, "cfg": None, "nodes": [],
            "available_nodes": [], "valid_targets": [],
            "target_reasons": {}}


def resolve_scene_targets(scene_id: str, repo_key: str = "",
                          cfg: Optional[dict] = None, operator_id="") -> dict:
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    if cfg is None:
        cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if not cfg:
        return empty_scene_targets(scene_id)
    resolved_id = cfg.get("scene_id") or scene_id
    nodes = _attach_node_scope_checks(cfg.get("nodes") or [], repo_key,
                                     scene_id=resolved_id,
                                     operator_id=operator_id)
    available_nodes: list = []
    valid_targets: list = []
    target_reasons: dict = {}
    for item in nodes:
        if not isinstance(item, dict):
            continue
        roles = dispatchable_roles(item)
        if not roles:
            continue
        enabled = item.get("enabled", True) is not False
        resolvable = bool(item.get("resolvable"))
        if enabled and resolvable:
            available_nodes.append(item)
            for role in roles:
                if role not in valid_targets:
                    valid_targets.append(role)
            continue
        reason = REASON_NODE_DISABLED if not enabled else REASON_SKILL_UNRESOLVABLE
        for role in roles:
            target_reasons[role] = reason
    return {"scene_id": resolved_id, "cfg": cfg, "nodes": nodes,
            "available_nodes": available_nodes,
            "valid_targets": valid_targets, "target_reasons": target_reasons}
