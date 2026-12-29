from __future__ import annotations

import re

from src.kernel.agent_roles import DEPLOY_TARGET, role_to_legacy, to_role

__all__ = [
    "REJECT_FORWARD_SKIP",
    "compute_skipped_nodes",
    "collect_node_terminal_states",
    "is_deploy_class",
    "is_legal_forward_skip",
    "attach_skipped_nodes",
    "build_skipped_nodes_notice",
]

ROUND_BOUNDARY_EVENT_TYPES = ("issue_opened",)

NODE_TERMINAL_STATUSES = ("completed", "running")

_TERMINAL_SCAN_PAGE = 500

SKIPPED_NODES_FIELD = "skipped_nodes"

_DEPLOY_CLASS_PATTERNS = (
    re.compile(r"(?<![a-z0-9_-])deploy(?:ment)?(?![a-z0-9_])"),
    re.compile(
        r"(?<![a-z0-9_-])release(?![a-z0-9_]|[-\s]*(?:notes?|说明|备注))"),
    re.compile(r"(?<![a-z0-9_-])publish(?![a-z0-9_])"),
    re.compile(r"发布(?![说明备注])"),
    re.compile(r"部署"),
    re.compile(r"上线"),
)

DEPLOY_TARGET_AGENTS = tuple(role_to_legacy(r) for r in sorted(DEPLOY_TARGET))

REJECT_FORWARD_SKIP = False


def _node_ids(nodes) -> list:
    ids = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        _id = str(node.get("id") or "").strip()
        if _id:
            ids.append(_id)
    return ids


def _declared_skips(nodes, node_id: str) -> set:
    for node in nodes or []:
        if isinstance(node, dict) and str(node.get("id") or "").strip() == node_id:
            declared = node.get("skip") or []
            if isinstance(declared, str):
                declared = [declared]
            return {str(x).strip() for x in declared if str(x).strip()}
    return set()


def compute_skipped_nodes(nodes, current_stage: str, target_agent: str,
                          terminal_nodes=None) -> list:
    ids = _node_ids(nodes)
    current = str(current_stage or "").strip()
    target = str(target_agent or "").strip()
    if not ids or not current or not target or current == target:
        return []
    if current not in ids or target not in ids:
        return []
    current_idx, target_idx = ids.index(current), ids.index(target)
    if target_idx <= current_idx:
        return []
    declared = _declared_skips(nodes, current)
    terminal = {str(n).strip() for n in (terminal_nodes or set()) if str(n).strip()}
    return [nid for nid in ids[current_idx + 1:target_idx]
            if nid not in declared and nid not in terminal]


def _latest_round_boundary_seq(repo_key: str, issue_id: str) -> int:
    from src.domains.runtime.event_store import get_events

    rows = get_events(repo_key, issue_id=issue_id,
                      event_types=ROUND_BOUNDARY_EVENT_TYPES, limit=1) or []
    return int(rows[0].get("seq") or 0) if rows else 0


def collect_node_terminal_states(repo_key: str, issue_number) -> set:
    out: set = set()
    num = str(issue_number or "").lstrip("#")
    if not repo_key or not num:
        return out
    issue_id = f"#{num}"
    try:
        from src.domains.runtime.event_store import get_events

        boundary = _latest_round_boundary_seq(repo_key, issue_id)
        events: list = []
        offset = 0
        while True:
            page = get_events(repo_key, issue_id=issue_id,
                              status=NODE_TERMINAL_STATUSES, after_seq=boundary,
                              limit=_TERMINAL_SCAN_PAGE, offset=offset) or []
            if not page:
                break
            events.extend(page)
            if len(page) < _TERMINAL_SCAN_PAGE:
                break
            offset += len(page)
    except Exception as e:
        from src.kernel.config import log

        log.debug(f"A2A #6455: collect node terminal states failed "
                  f"repo={repo_key} issue={issue_id}: {e}")
        return out
    for evt in events:
        if not isinstance(evt, dict):
            continue
        node = str(evt.get("agent_type") or "").strip()
        status = str(evt.get("status") or "").strip().lower()
        if node and status in NODE_TERMINAL_STATUSES:
            out.add(node)
    return out


def is_deploy_class(labels, issue_title: str = "") -> bool:
    tokens: list = []
    for item in labels or []:
        tokens.append(str(item or "").lower())
    if str(issue_title or "").strip():
        tokens.append(str(issue_title).lower())
    for token in tokens:
        for pattern in _DEPLOY_CLASS_PATTERNS:
            if pattern.search(token):
                return True
    return False


def is_legal_forward_skip(nodes, current_stage: str, target_agent: str,
                          labels=(), issue_title: str = "") -> bool:
    ids = _node_ids(nodes)
    current = str(current_stage or "").strip()
    target = str(target_agent or "").strip()
    if not ids or not current or not target or current == target:
        return False
    if current not in ids or target not in ids:
        return False
    current_idx, target_idx = ids.index(current), ids.index(target)
    if target_idx <= current_idx:
        return False
    if target_idx == current_idx + 1:
        return False
    declared = _declared_skips(nodes, current)
    intervening = [nid for nid in ids[current_idx + 1:target_idx]
                   if nid not in declared]
    if not intervening:
        return True
    if to_role(target) in DEPLOY_TARGET and is_deploy_class(labels, issue_title):
        return True
    return False


def attach_skipped_nodes(payload: dict, skipped_nodes) -> dict:
    out = dict(payload or {})
    cleaned = [str(n).strip() for n in (skipped_nodes or []) if str(n).strip()]
    if cleaned:
        out[SKIPPED_NODES_FIELD] = cleaned
    return out


def build_skipped_nodes_notice(issue_number, target_agent: str,
                               skipped_nodes, scene_id: str = "",
                               seq: int = 0) -> str:
    cleaned = [str(n).strip() for n in (skipped_nodes or []) if str(n).strip()]
    if not cleaned:
        return ""
    target = str(target_agent or "").strip()
    scene_part = f"（场景 `{scene_id}`）" if str(scene_id or "").strip() else ""
    nodes_part = " → ".join(cleaned)
    seq_line = ""
    if int(seq or 0) > 0:
        seq_line = (
            f"- 截至 seq={int(seq)} 的快照，后续节点完成情况请以评论链为准。\n\n")
    return (
        f"⚠️ A2A 前向跳步提醒{scene_part}：本次交办直接派给 `{target}`，"
        f"跳过了中间节点 `{nodes_part}`。\n\n"
        f"- 被跳过的节点本轮未执行，其结论/产物不会出现在事件链上；\n"
        f"- 跳步已被如实标注在事件 payload 的 `skipped_nodes` 上，"
        f"回滚/重派路径不受影响；\n"
        f"{seq_line}"
        f"- 如需补齐，请对 `{target}` 之前被跳过的节点单独发起 A2A，"
        f"或待平台决策后启用前向越站拒绝（Spec 案 1）。\n\n"
        f"_Issue #{issue_number} · auto reported by grape A2A_\n"
    )
