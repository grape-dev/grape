"""Issue #4362：run_id 只读反查端点（`GET /api/runs/{run_id}`）。

反查链路（Spec D2）：PR body / commit trailer 里的 run_id → 本端点 →
takeover session / event seq / commit / PR / artifacts 全链路可读。

- 只读；鉴权复用 `require_repo_access`（会话 token 同仓、JWT/API key 需托管仓库）；
  跨仓 403；run_id 未命中统一 404 字符串 code `run_not_found`；
- 数据源：agent_tasks.run_id（迁移 202611260012）+ takeover_sessions.run_id +
  events.payload.run_id（claim 时 merge，写读同一 JSON 序列化口径）；
- 返回体严格对齐 Spec D2：``takeover_session_id``（单值）/
  ``events[{seq,type,agent}]`` / ``commits[{sha,branch}]`` / ``artifacts``；
- CLI 包装 `grape runs status --run_id <id>` 走本端点（grape-cli 侧命令随契约发布）。
"""
from fastapi import APIRouter, Depends, HTTPException

from src.kernel.config import log
from src.kernel.owner_db import db_pair

from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.routes.repo_access import require_repo_access
from src.kernel.runs_dedupe_metrics import runs_inc

router = APIRouter(prefix="/api/runs", tags=["runs"])

_TASK_COLS = ("id", "repo_key", "issue_id", "agent_type", "skill", "status", "event_seq",
              "result_text", "run_id", "generation", "created_at", "started_at",
              "completed_at")
_SESSION_COLS = ("id", "task_id", "repo_key", "issue_id", "agent_type", "username",
                 "status", "created_at", "finished_at")


def _rt_pair():
    return db_pair("runtime")


def _run_not_found(run_id: str, reason: str = "") -> HTTPException:
    """统一 404 口径：字符串 code `run_not_found`（Spec D2 / QA S4）。"""
    msg = f"run 不存在（run_not_found）: {run_id}"
    if reason:
        msg += f"（{reason}）"
    return HTTPException(status_code=404, detail={"code": "run_not_found", "message": msg})


def _is_missing_column_error(exc: Exception) -> bool:
    """区分「旧库缺列（迁移未跑）」与代码错误：前者可降级 404，后者要留错误级日志。"""
    _m = str(exc).lower()
    return ("no such column" in _m or "unknown column" in _m
            or "1054" in _m or "1146" in _m)


def _load_tasks(c, run_id: str) -> list[dict]:
    c.execute("SELECT " + ", ".join(_TASK_COLS) + " FROM agent_tasks WHERE run_id=?",
              (run_id,))
    return [dict(zip(_TASK_COLS, r)) for r in c.fetchall()]


def _load_sessions(c, run_id: str) -> list[dict]:
    c.execute("SELECT " + ", ".join(_SESSION_COLS)
              + " FROM takeover_sessions WHERE run_id=?", (run_id,))
    return [dict(zip(_SESSION_COLS, r)) for r in c.fetchall()]


def _load_events(c, repo_key: str, issue_id: str, run_id: str, event_seq: int) -> list[dict]:
    """反查 event：payload 的 run_id + event_seq 双路兜底。

    写侧（run_identity.dumps_event_payload）用紧凑 JSON；带空格形态兼容历史行，
    两侧必须一致否则 LIKE 恒不匹配（QA S3）。
    """
    from src.domains.runtime.engine.run_identity import event_run_id_like_patterns
    compact, spaced = event_run_id_like_patterns(run_id)
    c.execute("SELECT seq, event_type, agent_type, status, created_at FROM events "
              "WHERE repo_key=? AND issue_id=? AND (payload LIKE ? OR payload LIKE ? OR seq=?) "
              "ORDER BY seq LIMIT 200",
              (repo_key, issue_id, compact, spaced, int(event_seq or 0)))
    return [{"seq": r[0], "type": r[1], "agent": r[2],
             "status": r[3], "created_at": r[4]} for r in c.fetchall()]


def _collect_artifacts(all_tasks: list[dict]) -> tuple[list, list[str], list[int]]:
    """从执行实例结构化结论里提取 artifacts / commit-branch refs / PR 编号。"""
    import json as _json
    from src.domains.runtime.engine.node_artifacts import (
        extract_commit_refs, extract_pr_numbers)
    artifacts: list = []
    refs: list[str] = []
    prs: list[int] = []
    for t in all_tasks:
        try:
            parsed = _json.loads(t.get("result_text") or "{}")
        except (ValueError, TypeError):
            parsed = {}
        arts = parsed.get("artifacts") if isinstance(parsed, dict) else None
        if not arts:
            continue
        if isinstance(arts, list):
            artifacts.extend(a for a in arts if a not in artifacts)
        for ref in extract_commit_refs(arts):
            if ref not in refs:
                refs.append(ref)
        for n in extract_pr_numbers(arts):
            if n not in prs:
                prs.append(n)
    return artifacts, refs, prs


