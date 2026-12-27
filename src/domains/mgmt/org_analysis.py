from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from datetime import datetime, timezone

from src.domains.mgmt.org_repo_map import (
    NO_ENGINE_ANALYSIS_ERROR,
    analysis_context as _analysis_context,
    analysis_engine_ready,
    ensure_ai_table,
    get_ai_status,
    mark_ai_status,
    save_ai_result,
)
from src.domains.mgmt.user.org_db import db, db_lock, get_org, list_org_repos
from src.domains.runtime import public as runtime_public
from src.kernel.config import log

ANALYSIS_CRON = (os.environ.get("ORG_ANALYSIS_CRON") or "0 0 * * *").strip()
ANALYSIS_SKILL = (os.environ.get("ORG_ANALYSIS_SKILL") or "org-repo-analyzer").strip()

_TRIGGER_LOOP = None
_TRIGGER_LOCK = threading.Lock()


def _trigger_loop():
    global _TRIGGER_LOOP
    with _TRIGGER_LOCK:
        if _TRIGGER_LOOP is None or _TRIGGER_LOOP.is_closed():
            _TRIGGER_LOOP = asyncio.new_event_loop()
            threading.Thread(
                target=_TRIGGER_LOOP.run_forever,
                name="org-analysis-trigger",
                daemon=True,
            ).start()
        return _TRIGGER_LOOP


def _trigger_task(task_id: int, params: dict) -> dict:
    fut = asyncio.run_coroutine_threadsafe(
        runtime_public.trigger_task_now_with_params(task_id, params), _trigger_loop())
    try:
        return fut.result(timeout=20)
    except Exception as exc:
        return {"ok": False, "message": f"trigger failed: {exc}"}


def _safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "").strip()).strip("-")
    return slug[:64] or "org"


def managed_task_name(_org: dict | None = None) -> str:
    return "组织仓库地图构建分析"


ANALYSIS_LINK_DEBOUNCE_SECONDS = 1.0


def _next_run(cron_expr: str) -> str:
    try:
        from croniter import croniter

        now = datetime.now().astimezone()
        nxt = croniter(cron_expr, now).get_next(datetime)
        if nxt.tzinfo is None:
            nxt = nxt.astimezone()
        return nxt.isoformat()
    except Exception:
        return ""


def _analysis_instruction(org_id: str) -> str:
    return (
        "对组织关联的全部代码仓库执行 AI 能力分析（只读）。\n"
        f"组织 ID：{org_id}\n"
        "执行步骤：\n"
        "1. 调用 GET $GRAPE_SERVER_URL/api/orgs/{org_id}/repo-analysis/targets?mode=all "
        "获取目标仓库列表；若为空（组织仅剩组织自动仓库），直接输出 SKIPPED: no linked repos 并结束。\n"
        "2. 对每个目标仓库调用 GET $GRAPE_SERVER_URL/api/orgs/{org_id}/repo-analysis/context/{repo_key} "
        "获取分析上下文（含 branch；只使用该分支的 README/CAPABILITIES 等内容，不要混用其他分支）。\n"
        "3. 按 org-repo-analyzer 技能要求产出结构化 JSON，并 POST 到 "
        "$GRAPE_SERVER_URL/api/orgs/{org_id}/repo-map/{repo_key}/ai-result。\n"
        "4. 覆盖旧结果；不要修改仓库代码、不要建 Issue/PR。\n"
        "若「本次运行参数」给出 mode=single/repo_key，以参数为准，只分析该仓库。"
    )


def _scene_work_branch(scene_id: str, repo_key: str) -> str:
    scene_id = str(scene_id or "")
    if not scene_id:
        return ""
    try:
        from src.domains.mgmt.pipeline_config import get_scenes

        for scene in get_scenes(repo_key=repo_key) or []:
            if str(scene.get("id") or "") == scene_id:
                return str(scene.get("work_branch") or "")
    except Exception as exc:
        log.debug(f"org_analysis: scene work_branch unavailable org scene={scene_id}: {exc}")
    return ""


