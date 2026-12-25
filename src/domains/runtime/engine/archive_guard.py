from __future__ import annotations

import json

from src.kernel.config import log

_UNFINISHED_TASK_STATES = ("queued", "dispatched", "running", "pending_self_report")


def _contains_rid(eids, runtime_id: int) -> bool:
    if not isinstance(eids, (list, tuple)):
        return False
    for value in eids:
        try:
            if int(value) == int(runtime_id):
                return True
        except (TypeError, ValueError):
            if str(value or "").strip() == str(runtime_id):
                return True
    return False


def runtime_archive_block_reason(c, runtime_id: int) -> str:
    rid = int(runtime_id or 0)
    if rid <= 0:
        return "invalid_runtime_id"
    try:
        from src.domains.mgmt import public as _mgmt_public
        bindings = _mgmt_public.list_active_scene_bindings()
    except Exception as exc:
        log.warning(f"archive_guard scene reference query failed runtime={rid}: {exc}")
        return "reference_query_failed_scene"
    for row in (bindings or []):
        nodes_str = row[3] if len(row) > 3 else ""
        try:
            nodes = json.loads(nodes_str or "[]") if isinstance(nodes_str, str) else (nodes_str or [])
        except (TypeError, ValueError) as exc:
            log.debug(f"archive_guard skip malformed scene nodes runtime={rid}: {exc}")
            continue
        for node in nodes:
            if isinstance(node, dict) and _contains_rid(node.get("engine_runtime_ids"), rid):
                return "scene_binding"
    try:
        from src.domains.mgmt import public as _mgmt_public
        tasks = _mgmt_public.list_enabled_autopilot_engine_ids()
    except Exception as exc:
        log.warning(f"archive_guard autopilot reference query failed runtime={rid}: {exc}")
        return "reference_query_failed_autopilot"
    for row in (tasks or []):
        eids_str = row[2] if len(row) > 2 else ""
        try:
            eids = json.loads(eids_str) if eids_str else []
        except (TypeError, ValueError) as exc:
            log.debug(f"archive_guard skip malformed autopilot engine ids runtime={rid}: {exc}")
            continue
        if _contains_rid(eids, rid):
            return "autopilot_task"
    try:
        placeholders = ",".join("?" * len(_UNFINISHED_TASK_STATES))
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE runtime_id=? AND status IN ("
            + placeholders + ") LIMIT 1",
            (rid, *_UNFINISHED_TASK_STATES))
        if c.fetchone():
            return "unfinished_task"
    except Exception as exc:
        log.warning(f"archive_guard task reference query failed runtime={rid}: {exc}")
        return "reference_query_failed_tasks"
    return ""
