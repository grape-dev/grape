from __future__ import annotations
from src.kernel.audit.decorators import audited

import threading

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel

from src.api.deps import require_no_session_token, require_org_api_user
from src.domains.mgmt.auth.audit import log_audit
from src.kernel.config import log
from src.domains.mgmt.user.org_db import (
    bind_managed_repo_to_org,
    get_managed_repo_binding,
    get_managed_repo_bindings,
    get_member_role,
    get_org,
    is_org_personal,
    list_bindable_repos,
    list_org_repos,
    org_exists,
    set_managed_repo_analysis_branch,
    transfer_managed_repo_to_org,
    unbind_managed_repo_from_org,
)
from src.kernel.repo_key import parse_repo_key, to_repo_key

router = APIRouter(prefix="/api/orgs", tags=["orgs"])


class BindRepoBody(BaseModel):
    repo_key: str = ""
    full_name: str = ""
    branch: str = ""


class ConfirmBody(BaseModel):
    confirm: bool = False


class TransferRepoBody(BaseModel):
    target_org_id: str = ""
    target_slug: str = ""
    target_owner: str = ""
    target_org: str = ""


def _schedule_repo_map_analysis(org_id: str, repo_key: str, actor_id: str | int = 0) -> None:
    
    try:
        from src.domains.mgmt.org_provision import org_hub_capabilities
        from src.domains.mgmt.user.org_db import get_org

        _org = get_org(org_id)
        _caps = org_hub_capabilities(_org) if _org else {}
        if _caps.get("capability_probe_errors"):
            
            
            log.warning(f"org repo map capability probe degraded org={org_id}: "
                        f"{_caps.get('capability_probe_errors')}")
        elif not _org or _caps.get("upgrade_required"):
            return
    except Exception as exc:  
        log.warning(f"org repo map capability check failed org={org_id}: {exc}")
        return

    
    
    try:
        from src.domains.mgmt.org_repo_map import (
            NO_ENGINE_ANALYSIS_ERROR, analysis_engine_ready, mark_ai_status)

        
        
        if analysis_engine_ready() is False:
            mark_ai_status(org_id, repo_key, "failed", error=NO_ENGINE_ANALYSIS_ERROR,
                           triggered_by="link")
        else:
            mark_ai_status(org_id, repo_key, "queued", triggered_by="link")
    except Exception as exc:  
        log.warning(f"org repo map mark queued failed org={org_id} repo={repo_key}: {exc}")

    def _run():
        try:
            from src.domains.mgmt import org_analysis

            org_analysis.ensure_analysis_automation(org_id, actor_id=actor_id)
            org_analysis.schedule_all_analysis(
                org_id, trigger="link", delay=org_analysis.ANALYSIS_LINK_DEBOUNCE_SECONDS,
                fallback_repo_key=repo_key, actor_id=actor_id)
        except Exception as exc:  
            from src.kernel.config import log

            log.warning(f"org repo map auto-analyze failed org={org_id} repo={repo_key}: {exc}")
            try:
                from src.domains.mgmt.org_repo_map import mark_ai_status

                mark_ai_status(
                    org_id, repo_key, "failed",
                    error=f"auto analyze schedule failed: {exc}"[:500],
                    triggered_by="link")
            except Exception as exc2:  
                log.warning(f"org repo map failed-status write failed "
                            f"org={org_id} repo={repo_key}: {exc2}")

    threading.Thread(
        target=_run, name=f"org-repo-map-{org_id}-{repo_key}", daemon=True,
    ).start()


def _current_repo_scope(repo_key: str) -> str:
    try:
        from src.domains.authz.vcs_role_sync import repo_scope_for
        return repo_scope_for(repo_key)
    except Exception as exc:  
        log.warning(f"org repo resolve scope failed repo={repo_key}: {exc}")
        return ""


def _org_repo_scope(org_id: str, repo_key: str) -> str:
    try:
        _provider, _owner, repo_name = parse_repo_key(repo_key)
    except Exception:  
        repo_name = ""
    return f"org:{org_id}/repo:{repo_name}" if org_id and repo_name else ""


def _audit_branch_set(org_id: str, repo_key: str, user: dict, old_branch: str,
                      new_branch: str, source: str) -> None:
    log_audit(
        "org_repo_branch_set",
        user_id=user["id"],
        operator_id=user["id"],
        detail={
            "org_id": org_id,
            "repo_key": repo_key,
            "old_branch": str(old_branch or ""),
            "analysis_branch": str(new_branch or ""),
            "source": source,
        },
    )