def ensure_analysis_task(org_id: str, *, actor_id: str | int = 0) -> int:
    org = get_org(str(org_id)) or {}
    if not org or org.get("is_personal"):
        return 0
    org_repo_key = str(org.get("org_repo_key") or "")
    if not org_repo_key:
        return 0
    ensure_ai_table()
    scene_id = str(org.get("org_scene_id") or "")
    work_branch = _scene_work_branch(scene_id, org_repo_key)
    if not work_branch:
        from src.domains.mgmt.org_repo_branch import resolve_org_repo_default_branch
        from src.domains.mgmt.org_context_repo import ORG_REPO_DEFAULT_BRANCH

        work_branch = resolve_org_repo_default_branch(
            org, org_repo_key, fallback=ORG_REPO_DEFAULT_BRANCH)
    name = managed_task_name(org)
    now = datetime.now(timezone.utc).isoformat()
    next_run = _next_run(ANALYSIS_CRON)
    instruction = _analysis_instruction(str(org_id))
    engine_ids: list[int] = []
    owner_id = str(org.get("owner_id") or "")
    try:
        _uid = int(owner_id) if owner_id.isdigit() else 0
    except (TypeError, ValueError):
        _uid = 0
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_ids

        scene_id = str(org.get("org_scene_id") or "")
        if scene_id:
            engine_ids = list(get_scene_engine_ids(
                scene_id, "qa", repo_key=org_repo_key, user_id=_uid) or [])
    except Exception as exc:
        log.debug(f"org_analysis: scene engine ids unavailable org={org_id}: {exc}")
    engine_ids_json = json.dumps(engine_ids) if engine_ids else ""
    created_by = _uid

    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, cron, skill_name, enabled FROM autopilot_tasks "
            "WHERE repo_key=? AND skill_name=? ORDER BY id LIMIT 1",
            (org_repo_key, ANALYSIS_SKILL),
        ).fetchone()
        if row:
            task_id = int(row[0])
            c.execute(
                "UPDATE autopilot_tasks SET name=?, instruction=?, cron=?, enabled=1, "
                "next_run_at=?, engine_runtime_ids=?, work_branch=?, "
                "updated_at=? WHERE id=?",
                (name, instruction, ANALYSIS_CRON, next_run,
                 engine_ids_json, work_branch, now, task_id),
            )
            db.commit()
            return task_id
        c.execute(
            "INSERT INTO autopilot_tasks "
            "(name, repo_key, agent_type, instruction, skill_name, cron, max_retry, "
            "enabled, last_run_at, next_run_at, created_at, updated_at, created_by, "
            "engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, "
            "dispatch_state, dispatch_state_reason, dispatch_state_at) "
            "VALUES (?, ?, 'issue', ?, ?, ?, 1, 1, '', ?, ?, ?, ?, ?, '', ?, '', '', '', '')",
            (name, org_repo_key, instruction, ANALYSIS_SKILL, ANALYSIS_CRON,
             next_run, now, now, created_by, engine_ids_json, work_branch),
        )
        db.commit()
        task_id = int(c.lastrowid or 0)
    log.info(f"org_analysis: ensured daily task id={task_id} org={org_id} repo={org_repo_key}")
    return task_id


def ensure_analysis_automation(org_id: str, *, actor_id: str | int = 0) -> dict:
    task_id = ensure_analysis_task(str(org_id), actor_id=actor_id)
    return {"ok": bool(task_id), "task_id": task_id, "cron": ANALYSIS_CRON if task_id else ""}


def automation_task(org_id: str) -> dict:
    org = get_org(str(org_id)) or {}
    if not org:
        return {}
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, name, repo_key, cron, enabled, last_run_at, next_run_at "
            "FROM autopilot_tasks WHERE repo_key=? AND skill_name=? ORDER BY id LIMIT 1",
            (str(org.get("org_repo_key") or ""), ANALYSIS_SKILL),
        ).fetchone()
    if not row:
        return {}
    return {"id": int(row[0]), "name": row[1], "repo_key": row[2], "cron": row[3],
            "enabled": bool(row[4]), "last_run_at": row[5], "next_run_at": row[6]}


