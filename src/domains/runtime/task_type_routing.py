"""任务类型前缀 → 必要节点链约束路由（Issue #6092 B）。

## 背景

建单路由长期只按关键词/智能推荐决定场景，同一个 `[deploy-verify]` 单据会被
路由到不含 sre 节点的场景，落地后必然断链、只能废弃重建。本模块把「任务类型
前缀」显式提升为路由约束：

- `[deploy-verify]` / `[release]` 必须含 `sre` 节点；
- `[fix]` 必须含 `coding` 节点。

约束只对**已知前缀**生效，其余标题保持原有路由；显式 `scene_id` 优先于自动
路由，但显式场景若缺必要节点会被明确拒绝并给出可选场景（不再静默错配）。

本模块只做纯判定（读场景配置），不写库、不派发，供建单入口与测试复用。
"""
from __future__ import annotations

import json
import re
from typing import Iterable

from src.kernel.config import log

# 已知任务类型前缀 → 必要节点 id（顺序即校验提示顺序）。
TASK_TYPE_REQUIRED_NODES: dict[str, tuple[str, ...]] = {
    "deploy-verify": ("sre",),
    "fix": ("coding",),
    "release": ("sre",),
}

# 前缀标签 → 人类可读说明（错误文案/回显使用）。
TASK_TYPE_LABELS: dict[str, str] = {
    "deploy-verify": "部署验证",
    "fix": "缺陷修复",
    "release": "发布",
}

# 支持半角 [] 与全角【】包裹，大小写不敏感；仅匹配标题开头的第一个标签。
_PREFIX_RE = re.compile(r"^\s*[\[【]\s*([A-Za-z0-9_-]+)\s*[\]】]")


def task_type_prefix(title: str) -> str:
    """提取标题开头的任务类型前缀（小写）；无已知前缀返回空串。"""
    m = _PREFIX_RE.match(str(title or ""))
    if not m:
        return ""
    prefix = m.group(1).strip().lower()
    return prefix if prefix in TASK_TYPE_REQUIRED_NODES else ""


def required_nodes_for_title(title: str) -> tuple[str, ...]:
    """返回标题要求的必要节点 id；无约束返回空元组。"""
    return TASK_TYPE_REQUIRED_NODES.get(task_type_prefix(title), ())


def _node_id(node: dict) -> str:
    """节点 id 优先、tag 兜底（与场景派发/节点解析同口径）。"""
    if not isinstance(node, dict):
        return ""
    return str(node.get("id") or node.get("tag") or "").strip()


def scene_nodes(scene_id: str, repo_key: str = "") -> list[dict]:
    """读取场景节点清单；解析失败返回空列表（fail-open，由调用方决定是否拒绝）。"""
    if not scene_id:
        return []
    try:
        from src.domains.mgmt.public import get_pipeline_config

        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        return [n for n in (cfg.get("nodes") or []) if isinstance(n, dict)]
    except Exception as e:  # noqa: BLE001 - 只读判定失败不阻断建单
        log.warning(f"[task-type-routing] load scene nodes failed "
                    f"scene={scene_id} repo={repo_key}: {e}")
        return []


def _missing_nodes(nodes: Iterable[dict], required: Iterable[str]) -> list[str]:
    present = {_node_id(n) for n in nodes}
    return [req for req in required if req not in present]


def check_scene_for_task(title: str, scene_id: str, repo_key: str = "") -> dict:
    """校验场景是否满足标题任务类型的必要节点链。

    返回 ``{ok, prefix, label, required, missing, scene_id, scene_found}``。
    无已知前缀时恒 ``ok=True``（约束只对已知前缀生效）。
    """
    prefix = task_type_prefix(title)
    required = TASK_TYPE_REQUIRED_NODES.get(prefix, ())
    out = {
        "ok": True, "prefix": prefix,
        "label": TASK_TYPE_LABELS.get(prefix, ""),
        "required": list(required), "missing": [],
        "scene_id": scene_id or "", "scene_found": bool(scene_id),
    }
    if not required:
        return out
    nodes = scene_nodes(scene_id, repo_key)
    out["scene_found"] = bool(nodes)
    if not nodes:
        # 场景不存在/未登记：交给既有场景预检处理，本约束不叠加误报。
        return out
    missing = _missing_nodes(nodes, required)
    out["missing"] = missing
    out["ok"] = not missing
    return out


def matching_scenes_for_task(title: str, repo_key: str,
                             preferred_scene_id: str = "") -> list[dict]:
    """返回满足任务类型必要节点链的仓库场景（保证 preferred 优先）。"""
    required = required_nodes_for_title(title)
    if not required:
        return []
    try:
        from src.domains.mgmt.public import get_scenes

        rows = get_scenes(repo_key=repo_key) or []
    except Exception as e:  # noqa: BLE001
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
    """为带任务类型前缀的标题选择满足节点链的场景。

    返回 ``{mode, scene_id, prefix, required, matched}``：
    - 无已知前缀 → 原 preferred（mode=preferred）；
    - preferred 满足 → 原 preferred（mode=preferred）；
    - 否则取首个满足节点链的场景（mode=auto_routed）；
    - 无满足场景 → preferred 不变（mode=no_match，调用方保留原路由并告警）。
    """
    prefix = task_type_prefix(title)
    required = TASK_TYPE_REQUIRED_NODES.get(prefix, ())
    out = {"mode": "preferred", "scene_id": preferred_scene_id or "",
           "prefix": prefix, "required": list(required), "matched": []}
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
    return out


def route_echo(title: str, scene_id: str, repo_key: str = "") -> dict:
    """建单响应回显：实际场景 + 节点链 + 任务类型约束判定。"""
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


def parse_nodes_json(raw) -> list[dict]:
    """把 scene_market.nodes_json 解析为节点清单（兼容已解析 list）。"""
    if isinstance(raw, list):
        return [n for n in raw if isinstance(n, dict)]
    try:
        data = json.loads(raw or "[]")
        return [n for n in data if isinstance(n, dict)] if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []