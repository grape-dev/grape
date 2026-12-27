from fastapi import APIRouter, Depends, Query

from src.api.deps import require_no_session_token
from src.domains.mgmt.auth.audit import query_org_audit
from src.domains.mgmt.routes.org_repos import _error, _require_org
from src.domains.mgmt.user.org_db import get_member_role

router = APIRouter(prefix="/api/orgs", tags=["orgs"])


@router.get("/{org_id}/audit", operation_id="orgs_audit", summary="Query organization audit logs")
def get_org_audit(
    org_id: str,
    event_type: str = Query("", description="事件类型或前缀（如 org_repo_bind / org_repo_ / org_dispatch_）"),
    limit: int = Query(50, description="每页条数，默认 50、最大 200（越界自动夹取）"),
    offset: int = Query(0, description="偏移量，负数自动夹取为 0"),
    since: str = Query("", description="起始时间 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS"),
    user: dict = Depends(require_no_session_token),
):
    _require_org(org_id)
    if get_member_role(user["id"], org_id) not in ("owner", "admin"):
        raise _error(403, "PERMISSION_DENIED", "Organization admin permission required")
    try:
        return query_org_audit(org_id, event_type=event_type, limit=limit,
                               offset=offset, since=since)
    except ValueError as e:
        raise _error(400, "INVALID_SINCE", str(e))