def _org_repos_for_analysis(org_id: str) -> list[dict]:
    out = []
    for row in list_org_repos(str(org_id)) or []:
        if not row.get("repo_key") or row.get("is_org_repo"):
            continue
        out.append({"repo_key": str(row.get("repo_key") or ""),
                    "full_name": str(row.get("full_name") or "")})
    return out


def _analysis_task_running(task_id: int) -> bool:
    if not task_id:
        return False
    try:
        from src.domains.runtime import public as _rt_public

        for st in ("running", "dispatched"):
            page = _rt_public.list_autopilot_executions(
                task_id=int(task_id), status=st, limit=1)
            if int((page or {}).get("total") or 0) > 0:
                return True
        return False
    except Exception as exc:
        log.debug(f"org_analysis: running check skipped task={task_id}: {exc}")
        return False


_ANALYSIS_TIMERS: dict[str, threading.Timer] = {}
_TIMER_LOCK = threading.Lock()


def schedule_all_analysis(org_id: str, *, trigger: str = "link", delay: float = 10.0,
                          fallback_repo_key: str = "", actor_id: str | int = 0) -> None:
    org_id = str(org_id or "")
    if not org_id:
        return

    def _fire() -> None:
        with _TIMER_LOCK:
            _ANALYSIS_TIMERS.pop(org_id, None)
        try:
            ensure_analysis_automation(org_id, actor_id=actor_id)
            result = request_all_analysis(org_id, trigger=trigger, actor_id=actor_id)
            if not result.get("ok") and not result.get("skipped") and fallback_repo_key:
                from src.domains.mgmt.org_repo_map import analyze_repo

                analyze_repo(org_id, fallback_repo_key)
        except Exception as exc:
            log.warning(f"org_analysis: scheduled all-analysis failed org={org_id}: {exc}")

    with _TIMER_LOCK:
        old = _ANALYSIS_TIMERS.pop(org_id, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(max(1.0, float(delay)), _fire)
        timer.daemon = True
        _ANALYSIS_TIMERS[org_id] = timer
        timer.start()


def disable_analysis_automation(org_id: str) -> int:
    org = get_org(str(org_id)) or {}
    repo_key = str(org.get("org_repo_key") or "")
    if not repo_key:
        return 0
    with db_lock:
        c = db.cursor()
        c.execute(
            "DELETE FROM autopilot_tasks WHERE repo_key=? AND skill_name=?",
            (repo_key, ANALYSIS_SKILL),
        )
        db.commit()
        return int(c.rowcount or 0)


def analysis_targets(org_id: str, *, mode: str = "all", repo_key: str = "") -> list[dict]:
    repos = _org_repos_for_analysis(org_id)
    if mode == "single":
        want = str(repo_key or "")
        return [r for r in repos if r["repo_key"] == want]
    return repos


def request_repo_analysis(org_id: str, repo_key: str, *, trigger: str = "link",
                          actor_id: str | int = 0) -> dict:
    org = get_org(str(org_id)) or {}
    if not org or org.get("is_personal"):
        return {"ok": False, "reason": "ORG_NOT_TEAM"}
    target = None
    for row in list_org_repos(str(org_id)) or []:
        if str(row.get("repo_key") or "") == str(repo_key):
            target = row
            break
    if not target:
        return {"ok": False, "reason": "REPO_NOT_IN_ORG"}
    if bool(target.get("is_org_repo")):
        return {"ok": False, "reason": "ORG_REPO_SKIPPED"}
    task_id = ensure_analysis_task(str(org_id), actor_id=actor_id)
    if not task_id:
        return {"ok": False, "reason": "NO_ORG_REPO"}
    if analysis_engine_ready() is False:
        mark_ai_status(str(org_id), str(repo_key), "failed",
                       error=NO_ENGINE_ANALYSIS_ERROR, triggered_by=trigger)
        return {"ok": False, "task_id": task_id, "reason": NO_ENGINE_ANALYSIS_ERROR}
    params = {"mode": "single", "org_id": str(org_id), "repo_key": str(repo_key),
              "trigger": str(trigger)}
    result = _trigger_task(task_id, params)
    if not result.get("ok"):
        _msg = str(result.get("message") or "trigger_failed")
        if "already running" in _msg:
            return {"ok": False, "task_id": task_id, "reason": "running"}
        mark_ai_status(str(org_id), str(repo_key), "failed", error=_msg,
                       triggered_by=trigger)
        return {"ok": False, "task_id": task_id, "reason": _msg}
    mark_ai_status(str(org_id), str(repo_key), "running", triggered_by=trigger)
    return {"ok": True, "task_id": task_id, "reason": ""}


def request_all_analysis(org_id: str, *, trigger: str = "manual",
                         actor_id: str | int = 0) -> dict:
    repos = _org_repos_for_analysis(org_id)
    if not repos:
        return {"ok": True, "skipped": True, "reason": "no_repos", "queued": 0}
    task_id = ensure_analysis_task(str(org_id), actor_id=actor_id)
    if not task_id:
        return {"ok": False, "skipped": False, "reason": "NO_ORG_REPO", "queued": 0}
    if _analysis_task_running(task_id):
        return {"ok": True, "skipped": True, "reason": "running", "queued": 0,
                "task_id": task_id}
    if analysis_engine_ready() is False:
        for r in repos:
            mark_ai_status(str(org_id), r["repo_key"], "failed",
                           error=NO_ENGINE_ANALYSIS_ERROR, triggered_by=trigger)
        return {"ok": False, "skipped": False, "queued": 0, "task_id": task_id,
                "reason": NO_ENGINE_ANALYSIS_ERROR}
    params = {"mode": "all", "org_id": str(org_id), "trigger": str(trigger)}
    result = _trigger_task(task_id, params)
    if not result.get("ok"):
        return {"ok": False, "skipped": False, "queued": len(repos),
                "task_id": task_id, "reason": str(result.get("message") or "trigger_failed")}
    for r in repos:
        mark_ai_status(str(org_id), r["repo_key"], "running", triggered_by=trigger)
    return {"ok": True, "skipped": False, "queued": len(repos), "task_id": task_id}


def context_for_repo(org_id: str, repo_key: str) -> dict:
    return _analysis_context(str(org_id), str(repo_key))


def save_result(org_id: str, repo_key: str, result: dict, **kwargs) -> dict | None:
    return save_ai_result(str(org_id), str(repo_key), result, **kwargs)


def status_for_repo(org_id: str, repo_key: str) -> dict:
    return get_ai_status(str(org_id), str(repo_key))


def analysis_docs(org_id: str) -> dict:
    from src.domains.mgmt.org_context_repo import ORG_REPO_COMBINED_BRANCH
    from src.domains.mgmt.org_repo_map import get_map, list_repo_map

    repos = []
    for item in (list_repo_map(str(org_id)) or {}).get("repos") or []:
        m = get_map(str(org_id), item["repo_key"]) or {}
        repos.append({
            "repo_key": item["repo_key"],
            "full_name": item["full_name"],
            "purpose": item.get("purpose") or m.get("purpose") or "",
            "core_functions": item.get("core_functions") or m.get("core_functions") or [],
            "core_responsibilities": (item.get("core_responsibilities")
                                      or m.get("core_responsibilities") or {}),
            "other_capabilities": (item.get("other_capabilities")
                                   or m.get("other_capabilities") or []),
            "routing": item.get("routing") or m.get("routing") or {},
            "domains": item.get("domains") or [],
            "keywords": item.get("keywords") or [],
            "interfaces": item.get("interfaces") or [],
            "depends_on": item.get("depends_on") or [],
            "not_owns": item.get("not_owns") or [],
            "confidence": item.get("confidence") or 0,
            "source_commit": item.get("source_commit") or m.get("source_commit") or "",
            "analyzed_at": item.get("analyzed_at") or "",
            "summary_md": str(m.get("summary_md") or "")[:16000],
        })
    return {"org_id": str(org_id), "branch": ORG_REPO_COMBINED_BRANCH, "repos": repos}
