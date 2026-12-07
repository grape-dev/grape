"""carried_context → 实现仓库解析（Issue #4996）。

三处入口（A2A 事件、Issue 卡片、会话任务）此前各写一份「读取
carried_context 里的 target_repo_key」逻辑，且都用 ``card[10]`` 位置索引
取列；issue_card_row 列序一变即三处同时静默返回空。此处收敛为单一解析点，
调用方改为具名查询 ``issue_carried_context_row``，不再按下标取列。
"""

from __future__ import annotations

import json
from typing import Any, Optional


def _as_mapping(payload: Optional[Any]) -> dict:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def parse_implementation_repo(carried: Optional[Any]) -> dict:
    """把 carried_context 映射解析为实现仓库。

    返回 ``{"repo_key", "target", "branch"}``；无法解析时返回空 dict。
    """
    carried = _as_mapping(carried)
    if not carried:
        return {}
    rk = (carried.get("target_repo_key")
          or carried.get("target_repository")
          or carried.get("implementation_repository") or "")
    if not isinstance(rk, str):
        return {}
    rk = rk.strip()
    if not rk or "/" not in rk:
        return {}
    from src.kernel.repo_key import to_repo_key
    return {"repo_key": to_repo_key(rk), "target": True,
            "branch": str(carried.get("target_branch") or "")}


def implementation_repo_from_event(evt: Optional[dict]) -> dict:
    """从事件体取 carried_context 再解析实现仓库。"""
    if not isinstance(evt, dict):
        return {}
    carried = evt.get("carried_context")
    if carried is None:
        payload = evt.get("payload")
        if isinstance(payload, dict):
            carried = payload.get("carried_context")
    return parse_implementation_repo(carried)