def _refresh_after_branch_change(org_id: str, repo_key: str, user: dict) -> None:
    _schedule_context_sync(org_id)
    _schedule_repo_map_analysis(org_id, repo_key, user["id"])


def _schedule_context_sync(org_id: str) -> None:
    try:
        from src.domains.mgmt.org_context_repo import schedule_sync

        schedule_sync(org_id)
    except Exception:
        pass


def _error(status: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": status, "error_code": error_code, "message": message},
    )


def _permission_error() -> HTTPException:
    return _error(403, "PERMISSION_DENIED", "Organization admin or repository maintainer/admin permission required")


def _require_org(org_id: str) -> dict:
    org = get_org(org_id)
    if not org:
        raise _error(404, "ORG_NOT_FOUND", "Organization not found")
    return org


def _require_team_org(org_id: str) -> dict:
    org = _require_org(org_id)
    if is_org_personal(org_id):
        raise _error(400, "INVALID_ORG_CONTEXT", "Personal organizations do not support organization repository management")
    return org


def _require_member(user_id: int, org_id: str) -> str:
    _require_org(org_id)
    role = get_member_role(user_id, org_id)
    if not role:
        raise _error(403, "PERMISSION_DENIED", "Not a member of this organization")
    return role


def _require_admin(user_id: int, org_id: str) -> str:
    role = _require_member(user_id, org_id)
    if role not in ("owner", "admin"):
        raise _permission_error()
    return role


def _require_repo_maintainer(user: dict, repo_key: str) -> None:
    try:
        from src.domains.mgmt.auth.repo_roles import is_repo_admin

        if is_repo_admin(user, repo_key):
            return
    except Exception:
        pass
    provider, owner, name = parse_repo_key(repo_key)
    try:
        from src.domains.mgmt.routes.repos import _check_migrate_vcs_permission

        _check_migrate_vcs_permission(user, owner, name, provider or "gitcode")
    except HTTPException as exc:
        if exc.status_code == 403:
            raise _permission_error()
        raise
    except Exception:
        raise _permission_error()


def _normalize_repo_key(body: BindRepoBody) -> str:
    raw = (body.repo_key or body.full_name or "").strip()
    if not raw:
        raise _error(400, "INVALID_REPO", "repo_key is required")
    provider = "gitcode"
    if ":" in raw:
        maybe_provider, rest = raw.split(":", 1)
        maybe_provider = maybe_provider.strip().lower()
        from src.domains.runtime.public import get_platform_card

        if get_platform_card(maybe_provider) is not None:
            provider = maybe_provider
            raw = rest
    parts = raw.split("/", 1)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise _error(400, "INVALID_REPO", "repo_key must be provider:owner/repo or owner/repo")
    return to_repo_key(raw, provider=provider)


def _repo_web_url(repo_key: str) -> str:
    from src.domains.mgmt.repo_web_urls import repo_url

    return repo_url(repo_key)


def _repo_payload(row: dict) -> dict:
    _rk = row.get("repo_key", "")
    return {
        "repo_key": _rk,
        "web_url": _repo_web_url(_rk),
        "repo_owner": row.get("repo_owner", ""),
        "repo_name": row.get("repo_name", ""),
        "full_name": row.get("full_name", ""),
        "org_id": str(row.get("org_id") or ""),
        "is_org_repo": bool(row.get("is_org_repo")),
        "linked_by": str(row.get("linked_by") or ""),
        "linked_at": row.get("linked_at") or "",
        "webhook_id": int(row.get("webhook_id") or 0),
        "analysis_branch": str(row.get("analysis_branch") or ""),
    }


def _binding_or_404(repo_key: str, org_id: str) -> dict:
    row = get_managed_repo_binding(repo_key)
    if not row or str(row.get("org_id") or "") != str(org_id):
        raise _error(404, "REPO_NOT_HOSTED", "Repository is not hosted or does not belong to this organization")
    return row


@router.get("/{org_id}/repos", operation_id="org_repos_list", summary="List organization repositories")
def list_repos(org_id: str, user: dict = Depends(require_org_api_user)):
    _require_member(user["id"], org_id)
    _require_team_org(org_id)
    return {"repos": [_repo_payload(row) for row in list_org_repos(org_id)]}


@router.get("/{org_id}/repos/available", operation_id="org_repos_available",
            summary="List repositories available to link")
