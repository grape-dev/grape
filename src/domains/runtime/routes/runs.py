"""Issue #4362：run_id 只读反查端点（`GET /api/runs/{run_id}`）。

反查链路（Spec D2）：PR body / commit trailer 里的 run_id → 本端点 →
takeover session / event seq / commit / PR 全链路可读。

- 只读；鉴权复用 `_require_repo_access`（会话 token 同仓、JWT/API key 需托管仓库）；
  跨仓 403；run_id 未命中 404 `run_not_found`；
- 数据源：agent_tasks.run_id（迁移 202611250001）+ takeover_sessions.run_id +
  events.payload.run_id（claim 时 merge）；
- CLI 包装 `grape runs status --run_id <id>` 走本端点（grape-cli 侧命令随契约发布）。
"""
from src.kernel.config import log
from fastapi import APIRouter, Depends, HTTPException

from src.api.deps import get_current_user_or_api_key
from src.kernel.owner_db import db_pair

from src.domains.runtime.routes.tasks import _require_repo_access

router = APIRouter(prefix="/api/runs", tags=["runs"])


def _rt_pair():
    return db_pair("runtime")


@router.get("/{run_id}", operation_id="runs_status",
            summary="Run status by run_id (read-only)",
            description="Read-only reverse lookup: run_id -> task / takeover session / events "
                        "/ commits / pull requests. Repo-scoped: session token must match the "
                        "run's repo; JWT/API key must manage the repo (403 otherwise; unknown "
                        "run_id -> 404 run_not_found).")
def get_run_status(run_id: str, user: dict = Depends(get_current_user_or_api_key)):
    run_id = str(run_id or "").strip()
    if not run_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 run_id"})
    db, lock = _rt_pair()
    task = None
    try:
        with lock:
            c = db.cursor()
            c.execute("SELECT id, repo_key, issue_id, agent_type, skill, status, event_seq, "
                      "result_text, run_id, generation, created_at, started_at, completed_at "
                      "FROM agent_tasks WHERE run_id=?", (run_id,))
            rows = c.fetchall()
    except Exception as e:
        # 旧库缺列（迁移未跑）→ 明确 404，不炸 500
        log.warning(f"runs status: agent_tasks lookup failed run={run_id}: {e}")
        raise HTTPException(status_code=404, detail={"code": 404,
                                                     "message": "run 不存在（run_not_found）"})
    if rows:
        cols = ("id", "repo_key", "issue_id", "agent_type", "skill", "status", "event_seq",
                "result_text", "run_id", "generation", "created_at", "started_at",
                "completed_at")
        # 最新一次使用该 run_id 的执行实例为主记录（takeover 重派同 run 复用）
        task = dict(zip(cols, rows[-1]))
        all_tasks = [dict(zip(cols, r)) for r in rows]
    else:
        all_tasks = []
        task = None

    # run_id 只在 takeover_sessions 落过（任务行已被清理）也允许反查会话
    sessions = []
    try:
        with lock:
            c = db.cursor()
            c.execute("SELECT id, task_id, repo_key, issue_id, agent_type, username, status, "
                      "created_at, finished_at FROM takeover_sessions WHERE run_id=?", (run_id,))
            rows = c.fetchall()
        cols = ("id", "task_id", "repo_key", "issue_id", "agent_type", "username", "status",
                "created_at", "finished_at")
        sessions = [dict(zip(cols, r)) for r in rows]
    except Exception as e:
        log.warning(f"runs status: takeover_sessions lookup failed run={run_id}: {e}")

    if not task and not sessions:
        raise HTTPException(status_code=404, detail={
            "code": "run_not_found",
            "message": f"run 不存在（run_not_found）: {run_id}"})

    repo_key = (task or {}).get("repo_key") or (sessions[0].get("repo_key") if sessions else "")
    if not repo_key:
        raise HTTPException(status_code=404, detail={
            "code": "run_not_found", "message": f"run 不存在（run_not_found）: {run_id}"})
    _require_repo_access(user, repo_key)

    issue_id = (task or {}).get("issue_id") or (sessions[0].get("issue_id") if sessions else "")
    events = []
    try:
        with lock:
            c = db.cursor()
            c.execute("SELECT seq, event_type, agent_type, status, created_at FROM events "
                      "WHERE repo_key=? AND issue_id=? AND (payload LIKE ? OR seq=?) "
                      "ORDER BY seq LIMIT 200",
                      (repo_key, issue_id, f'%"run_id":"{run_id}"%',
                       int((task or {}).get("event_seq") or 0)))
            ev_cols = ("seq", "event_type", "agent_type", "status", "created_at")
            events = [dict(zip(ev_cols, r)) for r in c.fetchall()]
    except Exception as e:
        log.warning(f"runs status: events lookup failed run={run_id}: {e}")

    # commits / pull_requests：从执行实例的结构化结论产物里 best-effort 提取
    commits, pull_requests = [], []
    try:
        import json as _json
        from src.domains.runtime.engine.node_artifacts import (
            extract_commit_refs, extract_pr_numbers)
        for t in all_tasks:
            try:
                parsed = _json.loads(t.get("result_text") or "{}")
            except (ValueError, TypeError):
                parsed = {}
            arts = parsed.get("artifacts") if isinstance(parsed, dict) else None
            if not arts:
                continue
            for ref in extract_commit_refs(arts):
                if ref not in commits:
                    commits.append(ref)
            for n in extract_pr_numbers(arts):
                if n not in pull_requests:
                    pull_requests.append(n)
    except Exception as e:
        log.warning(f"runs status: artifacts parse failed run={run_id}: {e}")

    scene_id = ""
    try:
        from src.api.session_store import get_issue_scene
        sc = get_issue_scene(repo_key, issue_id)
        scene_id = (sc[0] if sc and sc[0] else "") or ""
    except Exception:
        scene_id = ""

    node = (task or {}).get("agent_type") or (sessions[0].get("agent_type") if sessions else "")
    return {
        "run_id": run_id,
        "generation": int((task or {}).get("generation") or 0),
        "repo_key": repo_key,
        "issue_number": str(issue_id or "").lstrip("#"),
        "scene_id": scene_id,
        "node": node or "",
        "status": (task or {}).get("status") or (sessions[0].get("status") if sessions else ""),
        "task_id": (task or {}).get("id") or (sessions[0].get("task_id") if sessions else ""),
        "takeover_sessions": sessions,
        "events": events,
        "commits": [{"sha": s} for s in commits],
        "pull_requests": [{"number": n} for n in pull_requests],
        "artifacts": [],
        "created_at": (task or {}).get("created_at") or (sessions[0].get("created_at") if sessions else ""),
        "updated_at": (task or {}).get("completed_at") or (task or {}).get("started_at") or "",
    }
