from __future__ import annotations

import json

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS
from src.kernel.task_states import ACTIVE_TASK_STATUSES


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


def _contains_uid(uids, runtime_uid: str) -> bool:
    target = str(runtime_uid or "").strip().lower()
    if not target or not isinstance(uids, (list, tuple)):
        return False
    for value in uids:
        if str(value or "").strip().lower() == target:
            return True
    return False


def _ref_matches(ids, uids, runtime_id: int, runtime_uid: str) -> bool:
    return _contains_rid(ids, runtime_id) or _contains_uid(uids, runtime_uid)


def _parse_json_list(raw, field: str) -> list:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, tuple):
        return list(raw)
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError(f"{field} must be a JSON list")
    return parsed


def build_archive_reference_index(scene_rows=None, autopilot_rows=None) -> dict:
    scene_entries = []
    for row in (scene_rows or []):
        row_vals = list(row or []) + ["", "", "", ""]
        row_id, repo_key, scene_id, nodes_raw = row_vals[:4]
        try:
            nodes = _parse_json_list(nodes_raw, "scene.nodes")
        except (TypeError, ValueError) as exc:
            log.warning(f"archive_guard malformed scene nodes row={row_id}: {exc}")
            return {"error": "malformed_scene_nodes"}
        scene_entries.append({
            "row_id": row_id, "repo_key": repo_key or "",
            "scene_id": scene_id or "", "nodes": nodes,
        })
    autopilot_entries = []
    for row in (autopilot_rows or []):
        row_vals = list(row or []) + ["", "", "", ""]
        task_id, task_name, ids_raw, uids_raw = row_vals[:4]
        try:
            ids = _parse_json_list(ids_raw, "autopilot.engine_runtime_ids")
            uids = _parse_json_list(uids_raw, "autopilot.engine_runtime_uids")
        except (TypeError, ValueError) as exc:
            log.warning(f"archive_guard malformed autopilot refs task={task_id}: {exc}")
            return {"error": "malformed_autopilot_refs"}
        autopilot_entries.append({
            "task_id": task_id, "task_name": task_name or f"task-{task_id}",
            "engine_runtime_ids": ids, "engine_runtime_uids": uids,
        })
    return {"error": "", "scene_entries": scene_entries,
            "autopilot_entries": autopilot_entries}


def load_archive_reference_index() -> dict:
    from src.domains.mgmt import public as _mgmt_public
    try:
        scene_rows = _mgmt_public.list_active_scene_bindings()
    except DB_ERRORS as exc:
        log.warning(f"archive_guard scene reference query failed: {exc}")
        return {"error": "reference_query_failed_scene"}
    try:
        autopilot_rows = _mgmt_public.list_enabled_autopilot_engine_ids()
    except DB_ERRORS as exc:
        log.warning(f"archive_guard autopilot reference query failed: {exc}")
        return {"error": "reference_query_failed_autopilot"}
    return build_archive_reference_index(scene_rows, autopilot_rows)


def find_scene_bindings(index: dict, runtime_id: int, runtime_uid: str = "") -> list:
    rid = int(runtime_id or 0)
    hits = []
    for entry in ((index or {}).get("scene_entries") or []):
        for node in (entry.get("nodes") or []):
            if not isinstance(node, dict):
                continue
            ids = node.get("engine_runtime_ids")
            uids = node.get("engine_runtime_uids")
            if _ref_matches(ids, uids, rid, runtime_uid):
                hits.append((entry.get("row_id"), entry.get("repo_key") or "",
                             entry.get("scene_id") or "",
                             node.get("tag") or node.get("id") or "", ids or []))
    return hits


def find_autopilot_tasks(index: dict, runtime_id: int, runtime_uid: str = "") -> list:
    rid = int(runtime_id or 0)
    out = []
    for entry in ((index or {}).get("autopilot_entries") or []):
        if _ref_matches(entry.get("engine_runtime_ids"),
                        entry.get("engine_runtime_uids"), rid, runtime_uid):
            out.append({"id": entry.get("task_id"), "name": entry.get("task_name")})
    return out


def unfinished_task_runtime_ids(c, runtime_ids) -> tuple[set, str]:
    ids = []
    for value in (runtime_ids or []):
        try:
            rid = int(value)
        except (TypeError, ValueError) as exc:
            log.debug(f"archive_guard skip non-numeric runtime id {value!r}: {exc}")
            rid = 0
        if rid > 0 and rid not in ids:
            ids.append(rid)
    if not ids:
        return set(), ""
    ph = ",".join("?" * len(ids))
    sph = ",".join("?" * len(ACTIVE_TASK_STATUSES))
    try:
        c.execute(
            f"SELECT DISTINCT runtime_id FROM agent_tasks WHERE runtime_id IN ({ph}) "
            f"AND status IN ({sph})",
            (*ids, *ACTIVE_TASK_STATUSES))
        rows = c.fetchall() or []
    except DB_ERRORS as exc:
        log.warning(f"archive_guard task reference query failed: {exc}")
        return set(), "reference_query_failed_tasks"
    out = set()
    for row in rows:
        if not row or row[0] is None:
            log.debug("archive_guard skip empty unfinished task row")
            continue
        try:
            out.add(int(row[0]))
        except (TypeError, ValueError) as exc:
            log.debug(f"archive_guard skip non-numeric task runtime id {row[0]!r}: {exc}")
    return out, ""


def runtime_archive_block_reason(c, runtime_id: int, runtime_uid: str = "",
                                 *, index=None, unfinished_ids=None,
                                 unfinished_error: str = "") -> str:
    rid = int(runtime_id or 0)
    if rid <= 0:
        return "invalid_runtime_id"
    if index is None:
        index = load_archive_reference_index()
    err = (index or {}).get("error") or ""
    if err:
        return err
    if find_scene_bindings(index, rid, runtime_uid):
        return "scene_binding"
    if find_autopilot_tasks(index, rid, runtime_uid):
        return "autopilot_task"
    if unfinished_ids is None:
        unfinished_ids, unfinished_error = unfinished_task_runtime_ids(c, [rid])
    if unfinished_error:
        return unfinished_error
    if rid in unfinished_ids:
        return "unfinished_task"
    return ""