def list_available_repos(org_id: str, user: dict = Depends(require_no_session_token),
                         refresh: bool = False):
    _require_member(user["id"], org_id)
    org = _require_team_org(org_id)
    rows = list_bindable_repos(org_id, str(user["id"]))
    org_repo_key = str(org.get("org_repo_key") or "")

    
    
    sync: dict = {}
    inventory_rows: list[dict] = []
    summary_fn = None
    try:
        from src.domains.mgmt.org_repo_inventory import (
            inventory_summary as summary_fn,
            list_inventory_repos,
            maybe_sync_inventory,
        )

        sync = maybe_sync_inventory(org_id, refresh=bool(refresh)) or {}
        inventory_rows = list_inventory_repos(org_id) or []
    except Exception as exc:  
        log.warning(f"org_repos available inventory unavailable org={org_id}: {exc}")
        sync = {"state": {}, "pending": False}

    out: list[dict] = []
    index: dict[str, dict] = {}
    for row in rows:
        item = _repo_payload(row)
        _oid = str(item.get("org_id") or "")
        item["bound_here"] = _oid == str(org_id)
        item["from_personal"] = _oid.isdigit() or is_org_personal(_oid)
        item["is_org_repo"] = (str(item.get("repo_key") or "") == org_repo_key
                              or item["is_org_repo"])
        item["hosted"] = True
        item["org_visible"] = False  
        item["bindable"] = bool(not item["bound_here"] and not item["is_org_repo"])
        item["state"] = ("bound" if item["bound_here"]
                         else ("org_repo" if item["is_org_repo"] else "bindable"))
        item["reason_code"] = ""
        item["reason"] = ""
        out.append(item)
        index[str(item.get("repo_key") or "")] = item

    
    
    
    
    managed = get_managed_repo_bindings(
        [*(str(x.get("repo_key") or "") for x in out),
         *(str(inv.get("repo_key") or "") for inv in inventory_rows)])

    for inv in inventory_rows:
        key = str(inv.get("repo_key") or "")
        if not key:
            continue
        existing = index.get(key)
        if existing is not None:
            existing["org_visible"] = True
            continue
        _provider, _owner, _name = parse_repo_key(key)
        binding = managed.get(key) or {}
        hosted = bool(binding)
        bound_org = str(binding.get("org_id") or "")
        item = {
            "repo_key": key,
            "web_url": _repo_web_url(key),
            "repo_owner": _owner,
            "repo_name": _name,
            "full_name": str(inv.get("full_name") or f"{_owner}/{_name}".strip("/")),
            "org_id": bound_org if bound_org not in ("", "0") else "",
            "is_org_repo": key == org_repo_key,
            "linked_by": "",
            "linked_at": "",
            "webhook_id": 0,
            "analysis_branch": "",
            "bound_here": bound_org == str(org_id) and bool(bound_org),
            "from_personal": bool(binding.get("org_personal")),
            "hosted": hosted,
            "org_visible": True,
            "bindable": False,
            "state": "unhosted",
            "reason_code": "REPO_NOT_HOSTED",
            "reason": "已在组织仓库清单中枚举到，但尚未托管到平台："
                      "先在仓库大厅完成托管，即可在此勾选关联。",
            "map_status": str(inv.get("status") or ""),
        }
        if hosted:
            item["reason_code"] = ""
            item["reason"] = ""
            if item["bound_here"]:
                item["state"] = "bound"
            elif bound_org and bound_org != "0" and not binding.get("org_personal"):
                other = (str(binding.get("org_name") or "").strip()
                         or str(binding.get("org_slug") or "").strip() or bound_org)
                item["state"] = "hosted_other_org"
                item["reason_code"] = "REPO_HOSTED_OTHER_ORG"
                item["reason"] = (f"该仓库已托管并归属组织「{other}」："
                                  "请先在源组织解绑/转移，再关联到本组织。")
            else:
                
                
                item["state"] = "hosted"
                item["reason_code"] = "REPO_ACCESS_REQUIRED"
                item["reason"] = ("该仓库已托管，但当前账号不在其成员/管理员列表中："
                                  "请先在仓库大厅确认访问权限后再关联。")
        out.append(item)
        index[key] = item

    counts = {
        "visible": len([x for x in out if x.get("org_visible")]),
        "listed": len(out),
        "hosted": len([x for x in out if x.get("hosted")]),
        "bindable": len([x for x in out if x.get("bindable")]),
        "bound": len([x for x in out if x.get("bound_here")]),
        "unhosted": len([x for x in out if not x.get("hosted")]),
        "hosted_other_org": len([x for x in out if x.get("state") == "hosted_other_org"]),
    }
    inventory = {}
    if callable(summary_fn):
        try:
            inventory = summary_fn(org_id, state=(sync or {}).get("state"))
        except Exception as exc:  
            log.warning(f"org_repos available inventory summary failed org={org_id}: {exc}")
            inventory = {}
    inventory["pending"] = bool((sync or {}).get("pending"))
    inventory["counts"] = counts
    return {"repos": out, "org_repo_key": org_repo_key, "inventory": inventory}