def _shape_commits(refs: list[str]) -> list[dict]:
    """Spec D2：commits 每项含 {sha, branch}（best-effort，缺一置空串）。"""
    import re as _re
    out = []
    for ref in refs:
        if _re.fullmatch(r"[0-9a-f]{7,64}", ref, _re.IGNORECASE):
            out.append({"sha": ref, "branch": ""})
        else:
            out.append({"sha": "", "branch": ref})
    return out


def _issue_scene_id(repo_key: str, issue_id: str) -> str:
    try:
        from src.api.session_store import get_issue_scene
        sc = get_issue_scene(repo_key, issue_id)
        return (sc[0] if sc and sc[0] else "") or ""
    except Exception as e:  # noqa: BLE001 - 场景信息为增强字段，失败不影响反查主体
        log.debug(f"runs status: scene lookup failed repo={repo_key} issue={issue_id}: {e}")
        return ""


@router.get("/{run_id}", operation_id="runs_status",
            summary="Run status by run_id (read-only)",
            description="Read-only reverse lookup: run_id -> task / takeover session / events "
                        "/ commits / pull requests / artifacts. Repo-scoped: session token must "
                        "match the run's repo; JWT/API key must manage the repo (403 otherwise; "
                        "unknown run_id -> 404 run_not_found).")
def get_run_status(run_id: str, user: dict = Depends(get_current_user_or_api_key)):
    run_id = str(run_id or "").strip()
    if not run_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 run_id"})
    # 形态防护（架构闸 M-2）：LIKE 通配符（%/_) 会放宽 payload 匹配并触发宽扫描；
    # 生成侧恒为 32 位 hex，存量历史行可能是其它无通配符形态（#4362 t12 AC：
    # 任意无通配符 run_id 均可反查 events）。含通配符的输入只跳过 events LIKE
    # 增强项（主体 task/session 精确匹配照常），不断言 404。
    import re as _re
    _form_ok = not _re.search(r"[%_]", run_id)
    db, lock = _rt_pair()
    try:
        with lock:
            c = db.cursor()
            tasks = _load_tasks(c, run_id)
    except Exception as e:
        if _is_missing_column_error(e):
            log.warning(f"runs status: agent_tasks 缺 run_id 列（迁移未跑）run={run_id}: {e}")
            raise _run_not_found(run_id, "迁移未跑/列缺失")
        log.error(f"runs status: agent_tasks lookup failed run={run_id}: {e}")
        raise _run_not_found(run_id)

    try:
        with lock:
            c = db.cursor()
            sessions = _load_sessions(c, run_id)
    except Exception as e:
        if _is_missing_column_error(e):
            log.warning(f"runs status: takeover_sessions 缺 run_id 列（迁移未跑）run={run_id}: {e}")
        else:
            log.error(f"runs status: takeover_sessions lookup failed run={run_id}: {e}")
        sessions = []

    if not tasks and not sessions:
        runs_inc("run_not_found")
        raise _run_not_found(run_id)

    task = tasks[-1] if tasks else {}  # takeover 重派同 run 复用 → 取最新执行实例
    repo_key = task.get("repo_key") or (sessions[0].get("repo_key") if sessions else "")
    if not repo_key:
        raise _run_not_found(run_id)
    try:
        require_repo_access(user, repo_key)
    except HTTPException:
        runs_inc("repo_forbidden")
        raise

    issue_id = task.get("issue_id") or (sessions[0].get("issue_id") if sessions else "")
    events: list[dict] = []
    if not _form_ok:
        # 非规范形态不做 LIKE 反查（events 为增强项，缺省不影响主体）
        log.info(f"runs status: non-canonical run_id form, skipping events LIKE "
                 f"lookup run={run_id[:4]}***")
    else:
        try:
            with lock:
                c = db.cursor()
                events = _load_events(c, repo_key, issue_id, run_id, int(task.get("event_seq") or 0))
        except Exception as e:  # noqa: BLE001 - events 为反查增强项，不阻断主体读取
            log.warning(f"runs status: events lookup failed run={run_id}: {e}")

    runs_inc("ok")
    artifacts, refs, prs = _collect_artifacts(tasks)
    scene_id = _issue_scene_id(repo_key, issue_id)
    node = task.get("agent_type") or (sessions[0].get("agent_type") if sessions else "")
    return {
        "run_id": run_id,
        "generation": int(task.get("generation") or 0),
        "repo_key": repo_key,
        "issue_number": str(issue_id or "").lstrip("#"),
        "scene_id": scene_id,
        "node": node or "",
        "status": task.get("status") or (sessions[0].get("status") if sessions else ""),
        "takeover_session_id": str(sessions[0].get("id") or "") if sessions else "",
        "task_id": task.get("id") or (sessions[0].get("task_id") if sessions else ""),
        "takeover_sessions": sessions,
        "events": events,
        "commits": _shape_commits(refs),
        "pull_requests": [{"number": n} for n in prs],
        "artifacts": artifacts,
        "created_at": task.get("created_at") or (sessions[0].get("created_at") if sessions else ""),
        "updated_at": task.get("completed_at") or task.get("started_at") or "",
    }