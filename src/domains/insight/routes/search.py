import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from src.api.deps import require_no_session_token
from src.domains.mgmt import public as _mgmt_repos
from src.domains.runtime import public as runtime_public

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/search", tags=["search"])


@router.get("", operation_id="search_global", summary="Global search", description="Global search across events/repos/agents within the current user's accessible repos.")
def global_search(q: str = Query("", min_length=1),
                        type: str = Query("all", pattern="^(all|event|repo|agent)$"),
                        user: dict = Depends(require_no_session_token)):
    results = {"events": [], "repos": [], "agents": []}
    q_lower = q.lower()
    _cap = runtime_public.search_max_results()

    managed = _mgmt_repos.managed_repos_for_user(str(user.get("id") or ""))
    user_repo_keys = {r["repo_key"] for r in managed}

    if type in ("all", "event"):
        try:
            # 原语返回 seq 倒序前 10 行候选；可见仓库过滤仍留在本处：
            # 库层 LIMIT 先于过滤生效，下推到 SQL 会改变结果集。
            results["events"] = [
                {"seq": r[0], "repo_key": r[1], "event_type": r[2], "title": r[3] or r[2], "status": r[4]}
                for r in runtime_public.events_search_global(q)
                if r[1] in user_repo_keys  # 仅返回当前用户有权访问的仓库事件
            ][:_cap]
        except runtime_public.SearchTimeoutError as e:
            raise HTTPException(
                status_code=504,
                detail=runtime_public.search_timeout_detail(e, "events")) from e
        except Exception as e:
            log.debug("search: events lookup failed: %s", e)

    if type in ("all", "repo"):
        for r in managed:
            if q_lower in r.get("full_name", "").lower():
                results["repos"].append({
                    "full_name": r["full_name"],
                    "role": "Admin" if r.get("is_admin") else "Member",
                })
        results["repos"] = results["repos"][:_cap]

    if type in ("all", "agent"):
        try:
            for r in runtime_public.agent_types_search_global(q):
                results["agents"].append({
                    "name": r[0], "display_name": r[1] or r[0], "icon": r[2] or "",
                })
            results["agents"] = results["agents"][:_cap]
        except runtime_public.SearchTimeoutError as e:
            raise HTTPException(
                status_code=504,
                detail=runtime_public.search_timeout_detail(e, "agent")) from e
        except Exception as e:
            log.debug("search: agent types lookup failed: %s", e)

    return results