_BRANCH_LIST_MAX_PAGES = 20


_BATCH_BIND_WORKERS = 4


class _BranchNameList(list):

    truncated = False


def _repo_branch_names(repo_key: str) -> list[str]:
    provider, owner, name = parse_repo_key(repo_key)
    if not (provider and owner and name):
        raise _error(400, "INVALID_REPO_KEY", "Invalid repository key")
    from src.domains.mgmt.user.db import get_repo_token_with_refresh
    from src.domains.runtime.public import VcsApiClient

    token = get_repo_token_with_refresh(repo_key) or ""
    if not token:
        raise _error(503, "BRANCH_LIST_FAILED", "无法查询仓库分支：缺少仓库凭据")
    try:
        branches = VcsApiClient(provider, token, owner, name).list_branches(
            max_pages=_BRANCH_LIST_MAX_PAGES, with_truncation=True)
    except Exception as exc:  
        log.warning(f"org_repos: list branches failed repo={repo_key}: {exc}")
        raise _error(502, "BRANCH_LIST_FAILED", "查询仓库分支失败，请稍后重试") from exc
    truncated = False
    if isinstance(branches, tuple):
        branches, truncated = branches
    names = _BranchNameList()
    for item in branches or []:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict):
            names.append(str(item.get("name") or ""))
    result = _BranchNameList(n for n in names if n)
    result.truncated = bool(truncated)
    return result


def _resolve_analysis_branch(repo_key: str, requested: str = "") -> str:
    branches = _repo_branch_names(repo_key)
    truncated = bool(getattr(branches, "truncated", False))
    requested = str(requested or "").strip()
    if requested:
        if requested not in branches:
            if truncated:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "error_code": "BRANCH_LIST_TRUNCATED",
                    "message": (f"分支列表不完整（超过分页上限），无法确认 "
                                f"'{requested}' 是否存在；请重试"),
                    "branches": branches,
                    "branches_truncated": True,
                })
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "error_code": "INVALID_BRANCH",
                "message": f"分支 '{requested}' 不存在",
                "branches": branches,
            })
        return requested
    if "main" in branches:
        return "main"
    if "dev" in branches:
        return "dev"
    if truncated:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "BRANCH_LIST_TRUNCATED",
            "message": "分支列表不完整（超过分页上限），无法确认默认分支；请重试或指定已知分支",
            "branches": branches,
            "branches_truncated": True,
        })
    raise HTTPException(status_code=400, detail={
        "code": 400,
        "error_code": "BRANCH_REQUIRED",
        "message": "该仓库没有 main/dev 分支，请选择分析分支",
        "branches": branches,
    })


