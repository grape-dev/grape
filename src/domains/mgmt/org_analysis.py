"""组织仓库地图构建分析编排（Issue #1820 后续增强）。

职责：
- 关联仓库后触发一次 AI 分析（单仓）；
- 组织仓库每日 0 点任务：分析全部关联仓库（无关联仓库时跳过）；
- 组织下派前读取分析结果（由 org_repo_map.analysis_context 提供）。

执行载体复用 Autopilot 定时任务：
- 每个组织在组织仓库上有一条受管任务（name=组织仓库地图构建分析，固定名称不带组织后缀）；
- 单仓/全量通过 trigger_task_now_with_params 传入本次运行参数；
- 实际 AI 推理由运行时引擎执行 ``org-repo-analyzer`` 技能完成，结果通过
  ``POST /api/orgs/{id}/repo-map/{repo_key}/ai-result`` 回传。
"""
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

# Autopilot manual trigger 是 async；mgmt 侧的绑定钩子是同步线程，后台线程调用。
# 用常驻事件循环而不是 asyncio.run：trigger_task_now 里 create_task(_execute_task)
# 需要循环在返回后继续存活，否则任务会被取消。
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
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"trigger failed: {exc}"}


def _safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "").strip()).strip("-")
    return slug[:64] or "org"


def managed_task_name(_org: dict | None = None) -> str:
    """自动化任务的用户可读默认名（固定名称，不再拼接组织名后缀）。

    任务识别仍走 ``repo_key + skill_name``（见 ``ensure_analysis_task`` 的查询），
    ``name`` 仅用于展示，不承担唯一性。
    """
    return "组织仓库地图构建分析"


# 关联仓库/托管进组织后的自动分析去抖窗口（秒）。所有 trigger="link" 调用点
# 共用这一个值，避免出现两套窗口（QA #3116 F-2）。取值依据见
# docs/org-pipeline/org-runtime-budget.md §3（当前 <undecided>）。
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
    """读组织场景上的 work_branch；场景未建/查询失败返回空串。"""
    scene_id = str(scene_id or "")
    if not scene_id:
        return ""
    try:
        from src.domains.mgmt.pipeline_config import get_scenes

        for scene in get_scenes(repo_key=repo_key) or []:
            if str(scene.get("id") or "") == scene_id:
                return str(scene.get("work_branch") or "")
    except Exception as exc:  # noqa: BLE001 - 场景未就绪时由调用方兜底
        log.debug(f"org_analysis: scene work_branch unavailable org scene={scene_id}: {exc}")
    return ""


def ensure_analysis_task(org_id: str, *, actor_id: str | int = 0) -> int:
    """幂等创建/校正组织仓库上的每日分析任务，返回 task_id（0=不适用）。"""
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
    # 不把 GRAPE_MANAGED_BY / GRAPE_ORG_ID / GRAPE_ANALYSIS_MODE 写进 custom_fields：
    # GRAPE_* 是保留环境变量，前端自定义配置页会标红并拒绝保存，执行侧也会拒绝注入。
    # org_id/mode 已由任务指令 + 本次运行参数提供；受管任务识别走 skill_name
    # （见 scheduler._build_autopilot_prompt）。custom_fields 留给用户自行配置。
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
    except Exception as exc:  # noqa: BLE001
        log.debug(f"org_analysis: scene engine ids unavailable org={org_id}: {exc}")
    engine_ids_json = json.dumps(engine_ids) if engine_ids else ""
    # created_by 是 INTEGER 列（技能解析/ACCOUNT 用）；UUID 用户无法安全落库时退 0，
    # 官方技能仍可按名字解析，不依赖 created_by 的 user scope。
    created_by = _uid

    with db_lock:
        c = db.cursor()
        # 按 repo_key + skill 认领，按名字兼容旧任务并顺手改名（曾用
        # __org_analysis__:<slug> 内部前缀，用户不可读）。
        row = c.execute(
            "SELECT id, cron, skill_name, enabled FROM autopilot_tasks "
            "WHERE repo_key=? AND skill_name=? ORDER BY id LIMIT 1",
            (org_repo_key, ANALYSIS_SKILL),
        ).fetchone()
        if row:
            task_id = int(row[0])
            # custom_fields 不参与 ensure 更新：保留用户为该自动化配置的自定义变量，
            # 也避免把历史内部字段重新写回。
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
            # #3733 三列：MySQL strict 下 NOT NULL 且默认值未归一（1364
            # `Field 'dispatch_state' doesn't have a default value`）时，不给值这条
            # INSERT 会把「关联组织仓库 → 建每日分析任务」直接打成 500。
            # 与 routes/autopilot.py 建单同口径显式写空串，状态由调度器回填。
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
    """关联仓库后调用：确保组织仓库存在每日分析任务；无组织仓库时跳过。"""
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
    """任务是否已有 running/dispatched 执行（避免链接触发互相打架）。

    autopilot_executions 属 runtime 域（configs/table_ownership.json）；跨域读走
    runtime.public 端口，禁止在 mgmt 直连本表（三库拓扑会读错库，且 p4 棘轮会红）。
    """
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
    except Exception as exc:  # 分库/缺表：按未运行处理，交给 trigger 兜底
        log.debug(f"org_analysis: running check skipped task={task_id}: {exc}")
        return False


_ANALYSIS_TIMERS: dict[str, threading.Timer] = {}
_TIMER_LOCK = threading.Lock()


def schedule_all_analysis(org_id: str, *, trigger: str = "link", delay: float = 10.0,
                          fallback_repo_key: str = "", actor_id: str | int = 0) -> None:
    """链接仓库后的组织级 AI 分析（去抖 + 一次分析全部关联仓库）。

    一次给 AI 全部 targets，让技能串行分析并逐个回传；不再按单仓拆任务，
    避免多个链接同时 trigger 撞上同一个 Autopilot 任务。
    """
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
        except Exception as exc:  # noqa: BLE001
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
    """删除组织的受管分析任务（组织删除时调用，避免 cron 打向已删仓库）。"""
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
    """对单个仓库触发 AI 分析（手动重新分析；任务已在跑则返回 running）。"""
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
    # 探测故障（None）不当作「无引擎」：让调度器决定，避免误报失败。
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
    # 已交给调度器执行：页面据此显示「分析中」，不再停留在排队态。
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
    # 已交给调度器执行：页面据此显示「分析中」，不再停留在排队态。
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
    """供下派流水线读取的 AI 分析文档（DB 权威，分支只是镜像）。"""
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
