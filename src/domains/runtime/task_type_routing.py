from __future__ import annotations

import re
from typing import Iterable

from src.kernel.config import log
from src.kernel.agent_roles import ROLE_GENERATOR, ROLE_RELEASER, role_to_legacy, to_role

from src.domains.runtime.pipeline.dispatch_closure import (
    decision_fail,
    decision_from_scene_check,
    decision_proceed,
)

TASK_TYPE_REQUIRED_NODES: dict[str, tuple[str, ...]] = {
    "deploy-verify": (ROLE_RELEASER,),
    "fix": (ROLE_GENERATOR,),
    "release": (ROLE_RELEASER,),
}

TASK_TYPE_LABELS: dict[str, str] = {
    "deploy-verify": "部署验证",
    "fix": "缺陷修复",
    "release": "发布",
}

_PREFIX_RE = re.compile(r"^\s*[\[【]\s*([A-Za-z0-9_-]+)\s*[\]】]")


def task_type_prefix(title: str) -> str:
    m = _PREFIX_RE.match(str(title or ""))
    if not m:
        return ""
    prefix = m.group(1).strip().lower()
    return prefix if prefix in TASK_TYPE_REQUIRED_NODES else ""


def _required_legacy(required: Iterable[str]) -> tuple[str, ...]:
    return tuple(role_to_legacy(to_role(req)) for req in required)


def required_nodes_for_title(title: str) -> tuple[str, ...]:
    return _required_legacy(TASK_TYPE_REQUIRED_NODES.get(task_type_prefix(title), ()))


def _node_id(node: dict) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("id") or node.get("tag") or "").strip()


def scene_nodes(scene_id: str, repo_key: str = "") -> list[dict]:
    if not scene_id:
        return []
    try:
        from src.domains.mgmt.public import get_pipeline_config

        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        return [n for n in (cfg.get("nodes") or []) if isinstance(n, dict)]
    except Exception as e:
        log.warning(f"[task-type-routing] load scene nodes failed "
                    f"scene={scene_id} repo={repo_key}: {e}")
        return []


def _missing_nodes(nodes: Iterable[dict], required: Iterable[str]) -> list[str]:
    present = {to_role(_node_id(n)) for n in nodes}
    return [role_to_legacy(to_role(req)) for req in required
            if to_role(req) not in present]


def check_scene_for_task(title: str, scene_id: str, repo_key: str = "") -> dict:
    prefix = task_type_prefix(title)
    required = TASK_TYPE_REQUIRED_NODES.get(prefix, ())
    out = {
        "ok": True, "prefix": prefix,
        "label": TASK_TYPE_LABELS.get(prefix, ""),
        "required": list(_required_legacy(required)), "missing": [],
        "scene_id": scene_id or "", "scene_found": bool(scene_id),
    }
    if not required:
        return out
    nodes = scene_nodes(scene_id, repo_key)
    out["scene_found"] = bool(nodes)
    if not nodes:
        out["decision"] = decision_from_scene_check(out)
        return out
    missing = _missing_nodes(nodes, required)
    out["missing"] = missing
    out["ok"] = not missing
    out["decision"] = decision_from_scene_check(out)
    return out


def matching_scenes_for_task(title: str, repo_key: str,
                             preferred_scene_id: str = "") -> list[dict]:
    required = TASK_TYPE_REQUIRED_NODES.get(task_type_prefix(title), ())
    if not required:
        return []
    try:
        from src.domains.mgmt.public import get_scenes

        rows = get_scenes(repo_key=repo_key) or []
    except Exception as e:
        log.warning(f"[task-type-routing] list scenes failed repo={repo_key}: {e}")
        return []
    matched: list[dict] = []
    preferred: dict | None = None
    for s in rows:
        sid = str(s.get("id") or "").strip()
        if not sid:
            continue
        nodes = [n for n in (s.get("nodes") or []) if isinstance(n, dict)]
        if _missing_nodes(nodes, required):
            continue
        item = {
            "id": sid,
            "name": s.get("name") or sid,
            "display_name": s.get("display_name") or s.get("name") or sid,
        }
        if preferred_scene_id and sid == preferred_scene_id:
            preferred = item
        else:
            matched.append(item)
    if preferred:
        return [preferred] + matched
    return matched


def select_scene_for_task(title: str, repo_key: str,
                          preferred_scene_id: str = "") -> dict:
    prefix = task_type_prefix(title)
    required = TASK_TYPE_REQUIRED_NODES.get(prefix, ())
    out = {"mode": "preferred", "scene_id": preferred_scene_id or "",
           "prefix": prefix, "required": list(_required_legacy(required)), "matched": []}
    if not required:
        return out
    if preferred_scene_id:
        chk = check_scene_for_task(title, preferred_scene_id, repo_key)
        if chk.get("ok"):
            return out
    candidates = matching_scenes_for_task(title, repo_key, preferred_scene_id)
    out["matched"] = candidates
    if candidates:
        out["mode"] = "auto_routed"
        out["scene_id"] = candidates[0]["id"]
    else:
        out["mode"] = "no_match"
    out["decision"] = (
        decision_proceed("scene_routing") if out["mode"] != "no_match"
        else decision_fail(
            f"任务类型 [{prefix}] 未找到包含节点 {', '.join(_required_legacy(required))} 的场景",
            "scene_routing"))
    return out


def route_echo(title: str, scene_id: str, repo_key: str = "") -> dict:
    nodes = scene_nodes(scene_id, repo_key)
    chk = check_scene_for_task(title, scene_id, repo_key)
    return {
        "scene_id": scene_id or "",
        "node_chain": [_node_id(n) for n in nodes if _node_id(n)],
        "task_prefix": chk.get("prefix", ""),
        "required_nodes": chk.get("required", []),
        "missing_nodes": chk.get("missing", []),
        "constraint_ok": bool(chk.get("ok")),
    }