def _bind_one(org: dict, org_id: str, user: dict, repo_key: str,
              branch: str = "", pre_resolved_branch: "str | None" = None,
              pre_authorized: bool = False) -> dict:
    if not pre_authorized:
        _require_repo_maintainer(user, repo_key)

    row = get_managed_repo_binding(repo_key)
    if not row:
        raise _error(404, "REPO_NOT_HOSTED", "Repository is not hosted")
    current_org = str(row.get("org_id") or "")
    if current_org == org_id:
        if branch:
            old_branch = str(row.get("analysis_branch") or "")
            resolved = (pre_resolved_branch if pre_resolved_branch is not None
                        else _resolve_analysis_branch(repo_key, branch))
            set_managed_repo_analysis_branch(repo_key, org_id, resolved)
            if resolved != old_branch:
                _audit_branch_set(org_id, repo_key, user, old_branch, resolved,
                                  source="bind_existing")
                _refresh_after_branch_change(org_id, repo_key, user)
            row = get_managed_repo_binding(repo_key) or row
        return _repo_payload(row)
    allowed_source_org_id = ""
    if current_org:
        if is_org_personal(current_org) or not org_exists(current_org):
            
            allowed_source_org_id = current_org
        else:
            raise _error(409, "REPO_ALREADY_BOUND", "Repository is already bound to another organization")
    resolved_branch = (pre_resolved_branch if pre_resolved_branch is not None
                       else _resolve_analysis_branch(repo_key, branch))
    old_scope = _current_repo_scope(repo_key)
    bind_result = bind_managed_repo_to_org(
        repo_key,
        org_id,
        user["id"],
        is_org_repo=0,
        max_repos=int(org.get("max_repos") or 0),
        allowed_source_org_id=allowed_source_org_id,
        analysis_branch=resolved_branch,
    )
    if bind_result == "already_bound":
        if resolved_branch:
            old_branch = str(row.get("analysis_branch") or "")
            set_managed_repo_analysis_branch(repo_key, org_id, resolved_branch)
            if resolved_branch != old_branch:
                _audit_branch_set(org_id, repo_key, user, old_branch, resolved_branch,
                                  source="bind_already_bound")
                _refresh_after_branch_change(org_id, repo_key, user)
        return _repo_payload(get_managed_repo_binding(repo_key) or row)
    if bind_result == "quota":
        raise _error(409, "ORG_REPO_QUOTA_EXCEEDED", "Organization repository quota exceeded")
    if bind_result == "conflict":
        raise _error(409, "REPO_ALREADY_BOUND", "Repository is already bound to another organization")
    if bind_result == "not_hosted":
        raise _error(404, "REPO_NOT_HOSTED", "Repository is not hosted")
    if bind_result == "busy":
        raise _error(409, "ORG_REPO_BUSY", "Organization repository binding is busy; try again later")
    if bind_result == "protected":
        raise _error(409, "ORG_REPO_PROTECTED", "The organization repository ownership cannot be changed")
    row = get_managed_repo_binding(repo_key) or row
    log_audit(
        "org_repo_bind",
        user_id=user["id"],
        operator_id=user["id"],
        detail={"org_id": org_id, "repo_key": repo_key,
                "analysis_branch": resolved_branch},
    )
    _schedule_context_sync(org_id)
    _schedule_repo_map_analysis(org_id, repo_key, user["id"])
    try:
        from src.domains.authz.vcs_role_sync import (
            enqueue_repo_users, migrate_scope_authz,
        )
        new_scope = _org_repo_scope(org_id, repo_key)
        if old_scope and new_scope and old_scope != new_scope:
            migrate_scope_authz(old_scope, new_scope)
        enqueue_repo_users(repo_key, trigger="org-bind", extra_users=[user["id"]])
    except Exception as exc:  
        log.warning(f"org repo bind vcs role sync failed org={org_id} repo={repo_key}: {exc}")
    return _repo_payload(row)


@router.post("/{org_id}/repos", operation_id="org_repos_bind", summary="Link managed repository to organization")
@audited
def bind_repo(org_id: str, body: BindRepoBody, user: dict = Depends(require_no_session_token)):
    org = _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    repo_key = _normalize_repo_key(body)
    return _bind_one(org, org_id, user, repo_key, branch=body.branch)


class BindReposBatchBody(BaseModel):
    repo_keys: list[str] = []
    branches: dict[str, str] = {}


class RepoBranchBody(BaseModel):
    branch: str = ""


@router.post("/{org_id}/repos/batch", operation_id="org_repos_bind_batch",
             summary="Batch link managed repositories")
@audited
def bind_repos_batch(org_id: str, body: BindReposBatchBody,
                     user: dict = Depends(require_no_session_token)):
    from concurrent.futures import ThreadPoolExecutor

    org = _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    seen: set[str] = set()
    slots: list[dict] = []
    for raw in body.repo_keys or []:
        try:
            repo_key = _normalize_repo_key(BindRepoBody(repo_key=raw))
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            slots.append({
                "raw": str(raw or ""), "repo_key": "", "branch": "",
                "error": {
                    "error_code": detail.get("error_code") or f"HTTP_{exc.status_code}",
                    "message": detail.get("message") or str(exc.detail),
                },
            })
            continue
        if repo_key in seen:
            continue
        seen.add(repo_key)
        branches = body.branches or {}
        slots.append({
            "raw": str(raw or ""),
            "repo_key": repo_key,
            "branch": str(branches.get(raw) or branches.get(repo_key) or ""),
            "error": None,
        })

    pending = [s for s in slots if not s["error"]]
    resolved: dict[str, str] = {}
    if pending:
        with ThreadPoolExecutor(
                max_workers=min(_BATCH_BIND_WORKERS, len(pending))) as pool:
            def _prepare(slot):
                
                
                _require_repo_maintainer(user, slot["repo_key"])
                return _resolve_analysis_branch(slot["repo_key"], slot["branch"])

            futures = {
                pool.submit(_prepare, s): s["repo_key"] for s in pending
            }
            for fut, repo_key in list(futures.items()):
                try:
                    resolved[repo_key] = fut.result()
                except HTTPException as exc:
                    detail = exc.detail if isinstance(exc.detail, dict) else {}
                    for s in pending:
                        if s["repo_key"] == repo_key:
                            s["error"] = {
                                "error_code": (detail.get("error_code")
                                               or f"HTTP_{exc.status_code}"),
                                "message": detail.get("message") or str(exc.detail),
                            }
                            break
                except Exception as exc:  
                    for s in pending:
                        if s["repo_key"] == repo_key:
                            s["error"] = {
                                "error_code": "INTERNAL_ERROR",
                                "message": str(exc),
                            }
                            break

    results: list[dict] = []
    for slot in slots:
        if slot["error"]:
            results.append({
                "repo_key": slot["repo_key"] or slot["raw"],
                "ok": False,
                **slot["error"],
            })
            continue
        try:
            payload = _bind_one(
                org, org_id, user, slot["repo_key"],
                branch=slot["branch"],
                pre_resolved_branch=resolved.get(slot["repo_key"]),
                pre_authorized=True,
            )
            results.append({
                "repo_key": slot["repo_key"], "ok": True, "repo": payload})
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            results.append({
                "repo_key": slot["repo_key"],
                "ok": False,
                "error_code": detail.get("error_code") or f"HTTP_{exc.status_code}",
                "message": detail.get("message") or str(exc.detail),
            })
    bound = sum(1 for r in results if r["ok"])
    return {"ok": bound == len(results), "results": results,
            "bound": bound, "failed": len(results) - bound}


@router.put("/{org_id}/repos/{repo_key:path}/branch",
            operation_id="org_repos_branch_update",
            summary="Update linked repository analysis branch")
@audited
def update_repo_branch(org_id: str, repo_key: str, body: RepoBranchBody,
                       user: dict = Depends(require_no_session_token)):
    _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    row = _binding_or_404(_normalize_repo_key(BindRepoBody(repo_key=repo_key)), org_id)
    if bool(row.get("is_org_repo")):
        raise _error(400, "ORG_REPO_NOT_ANALYZED", "组织自动仓库不参与仓库地图分析")
    repo_key = str(row.get("repo_key") or repo_key)
    
    _require_repo_maintainer(user, repo_key)
    resolved = _resolve_analysis_branch(repo_key, body.branch)
    old_branch = str(row.get("analysis_branch") or "")
    if resolved == old_branch:
        return {
            "ok": True, "repo_key": repo_key, "analysis_branch": resolved,
            "changed": False, "analysis_triggered": False,
            "analysis": {"scheduled": False, "reason": "unchanged"},
        }
    set_managed_repo_analysis_branch(repo_key, org_id, resolved)
    _audit_branch_set(org_id, repo_key, user, old_branch, resolved,
                      source="branch_endpoint")
    _refresh_after_branch_change(org_id, repo_key, user)
    return {
        "ok": True, "repo_key": repo_key, "analysis_branch": resolved,
        "changed": True, "analysis_triggered": True,
        "analysis": {"scheduled": True, "trigger": "branch_change"},
    }


@router.post("/{org_id}/repos/{repo_key:path}/transfer",
             operation_id="org_repos_transfer", summary="Transfer organization repository")
@audited
def transfer_repo(org_id: str, repo_key: str, body: TransferRepoBody,
                  user: dict = Depends(require_no_session_token)):
    _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    source_key = _normalize_repo_key(BindRepoBody(repo_key=repo_key))

    target_org_id = str(body.target_org_id or "")
    target_key = (body.target_slug or body.target_owner or body.target_org or "").strip()
    if not target_org_id and target_key:
        from src.domains.mgmt.user.org_db import get_org_by_slug

        target = get_org_by_slug(target_key)
        target_org_id = str((target or {}).get("id") or "")
    if not target_org_id:
        raise _error(400, "INVALID_ORG_CONTEXT", "Target organization is required")
    target_org = _require_team_org(target_org_id)
    _require_admin(user["id"], target_org_id)
    if target_org_id == org_id:
        raise _error(400, "INVALID_ORG_CONTEXT", "Target organization must differ from the source organization")

    row = _binding_or_404(source_key, org_id)
    if bool(row.get("is_org_repo")):
        raise _error(409, "ORG_REPO_PROTECTED", "The organization repository cannot be transferred")
    _require_repo_maintainer(user, source_key)
    old_scope = _current_repo_scope(source_key)
    transfer_result = transfer_managed_repo_to_org(
        source_key,
        org_id,
        target_org_id,
        user["id"],
        max_repos=int(target_org.get("max_repos") or 0),
    )
    if transfer_result == "quota":
        raise _error(409, "ORG_REPO_QUOTA_EXCEEDED", "Organization repository quota exceeded")
    if transfer_result == "busy":
        raise _error(409, "ORG_REPO_BUSY", "Organization repository binding is busy; try again later")
    if transfer_result == "protected":
        raise _error(409, "ORG_REPO_PROTECTED", "The organization repository cannot be transferred")
    if transfer_result != "transferred":
        raise _error(409, "REPO_ALREADY_BOUND", "Repository transfer preconditions changed; refresh and retry")
    log_audit(
        "org_repo_transfer",
        user_id=user["id"],
        operator_id=user["id"],
        detail={
            "repo_key": source_key,
            "source_org_id": org_id,
            "target_org_id": target_org_id,
        },
    )
    try:
        from src.domains.authz.vcs_role_sync import (
            enqueue_repo_users, migrate_scope_authz,
        )
        new_scope = _org_repo_scope(target_org_id, source_key)
        if old_scope and new_scope and old_scope != new_scope:
            migrate_scope_authz(old_scope, new_scope)
        enqueue_repo_users(source_key, trigger="org-transfer", extra_users=[user["id"]])
    except Exception as exc:  
        log.warning(f"org repo transfer vcs role sync failed repo={source_key}: {exc}")
    _schedule_context_sync(org_id)
    _schedule_context_sync(target_org_id)
    try:
        from src.domains.mgmt import org_analysis

        org_analysis.ensure_analysis_automation(target_org_id, actor_id=user["id"])
    except Exception as ensure_exc:  
        from src.kernel.config import log as _log

        _log.warning(f"org analysis automation ensure failed org={target_org_id}: {ensure_exc}")
    return _repo_payload(get_managed_repo_binding(source_key) or row)


@router.delete("/{org_id}/repos/{repo_key:path}",
               operation_id="org_repos_unbind", summary="Unlink organization repository")
@audited
def unbind_repo(org_id: str, repo_key: str,
                body: ConfirmBody | None = Body(default=None),
                confirm: bool = False,
                user: dict = Depends(require_no_session_token)):
    _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    if not (confirm or (body and body.confirm)):
        raise _error(400, "INVALID_REPO", "Unbinding requires confirm=true")
    normalized = _normalize_repo_key(BindRepoBody(repo_key=repo_key))
    row = _binding_or_404(normalized, org_id)
    if bool(row.get("is_org_repo")):
        raise _error(409, "ORG_REPO_PROTECTED", "The organization repository cannot be unbound")
    _require_repo_maintainer(user, normalized)
    unbind_result = unbind_managed_repo_from_org(normalized, org_id)
    if unbind_result == "dispatch_running":
        raise _error(409, "ORG_REPO_DISPATCH_RUNNING", "Repository has running dispatch tasks and cannot be unbound yet")
    if unbind_result == "protected":
        raise _error(409, "ORG_REPO_PROTECTED", "The organization repository cannot be unbound")
    if unbind_result == "busy":
        raise _error(409, "ORG_REPO_BUSY", "Organization repository binding is busy; try again later")
    if unbind_result != "unbound":
        raise _error(404, "REPO_NOT_HOSTED", "Repository is not hosted or does not belong to this organization")
    log_audit(
        "org_repo_unbind",
        user_id=user["id"],
        operator_id=user["id"],
        detail={"org_id": org_id, "repo_key": normalized},
    )
    _schedule_context_sync(org_id)
    return {"ok": True, "repo_key": normalized, "org_id": ""}




@router.get("/{org_id}/repo-map", operation_id="org_repo_map_list",
            summary="List organization repository map")
def list_org_repo_map(org_id: str, user: dict = Depends(require_org_api_user)):
    _require_member(user["id"], org_id)
    _require_team_org(org_id)
    from src.domains.mgmt.org_repo_map import list_repo_map

    return list_repo_map(org_id)


@router.post("/{org_id}/repo-map/analyze", operation_id="org_repo_map_analyze_all",
             summary="Analyze all organization repositories")
@audited
def analyze_org_repo_map(org_id: str, user: dict = Depends(require_no_session_token)):
    org = _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    from src.domains.mgmt.org_provision import org_hub_capabilities

    if org_hub_capabilities(org).get("upgrade_required"):
        raise _error(409, "ORG_HUB_MISSING",
                     "Organization has not been upgraded; provision its organization repository first")
    from src.domains.mgmt.org_repo_map import analyze_all

    result = analyze_all(org_id, actor_id=str(user["id"]))
    log_audit(
        "org_repo_map_analyze_all",
        user_id=str(user["id"]), operator_id=str(user["id"]),
        detail={"org_id": org_id, "queued": int(result.get("queued") or 0)},
    )
    return result


@router.get("/{org_id}/repo-map/recall", operation_id="org_repo_map_recall",
            summary="Recall target repositories by requirement")
def recall_org_repo_map(org_id: str, q: str = "", limit: int = 3,
                        user: dict = Depends(require_org_api_user)):
    _require_member(user["id"], org_id)
    _require_team_org(org_id)
    from src.domains.mgmt.org_repo_map import recall_targets

    return recall_targets(org_id, q, limit=limit)


@router.get("/{org_id}/repo-map/summary", operation_id="org_repo_map_summary",
            summary="Get the aggregate repository map summary")
def get_org_repo_map_summary(org_id: str, user: dict = Depends(require_org_api_user)):
    _require_member(user["id"], org_id)
    _require_team_org(org_id)
    from src.domains.mgmt.org_repo_map import repo_map_summary

    return repo_map_summary(org_id)


@router.post("/{org_id}/repo-map/sync", operation_id="org_repo_map_sync",
             summary="Ensure repository map documents exist in the org repository")
@audited
def sync_org_repo_map(org_id: str, user: dict = Depends(require_org_api_user)):
    _require_member(user["id"], org_id)
    _require_team_org(org_id)
    from src.domains.mgmt.org_context_repo import ensure_repo_map_summary_file
    from src.domains.mgmt.org_repo_map import repo_map_summary

    ok = ensure_repo_map_summary_file(org_id)
    log_audit(
        "org_repo_map_sync",
        user_id=str(user["id"]), operator_id=str(user["id"]),
        detail={"org_id": org_id, "ok": bool(ok)},
    )
    data = repo_map_summary(org_id)
    return {"ok": bool(ok), "branch": data.get("branch"),
            "path": data.get("path"), "url": data.get("url")}


@router.get("/{org_id}/repo-map/{repo_key:path}", operation_id="org_repo_map_detail",
            summary="Get repository map summary")
def get_org_repo_map(org_id: str, repo_key: str, user: dict = Depends(require_org_api_user)):
    _require_member(user["id"], org_id)
    _require_team_org(org_id)
    from src.domains.mgmt.org_repo_map import get_map

    data = get_map(org_id, repo_key)
    if not data:
        raise _error(404, "REPO_MAP_NOT_FOUND", "Repository map has not been generated yet")
    return data


@router.post("/{org_id}/repo-map/{repo_key:path}/analyze",
             operation_id="org_repo_map_analyze_one",
             summary="Analyze one organization repository")
@audited
def analyze_one_org_repo_map(org_id: str, repo_key: str,
                             user: dict = Depends(require_no_session_token)):
    org = _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    from src.domains.mgmt.org_provision import org_hub_capabilities

    if org_hub_capabilities(org).get("upgrade_required"):
        raise _error(409, "ORG_HUB_MISSING",
                     "Organization has not been upgraded; provision its organization repository first")
    from src.domains.mgmt.org_repo_map import analyze_repo

    try:
        data = analyze_repo(org_id, repo_key, actor_id=str(user["id"]))
    except ValueError:
        raise _error(404, "REPO_NOT_IN_ORG", "Repository is not linked to this organization")
    log_audit(
        "org_repo_map_analyze",
        user_id=str(user["id"]), operator_id=str(user["id"]),
        detail={"org_id": org_id, "repo_key": repo_key},
    )
    return data
