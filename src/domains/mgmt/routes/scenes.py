from src.kernel.audit.decorators import audited

import json, os, re, threading, time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi.responses import JSONResponse
from src.domains.mgmt.scene_env_detect import start_detect_job as _start_detect_job
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Query, Request, Response
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE

from pydantic import BaseModel

from src.kernel.domain_db import cursor as _domain_cursor
from src.kernel.user_ids import norm_uid
from src.kernel.org_scope import engine_visible_for_org
from src.api.deps import get_current_user_or_api_key, require_no_session_token, require_org_member
from src.api.auth_caps import bound_repo_key, is_repo_session, is_worker_or_api_key
from src.api.oauth_token import with_oauth_token

from src.kernel.config import log
from src.kernel.handoff_instruction import (
    HANDOFF_EVALUATION_TYPES, HANDOFF_TEMPLATE_VALUES)
from src.kernel.git_ref import validate_branch_name, validate_source_ref
from src.kernel.tags import MAX_TAGS, encode_tags, prepare_tags, suggest_tags

from src.domains.runtime import public as _rt_scenes

from src.domains.mgmt.routes import _vcs_error_map
from src.kernel.subgroup_routing import add_subgroup_routes

router = APIRouter(prefix="/api/scenes", tags=["scenes"])

EXPERIENCE_TEMPLATE_CREATE_TIMEOUT = 45

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-skill-mapping.json")

_HOST_WARNING_PREFIX = "托管配置失败："

def _host_error_message(exc) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("message") or "")
    if isinstance(detail, str):
        return detail
    return ""

_BRANCHES_CACHE_TTL = 90.0
_MAX_LINKED_REPOS = 5
_DEFAULT_WORK_BRANCH = "main"

_BRANCHES_MAX_PAGES = 20

_SCENE_COMMENT_PAGE_DEFAULT = 20
_SCENE_COMMENT_PAGE_MAX = 50
_SCENE_COMMENT_MAX = 1000
_SCENE_COMMENT_NAME_MAX = 128

_branches_cache: dict = {}

_branches_cache_lock = threading.Lock()

def _branches_cache_key(provider: str, owner: str, repo: str) -> str:
    return f"{provider}:{owner}/{repo}"

def _branches_cache_get(key: str):
    with _branches_cache_lock:
        entry = _branches_cache.get(key)
        if entry and time.time() - entry[0] < _BRANCHES_CACHE_TTL:
            return entry[1]
    return None

def _branches_cache_put(key: str, payload: dict):
    with _branches_cache_lock:
        _branches_cache[key] = (time.time(), payload)

def _branches_cache_invalidate(owner: str, repo: str):
    with _branches_cache_lock:
        try:
            from src.domains.runtime.public import list_vcs_platforms as _lvp
            _pros = _lvp() or []
        except Exception:
            _pros = []
        for prov in _pros:
            _branches_cache.pop(_branches_cache_key(prov, owner, repo), None)

def _resolve_repo_key(repo: str) -> str:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo)
    if ":" in repo:
        return rk
    try:
        from src.kernel.repo_key import repo_key_candidates
        _rks = tuple(repo_key_candidates(repo))
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            c = _db.cursor()
            row = c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({','.join('?' * len(_rks))}) LIMIT 1",
                            _rks).fetchone()
        if row:
            return row[0]
        log.warning("_resolve_repo_key: repo not in managed_repos repo=%s repo_key=%s",
                    repo, rk, extra={"repo": repo, "repo_key": rk})
    except Exception as exc:
        log.warning(f"_resolve_repo_key failed repo={repo} repo_key={rk}: "
                    f"exc_type={type(exc).__name__}: {exc}",
                    extra={"repo": repo, "repo_key": rk,
                           "exc_type": type(exc).__name__})
    return rk


class _SceneUserIdentityMissing(RuntimeError):
    pass


def _scene_user_provider(user: dict) -> str:
    try:
        from src.domains.runtime.public import list_vcs_platforms
        _catalog = list(list_vcs_platforms())
    except Exception:
        _catalog = []
    try:
        from src.domains.mgmt.auth.grape_account_db import list_platform_links
        _bound = {i.get("provider") for i in (list_platform_links(str(user.get("id") or "")) or [])
                  if i.get("provider")}
    except Exception:
        _bound = set()
    if not _catalog or not _bound:
        return ""
    _login = (user.get("login_provider") or "").strip()
    _ordered = [p for p in _catalog if p in _bound]
    _ordered.sort(key=lambda p: 0 if p == _login else 1)
    return _ordered[0] if _ordered else ""


def _scene_user_login_via_card(user: dict, provider: str) -> str:
    from src.domains.mgmt.vcs import create_provider
    from src.domains.runtime.public import get_platform_card

    _prov = create_provider(provider)
    _card = get_platform_card(provider)
    _name = _card.name if _card is not None else provider

    def _get_login(token):
        login = _prov.get_user_login(token)
        if not login:
            raise _SceneUserIdentityMissing(f"{_name} API GET /user returned empty login: no usable user identity")
        return login

    return with_oauth_token(user, provider, _get_login)


def _resolve_scene_repo_key(repo: str, user: dict) -> str:
    _u = user or {}
    _is_session = is_repo_session(_u)
    _tok_repo = bound_repo_key(_u)
    if repo:
        if _is_session and not _tok_repo:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_OUT_OF_SESSION_SCOPE",
                "message": "会话 token 未绑定仓库，不能指定 repo 读取场景"})
        from src.kernel.repo_key import bare_matches, same_repo_key
        if bare_matches(_tok_repo, repo):
            return _tok_repo
        _repo_key = _resolve_repo_key(repo)
        if _tok_repo and _repo_key and not same_repo_key(_repo_key, _tok_repo):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_OUT_OF_SESSION_SCOPE",
                "message": "会话 token 只能读取其绑定仓库的场景（requested=%s, bound=%s）"
                           % (_repo_key, _tok_repo)})
        return _repo_key
    if _tok_repo:
        return _tok_repo
    try:
        from src.kernel.config import repo_var
        _ctx_repo = repo_var.get()
        if _ctx_repo:
            return _ctx_repo if ":" in _ctx_repo else _resolve_repo_key(_ctx_repo)
    except Exception:
        pass
    return ""

def _is_api_key(user: dict) -> bool:
    return str((user or {}).get("auth_type") or "") == "api_key"


def _require_scene_repo_read(user: dict, repo_key: str) -> None:
    if not repo_key:
        return
    from src.api.deps import guard_repo_read
    guard_repo_read(user, "repo.scene.read", repo_key)


def _require_scene_repo_write(user: dict, repo_key: str, capability: str = "repo.scene.update") -> None:
    if not repo_key:
        return
    if _is_api_key(user):
        from src.api.authz_pep_guard import guard_repo
        from src.kernel.repo_key import split_owner_repo
        owner, repo = split_owner_repo(repo_key)
        guard_repo(user, capability, owner, repo)
        return
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, capability)


def _scene_row_exists(scene_id: str, repo_key: str) -> bool:
    if not scene_id:
        return False
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                (scene_id, repo_key))
            return c.fetchone() is not None
    except Exception:
        return False

SCENE_ERR_NOT_FOUND = "scene_not_found"
SCENE_ERR_NO_BINDING = "scene_no_binding"
SCENE_ERR_FORBIDDEN = "scene_forbidden"

_SCENE_ERR_STATUS = {
    SCENE_ERR_NOT_FOUND: 404,
    SCENE_ERR_NO_BINDING: 409,
    SCENE_ERR_FORBIDDEN: 403,
}

_SCENE_ERR_ALTERNATIVE = (
    "如需查看当前 Issue 的流水线阶段与执行进度，可改用 issues detail 的 "
    "pipeline.segments（grape issues detail --number <N>）；跨仓库场景请附 "
    "--repo <owner/repo> 后重试；无绑定场景可先在场景中心为该 Issue 选择流水线。"
)


def _scene_error(error_code: str, message: str, **extra) -> HTTPException:
    _status = _SCENE_ERR_STATUS[error_code]
    detail = {
        "code": _status,
        "error_code": error_code,
        "message": message,
        "alternative": _SCENE_ERR_ALTERNATIVE,
    }
    for _k, _v in extra.items():
        if _v not in (None, ""):
            detail[_k] = _v
    return HTTPException(status_code=_status, detail=detail)


def _normalize_issue_id(issue_number) -> str:
    _raw = str(issue_number or "").strip().lstrip("#")
    if not _raw or not _raw.isdigit():
        return ""
    return f"#{_raw}"


def _scene_row_exists_in_other_repo(scene_id: str, repo_key: str) -> bool:
    if not scene_id or not repo_key:
        return False
    try:
        from src.kernel.repo_key import parse_repo_key
        _provider = parse_repo_key(repo_key)[0] or ""
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            if _provider:
                c.execute(
                    "SELECT 1 FROM devops_pipeline_scene "
                    "WHERE scene_id=? AND repo_key<>? AND is_active=1 "
                    "AND substr(repo_key, 1, ?) = ? LIMIT 1",
                    (scene_id, repo_key, len(_provider) + 1, f"{_provider}:"))
            else:
                c.execute(
                    "SELECT 1 FROM devops_pipeline_scene "
                    "WHERE scene_id=? AND repo_key<>? AND is_active=1 LIMIT 1",
                    (scene_id, repo_key))
            return c.fetchone() is not None
    except Exception:
        return False


def _session_task_issue_repo(user: dict) -> tuple:
    _u = user or {}
    if not is_repo_session(_u) or not _u.get("session_key"):
        return "", ""
    _session_key = _u["session_key"]
    _repo_key = _u.get("repo_key") or ""
    _issue_id = ""
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            from src.kernel.domain_read import runtime_lib as _ru_lib_6e9804_f
            _ru_lib_6e9804 = _ru_lib_6e9804_f(foreign_only=True)
            if _ru_lib_6e9804 is not None:
                _row = _ru_lib_6e9804.read_one("agent_tasks_6e9804", (_session_key,))
            else:
                _row = _rt_scenes.task_issue_repo(_session_key)
        if _row:
            _issue_id = _row[0] or ""
            _repo_key = _row[1] or _repo_key
    except Exception:
        return "", ""
    return _issue_id, _repo_key


def _resolve_issue_scene_context(repo: str, repo_key: str, user: dict,
                                 issue_number) -> dict:
    _u = user or {}
    _raw_issue = issue_number if isinstance(issue_number, str) else ""
    _explicit = bool(_raw_issue.strip())
    _issue_id = ""
    _ctx_repo = repo_key or ""
    if _explicit:
        _issue_id = _normalize_issue_id(_raw_issue)
        if not _issue_id:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "invalid_issue_number",
                "message": "issue_number 必须为 Issue 编号（如 4502 或 '#4502'）"})
        _session_issue, _session_repo = _session_task_issue_repo(user)
        if _u.get("auth_type") == "session_token":
            _bound_repo = _u.get("repo_key") or _session_repo or ""
            if not repo and _bound_repo:
                _ctx_repo = _bound_repo
            if _bound_repo and _ctx_repo == _bound_repo:
                try:
                    from src.domains.runtime.a2a_repo_scope import IssueRepoScope
                    from src.api.session_store import get_issue_bound_scene
                    _other = IssueRepoScope(_bound_repo).other_repo_with_issue(_issue_id)
                    _bound_here = bool(get_issue_bound_scene(_bound_repo, _issue_id)[0])
                except Exception as exc:
                    log.error(f"scenes: cross-repo guard degraded issue={_issue_id} "
                              f"repo_key={_bound_repo}: {exc}")
                    raise _scene_error(
                        "scene_forbidden",
                        f"Issue {_issue_id} 归属校验暂不可用，已保守拒绝",
                        issue=_issue_id, repo_key=_bound_repo,
                        degraded="issue_repo_lookup_failed") from exc
                if _other and not _bound_here:
                    raise _scene_error(
                        "scene_forbidden",
                        f"Issue {_issue_id} 不属于当前会话绑定的仓库 {_bound_repo}"
                        f"（同 provider 下位于 {_other}），无权访问其场景",
                        issue=_issue_id, repo_key=_bound_repo)
        if not _ctx_repo:
            return {"issue_id": _issue_id, "repo_key": "", "bound_scene_id": "",
                    "effective_scene_id": "", "scene_source": "", "explicit": True}
    else:
        _session_issue, _session_repo = _session_task_issue_repo(user)
        if _session_issue:
            _issue_id = _session_issue
            _ctx_repo = _session_repo or _ctx_repo
        if not _issue_id:
            return {"issue_id": "", "repo_key": _ctx_repo, "bound_scene_id": "",
                    "effective_scene_id": "", "scene_source": "", "explicit": False}

    try:
        from src.api.session_store import get_issue_bound_scene, get_issue_scene
        _bound_scene, _ = get_issue_bound_scene(_ctx_repo, _issue_id)
        if _bound_scene:
            return {"issue_id": _issue_id, "repo_key": _ctx_repo,
                    "bound_scene_id": _bound_scene,
                    "effective_scene_id": _bound_scene,
                    "scene_source": "issue_binding", "explicit": _explicit}
        _effective_scene, _ = get_issue_scene(_ctx_repo, _issue_id)
    except Exception:
        _bound_scene, _effective_scene = "", ""
    return {"issue_id": _issue_id, "repo_key": _ctx_repo,
            "bound_scene_id": _bound_scene or "",
            "effective_scene_id": _effective_scene or "",
            "scene_source": "repo_default" if _effective_scene else "",
            "explicit": _explicit}


def _resolve_session_bound_scene(scene_id: str, user: dict):
    _issue_id, _repo_key = _session_task_issue_repo(user)
    if not _issue_id or not _repo_key:
        return None
    try:
        from src.api.session_store import get_issue_scene
        _bound_scene_id, _ = get_issue_scene(_repo_key, _issue_id)
    except Exception:
        return None
    if not _bound_scene_id or _bound_scene_id != scene_id:
        return None
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    return get_pipeline_config(scene_id, repo_key=_repo_key)

def _load_scenes() -> dict:
    if not os.path.exists(_CONFIG_PATH):
        return {}
    with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("scenes", {})

@router.get("", operation_id="scenes_list", summary="List scenes", description="Lists all available scenes for a repo (repo-scoped, non-official). Supports page/page_size (page omitted -> full list, backward compatible) and optional q (name/display_name/description LIKE search) + sort (id/latest); always returns total.")
def list_scenes(user: dict = Depends(get_current_user_or_api_key), repo: str = "",
                page: int = Query(default=None, ge=1),
                page_size: int = Query(default=20, ge=1, le=100),
                q: str = Query(default="", max_length=100),
                sort: str = Query(default="id", pattern="^(id|latest)$"),
                fields: str = Query(default="", pattern="^(|minimal)$")):
    from src.domains.mgmt.pipeline_config import get_scenes, _count_scenes_from_db
    repo_key = _resolve_scene_repo_key(repo, user)
    _require_scene_repo_read(user, repo_key)
    if not isinstance(page, int) or page < 1:
        page = None
    if not isinstance(page_size, int) or page_size < 1:
        page_size = 20
    if not isinstance(q, str):
        q = ""
    if sort not in ("id", "latest"):
        sort = "id"
    _minimal = (fields == "minimal")
    total = _count_scenes_from_db(repo_key, q=q)
    if page is not None:
        _start = (page - 1) * page_size
        scenes = get_scenes(repo_key=repo_key, limit=page_size, offset=_start, q=q, sort=sort, minimal=_minimal)
    else:
        scenes = get_scenes(repo_key=repo_key, q=q, sort=sort, minimal=_minimal)
    if not _minimal:
        from src.domains.runtime.scene_precheck import scene_skill_readiness
        _uid_ctx = user.get("id", "")
        for s in scenes:
            ready, missing_skills = True, []
            if str(s.get("scene_type") or "") == "org":
                _rd = scene_skill_readiness(s.get("nodes") or [], repo_key, _uid_ctx)
                ready, missing_skills = bool(_rd.get("ready")), list(_rd.get("missing") or [])
            s["ready"] = ready
            s["missing_skills"] = missing_skills
    return {"scenes": scenes, "total": total}


def _require_hosted_repo_read(
        repo: str = "",
        user: dict = Depends(get_current_user_or_api_key)) -> None:
    if not repo or is_worker_or_api_key(user):
        return
    from src.domains.mgmt.repo_hosting import UnhostedRepoError, is_repo_hosted
    if not is_repo_hosted(repo):
        raise UnhostedRepoError(owner=repo)


@router.get("/with-pipeline", operation_id="scenes_with_pipeline", summary="List scenes with pipeline", description="Scenes with their pipeline config (description, work branch, creator). Reuses nodes_json from the single DB query. Supports page/page_size (page omitted -> full list) and optional q/sort/created_by like /scenes; always returns total; carries card fields (icon/scope/created_by/pin) so the dashboard can use it as its single scene-list source; enrichment (skill display names) runs only for the returned page.", dependencies=[Depends(_require_hosted_repo_read)])
def list_scenes_with_pipeline(user: dict = Depends(get_current_user_or_api_key), repo: str = "",
                              page: Optional[int] = Query(default=None, ge=1),
                              page_size: int = Query(default=20, ge=1, le=100),
                              q: str = Query(default="", max_length=100),
                              sort: str = Query(default="id", pattern="^(id|latest)$"),
                              created_by: str = Query(default="", max_length=100)):
    from src.domains.mgmt.pipeline_config import (get_scenes, get_pipeline_config,
                                                   count_scene_scopes)
    from src.kernel.repo_key import to_repo_key
    repo_key = _resolve_scene_repo_key(repo, user)
    _require_scene_repo_read(user, repo_key)
    if not isinstance(page, int) or page < 1:
        page = None
    if not isinstance(page_size, int) or page_size < 1:
        page_size = 20
    if not isinstance(q, str):
        q = ""
    if not isinstance(created_by, str):
        created_by = ""
    created_by = created_by.strip()
    if sort not in ("id", "latest"):
        sort = "id"
    _me = str(user.get("username") or "").strip()
    _totals = count_scene_scopes(repo_key, q=q, created_by=created_by, mine=_me)
    _total = int(_totals.get("total") or 0)
    _mine_total = _totals.get("mine_total")
    _all_total = _totals.get("all_total")
    if page is not None:
        _start = (page - 1) * page_size
        scene_list = get_scenes(repo_key=repo_key, limit=page_size, offset=_start,
                                q=q, sort=sort, created_by=created_by)
    else:
        scene_list = get_scenes(repo_key=repo_key, q=q, sort=sort, created_by=created_by)

    from src.api.skill_display import build_skill_display_map, resolve_node_skill_display
    _uid_ctx = user.get("id", "")
    skill_display_map = build_skill_display_map(repo_key=repo_key, user_id=_uid_ctx,
                                                allow_user=False)

    from src.api.scene_targets import _attach_node_scope_checks
    result = []
    _scope_cache: dict = {}
    _skill_display_cache: dict = {}
    for s in scene_list:
        nodes = s.get("nodes")
        if nodes is not None:
            cfg = {"name": s["name"], "nodes": nodes, "onboarding": s.get("onboarding") or "repo-onboarding",
                   "naming": s.get("naming") or {}}
        else:
            cfg = get_pipeline_config(s["id"], repo_key=repo_key) or {}
        for n in (cfg.get("nodes") or []):
            _sk = n.get("skill", "")
            if not _sk:
                if _node_soul(n):
                    n["skill_display_name"] = _node_soul_name(n)
                else:
                    n["skill_display_name"] = ""
                continue
            _sid = n.get("skill_id") or 0
            _display_key = (_sk, _sid)
            if _display_key not in _skill_display_cache:
                _skill_display_cache[_display_key] = resolve_node_skill_display(
                    _sk, _sid, skill_display_map, repo_key=repo_key, user_id=_uid_ctx,
                    allow_user=False)
            n["skill_display_name"] = _skill_display_cache[_display_key]
        cfg["nodes"] = _attach_node_scope_checks(
            cfg.get("nodes") or [], repo_key, s["id"], operator_id=_uid_ctx,
            cache=_scope_cache)
        _ready, _missing_skills = True, []
        if str(s.get("scene_type") or "") == "org":
            from src.domains.runtime.scene_precheck import scene_skill_readiness
            _rd = scene_skill_readiness(cfg.get("nodes") or [], repo_key, _uid_ctx)
            _ready, _missing_skills = bool(_rd.get("ready")), list(_rd.get("missing") or [])
        result.append({"id": s["id"], "name": s["name"],
                       "display_name": s.get("display_name") or s["name"],
                       "description": s.get("description") or "",
                       "work_branch": s.get("work_branch") or "main",
                       "created_by": s.get("created_by") or "",
                       "scene_type": s.get("scene_type") or "standard",
                       "pr_subscription_enabled": bool(s.get("pr_subscription_enabled", 0)),
                       "ready": _ready,
                       "missing_skills": _missing_skills,
                       "linked_repos": s.get("linked_repos") or [],
                       "naming": s.get("naming") or {},
                       "is_pinned": int(s.get("is_pinned") or 0),
                       "pinned_at": s.get("pinned_at") or "",
                       "pipeline": cfg})
    if not _total:
        _total = len(result)
    if not _me:
        _mine_total = None
        _all_total = None
    return {"scenes": result, "total": _total, "mine_total": _mine_total,
            "all_total": _all_total}


class PinSceneRequest(BaseModel):
    pinned: bool

@router.post("/{scene_id}/pin", operation_id="scenes_pin", summary="Pin scene", description="Sets the repo-shared pinned state of a scene (pinned scenes sort first, ordered by pinned_at desc).")
@audited
def pin_scene(scene_id: str, body: PinSceneRequest, request: Request,
              user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.domains.mgmt.pipeline_config import set_scene_pinned, _query_scene_by_id
    from src.api.deps import check_repo_write_access

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    else:
        try:
            _repo = app_current_repo()
            if _repo:
                repo_key = _resolve_repo_key(f"{_repo.get('owner','')}/{_repo.get('name','')}")
        except Exception:
            pass

    if not repo_key:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "请指定仓库（--repo owner/repo）；置顶状态按仓库共享，不接受空仓库上下文"})
    check_repo_write_access(user, repo_key, "repo.scene.update")

    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})

    set_scene_pinned(scene_id, repo_key, body.pinned)

    from src.domains.mgmt.auth import audit as auth_audit
    auth_audit.log_audit(
        "scene_pin", operator_id=user.get("id") or 0,
        ip=(request.client.host if request and request.client else ""),
        detail={"scene_id": scene_id, "repo_key": repo_key, "pinned": bool(body.pinned)})
    log.info(f"Scene pinned: id={scene_id} pinned={body.pinned} by user={user.get('id')}")
    return {"message": "置顶状态已更新", "scene_id": scene_id,
            "is_pinned": 1 if body.pinned else 0}


def _engine_health_entry(runtime_id, node_tag: str) -> dict:
    try:
        rid = int(runtime_id)
    except (TypeError, ValueError):
        return {"id": runtime_id, "name": str(runtime_id), "health_score": None,
                "health_degraded": False, "health_error": "",
                "reachability": "unknown", "reason": "引擎 ID 非法", "node": node_tag}
    name = f"引擎#{rid}"
    health_score = None
    health_abnormal = False
    reachability = "unknown"
    reason = ""
    row = None
    query_failed = False
    health_reason = ""
    health_degraded = False
    health_error = ""
    dispatch_blocked = False
    dispatch_block_reason = ""
    dispatch_block_detail = {}
    try:
        row = _rt_scenes.runtime_health_row(rid)
    except Exception as _ge:
        log.error(f"engine-status: runtime_health_row failed runtime={rid}: {_ge}")
        query_failed = True
    if row:
        name = row[0] or row[1] or name
        try:
            from src.domains.runtime.public import engine_health_ok, derive_runtime_health
            reachable = engine_health_ok(row[2], row[3], row[4], row[5], row[6])
            reachability = "reachable" if reachable else "unreachable"
            if not reachable:
                _state = derive_runtime_health(row[3] or "", row[6])
                reason = f"物理不可达（引擎状态：{_state}，心跳/探活失败）"
                health_reason = "unreachable"
        except Exception as _he:
            health_degraded = True
            health_error = f"{type(_he).__name__}: {_he}"
            log.error(f"engine-status: reachability derive failed runtime={rid}: {_he}")
            reason = "健康数据暂不可用（可达性判定失败）"
            health_reason = "health_unavailable"
    else:
        if query_failed:
            reason = "健康数据暂不可用（引擎查询失败）"
            reachability = "unknown"
            health_reason = "health_unavailable"
        else:
            reason = "引擎不存在或已删除"
            reachability = "unreachable"
            health_reason = "engine_missing"
    if row:
        try:
            from src.domains.runtime.public import get_health_score
            _data = get_health_score(rid, allow_compute=False) or {}
            if _data:
                health_score = int(_data.get("health_score") or 0)
                health_abnormal = bool(_data.get("health_abnormal"))
                if reachability == "reachable":
                    _hr = _data.get("health_reason") or ""
                    health_reason = _hr
                    if _hr == "low_score":
                        reason = f"健康分不足（当前 {health_score} 分，低于派发阈值）"
                    elif _hr == "consecutive_failures":
                        _cf = int(_data.get("consecutive_failures") or 0)
                        reason = f"连续失败过多（已连续失败 {_cf} 次，暂不派发）"
                    elif _hr == "heartbeat_lost":
                        reason = "心跳丢失（引擎失联）"
                    elif health_abnormal:
                        reason = f"引擎健康异常（原因：{_hr or '未知'}）"
        except Exception as _se:
            health_degraded = True
            health_error = f"{type(_se).__name__}: {_se}"
            log.error("engine-status: health_scorer health_score read failed "
                      f"runtime={rid}: {_se}")
            if not reason:
                reason = "健康数据暂不可用（健康分查询失败）"
            if not health_reason:
                health_reason = "health_unavailable"
    entry = {"id": rid, "name": name, "health_score": health_score,
             "health_abnormal": health_abnormal, "query_failed": query_failed,
             "health_degraded": health_degraded, "health_error": health_error,
             "reachability": reachability, "reason": reason,
             "health_reason": health_reason, "node": node_tag,
             "dispatch_blocked": dispatch_blocked,
             "dispatch_block_reason": dispatch_block_reason,
             "dispatch_block_detail": dispatch_block_detail}
    _dispatch_degraded = False
    try:
        from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch
        from src.domains.runtime.public import (
            machine_health_capacity_reader)
        _dec = evaluate_engine_dispatch(
            rid, allow_compute=False,
            provider_capacity_reader=machine_health_capacity_reader)
        entry.update({
            "dispatch_eligible": bool(_dec.get("eligible")),
            "reason_code": _dec.get("reason_code") or "",
            "heartbeat": _dec.get("heartbeat") or {},
            "failure_rate": _dec.get("failure_rate"),
            "failure_rate_threshold": _dec.get("failure_rate_threshold"),
            "consecutive_failures": _dec.get("consecutive_failures"),
            "consecutive_threshold": _dec.get("consecutive_threshold"),
            "health_threshold": _dec.get("health_threshold"),
            "total_tasks": _dec.get("total_tasks"),
            "matched_rules": _dec.get("matched_rules") or [],
            "threshold_source": _dec.get("threshold_source") or "",
            "dispatch_blocked": bool(_dec.get("dispatch_blocked")),
            "dispatch_block_reason": _dec.get("dispatch_block_reason") or "",
            "dispatch_block_detail": _dec.get("dispatch_block_detail") or {},
            "worker_active": _dec.get("worker_active"),
            "worker_max_concurrent": _dec.get("worker_max_concurrent") or 0,
        })
        if health_score is None and _dec.get("health_score") is not None:
            entry["health_score"] = int(_dec.get("health_score"))
            health_score = entry["health_score"]
        _rc = _dec.get("reason_code")
        if _rc == "engine_failure_rate_exceeded":
            _rules = _dec.get("matched_rules") or []
            _r = _rules[0] if _rules else {}
            entry["reason"] = (f"连续失败超阈值（当前 {_r.get('actual')} 次，阈值 "
                               f"{_r.get('threshold')} 次，超出 {_r.get('gap')} 次；"
                               f"failure_rate={_dec.get('failure_rate')}）")
        elif _rc == "engine_unhealthy":
            _rules = _dec.get("matched_rules") or []
            _r = _rules[0] if _rules else {}
            entry["reason"] = (f"健康分不足（当前 {_r.get('actual')} 分，阈值 "
                               f"{_r.get('threshold')} 分，差距 {_r.get('gap')} 分；"
                               f"failure_rate={_dec.get('failure_rate')}）")
        elif _rc == "engine_offline" and reachability == "reachable":
            _hb = _dec.get("heartbeat") or {}
            entry["reason"] = (f"心跳超时（last_seen_at={_hb.get('last_seen_at') or '-'}，"
                               f"距今 {_hb.get('age_seconds')}s，阈值 "
                               f"{_hb.get('timeout_seconds')}s）")
    except Exception as _de:
        _dispatch_degraded = True
        log.warning(f"engine-status: dispatch decision failed runtime={rid}: {_de}")
    _eligible = entry.get("dispatch_eligible")
    if _eligible is None:
        _unknown = (bool(health_degraded) or bool(_dispatch_degraded)
                    or health_score is None or bool(query_failed))
        entry["dispatch_blocked"] = bool(
            health_abnormal or _unknown or reachability != "reachable")
        entry["dispatch_block_reason"] = (
            entry.get("health_reason") or "health_unavailable")
    else:
        entry["dispatch_blocked"] = not bool(_eligible) or bool(
            entry.get("dispatch_blocked"))
        entry["dispatch_block_reason"] = (
            entry.get("dispatch_block_reason")
            or ("" if _eligible
                else (entry.get("reason_code")
                      or entry.get("health_reason") or "")))
    return entry


def _scene_engine_status(scene_id: str, cfg_nodes: list, repo_key: str = "",
                         user_id: int = 0, viewer_name: str = "") -> dict:
    offline_nodes: list[str] = []
    unbound_nodes: list[str] = []
    low_score_nodes: list[str] = []
    degraded_nodes: list[str] = []
    engines: list[dict] = []
    sre_unbound: bool = False
    selector_dead_nodes: list[str] = []
    selector_offline_nodes: list[str] = []
    try:
        from src.domains.runtime.public import (get_scene_engine_selector,
                                               selector_candidate_engines,
                                               node_agent_role as _nar,
                                               runtime_ids_by_engine_uids)
        from src.domains.runtime.engine.binding_health import (
            classify_binding, UNBOUND as _UNBOUND)

        def _node_runtime_ids(_ids, _uids) -> list:
            if _uids:
                try:
                    return [int(x) for x in (runtime_ids_by_engine_uids(list(_uids)) or [])
                            if str(x).strip() and int(x) > 0]
                except Exception as _ue:
                    log.warning(f"engine-status: resolve uids failed {_uids}: {_ue}")
                    return []
            _out = []
            if _ids:
                for _x in _ids:
                    _ci = _coerce_engine_id(_x)
                    if _ci is not None and int(_ci) > 0:
                        _out.append(int(_ci))
            return _out

        _scope_owner_cache: dict = {}

        def _foreign_personal(_rid) -> bool:
            if not viewer_name:
                return False
            try:
                _hr = _rt_scenes.runtime_health_row(_rid)
                if not _hr:
                    return False
                _cid = _hr[2] or 0
                if _cid in _scope_owner_cache:
                    _cs = _scope_owner_cache[_cid]
                else:
                    _cs = _rt_scenes.credential_scope_owner(_cid)
                    _scope_owner_cache[_cid] = _cs
                return (bool(_cs)
                        and str(_cs[0] or "").strip().lower() == "user"
                        and str(_cs[1] or "").strip() != str(viewer_name).strip())
            except Exception:
                return False

        for n in (cfg_nodes or []):
            if not isinstance(n, dict):
                continue
            _tag = _nar(n)
            _eids = n.get("engine_runtime_ids") or []
            _uids = n.get("engine_runtime_uids") or []
            _sel = n.get("engine_selector") or {}
            if not _tag:
                continue
            if n.get("enabled") is False:
                continue
            if (_sel.get("tags") or []) and not _eids and not _uids:
                try:
                    _matched, _dropped = selector_candidate_engines(
                        _sel, _tag, repo_key=repo_key, user_id=user_id)
                    if _matched:
                        pass
                    elif any(d.get("reason") in ("offline", "stale") for d in _dropped):
                        selector_offline_nodes.append(str(_tag))
                    else:
                        selector_dead_nodes.append(str(_tag))
                except Exception:
                    pass
                continue
            if not _eids and not _uids:
                continue
            _uids_clean = list(dict.fromkeys(
                str(u).strip() for u in _uids if str(u or "").strip()))
            if _uids_clean:
                _declared_count = len(_uids_clean)
            else:
                _declared_count = len({
                    _c for _c in (_coerce_engine_id(x) for x in _eids)
                    if _c is not None and int(_c) > 0})
            _resolved_ids = _node_runtime_ids(_eids, _uids_clean)
            _visible_ids = [x for x in _resolved_ids if not _foreign_personal(x)]
            _resolved_count = len(set(int(x) for x in _visible_ids))
            _node_entries = []
            for _rid in _visible_ids:
                try:
                    _entry = _engine_health_entry(_rid, str(_tag))
                except Exception as _ee:
                    log.warning(f"engine-status: entry build failed runtime={_rid}: {_ee}")
                    continue
                engines.append(_entry)
                _node_entries.append(_entry)
            if classify_binding(_declared_count, _resolved_count) == _UNBOUND:
                unbound_nodes.append(str(_tag))
            if not _node_entries:
                continue
            if any(e.get("health_degraded") or e.get("query_failed")
                   for e in _node_entries):
                degraded_nodes.append(str(_tag))
            _reachable = [e for e in _node_entries if e["reachability"] == "reachable"]
            _unknown = [e for e in _node_entries if e["reachability"] == "unknown"]
            if not _reachable:
                if _unknown:
                    continue
                offline_nodes.append(str(_tag))
                continue
            _all_healthy = not any(e.get("health_abnormal") for e in _reachable)
            if not _all_healthy:
                low_score_nodes.append(str(_tag))
    except Exception:
        pass
    _thresholds = {}
    try:
        from src.domains.runtime.engine.dispatch_decision import dispatch_thresholds
        _thresholds = dispatch_thresholds()
    except Exception as _te:
        log.warning(f"engine-status: dispatch thresholds read failed: {_te}")
    return {"offline_nodes": offline_nodes,
            "unbound_nodes": unbound_nodes,
            "sre_unbound": sre_unbound,
            "selector_dead_nodes": selector_dead_nodes,
            "selector_offline_nodes": selector_offline_nodes,
            "all_offline": bool(offline_nodes) or bool(unbound_nodes) or sre_unbound
                           or bool(selector_dead_nodes) or bool(selector_offline_nodes),
            "low_score_nodes": low_score_nodes,
"degraded_nodes": degraded_nodes,
            "health_unavailable": bool(degraded_nodes),
            "engines": engines,
            "dispatch_thresholds": _thresholds,
            "threshold_source": _thresholds.get("source", "")}


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_SCENE_HEALTH_CACHE_TTL = _env_float(
    "SCENE_HEALTH_CACHE_TTL_SECONDS", 30.0)
_SCENE_HEALTH_CACHE_MAX_ENTRIES = _env_int(
    "SCENE_HEALTH_CACHE_MAX_ENTRIES", 1024)
_BRANCHES_FETCH_WORKERS = _env_int("BRANCHES_FETCH_WORKERS", 1)
_scene_health_cache: dict = {}
_scene_health_cache_lock = threading.Lock()


def _scene_nodes_signature(cfg_nodes: list) -> tuple:
    return tuple(
        str(n.get("id") or n.get("tag") or "")
        for n in (cfg_nodes or []) if isinstance(n, dict)
    )


def _scene_engine_status_cached(scene_id: str, cfg_nodes: list, repo_key: str = "",
                                user_id: int = 0, viewer_name: str = "") -> dict:
    key = (str(repo_key or ""), str(scene_id or ""), int(user_id or 0),
           str(viewer_name or ""), _scene_nodes_signature(cfg_nodes))
    now = time.time()
    with _scene_health_cache_lock:
        hit = _scene_health_cache.get(key)
        if hit and now - hit[0] < _SCENE_HEALTH_CACHE_TTL:
            return hit[1]
    status = _scene_engine_status(
        scene_id, cfg_nodes, repo_key=repo_key, user_id=user_id,
        viewer_name=viewer_name)
    with _scene_health_cache_lock:
        _scene_health_cache[key] = (now, status)
        if len(_scene_health_cache) > _SCENE_HEALTH_CACHE_MAX_ENTRIES:
            for _k in [k for k, (ts, _) in _scene_health_cache.items()
                       if now - ts >= _SCENE_HEALTH_CACHE_TTL]:
                _scene_health_cache.pop(_k, None)
            if len(_scene_health_cache) > _SCENE_HEALTH_CACHE_MAX_ENTRIES:
                for _k, _ in sorted(_scene_health_cache.items(),
                                    key=lambda kv: kv[1][0])[:len(_scene_health_cache) - _SCENE_HEALTH_CACHE_MAX_ENTRIES]:
                    _scene_health_cache.pop(_k, None)
    return status


@router.get("/{scene_id}/engine-status", operation_id="scenes_engine_status",
            summary="Scene engine online status",
            description="On-demand engine probe for one scene (moved out of /scenes/with-pipeline, Issue #501). Returns offline_nodes / sre_unbound / all_offline for the given scene; probe failures degrade to no-warning. Issue #3508: adds per-engine structured health entries engines:[{id, name, health_score, reachability, reason, node}] plus low_score_nodes (engines reachable but below health threshold, distinct from physically unreachable offline_nodes); internal query errors degrade to 2xx {degraded, error} instead of a raw 500. Issue #4506: health-score read failures are marked explicitly — engines[] carry health_degraded/health_error, the payload adds degraded_nodes/health_unavailable, and degraded engines are never counted as offline/low-score. health_unavailable is the scene-wide flag: true when degraded_nodes is non-empty, and also true on the global-failure fallback where the whole status query failed (degraded=true, degraded_nodes empty). Issue #4848: each engine entry also carries dispatch_blocked (bool) and dispatch_block_reason — the inverse of dispatch_eligible when the decision is available, and blocked/unknown when the health record is missing, a dispatch decision degrades or the runtime is unreachable.")
def get_scene_engine_status(scene_id: str, user: dict = Depends(get_current_user_or_api_key), repo: str = ""):
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    from src.kernel.repo_key import to_repo_key

    _degraded = {"scene_id": scene_id, "offline_nodes": [], "unbound_nodes": [],
                 "low_score_nodes": [],
                 "degraded_nodes": [], "health_unavailable": True,
                 "engines": [], "sre_unbound": False, "all_offline": False,
                 "degraded": True, "error": "引擎健康状态查询失败，请稍后重试"}
    try:
        repo_key = _resolve_scene_repo_key(repo, user)
    except HTTPException:
        raise
    except Exception as _re:
        log.warning(f"engine-status: resolve repo_key failed scene={scene_id}: {_re}")
        return dict(_degraded)
    try:
        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
    except Exception as _ge:
        log.warning(f"engine-status: get_pipeline_config failed scene={scene_id} repo={repo_key}: {_ge}")
        return dict(_degraded)
    if cfg.get("fallback") or (cfg.get("scene_id") and cfg.get("scene_id") != scene_id):
        return {"scene_id": scene_id, "offline_nodes": [], "unbound_nodes": [],
                "low_score_nodes": [],
                "degraded_nodes": [], "health_unavailable": False,
                "engines": [], "sre_unbound": False, "all_offline": False}
    cfg_nodes = cfg.get("nodes") or []
    try:
        status = _scene_engine_status(scene_id, cfg_nodes, repo_key=repo_key,
                                      user_id=(user or {}).get("id", 0) or 0,
                                      viewer_name=(user or {}).get("username") or "")
    except Exception as _se:
        log.warning(f"engine-status: status compute failed scene={scene_id}: {_se}")
        return dict(_degraded)
    status["scene_id"] = scene_id
    return status


class EngineSelectorPreviewBody(BaseModel):
    tags: list[str] = []
    agent_type: str = ""
    repo: str = ""


@router.post("/engine-selector-preview", operation_id="scenes_engine_selector_preview",
             summary="Preview engine selector matches",
             description="Issue #1208 v3: returns the authoritative hit/miss map for a selector by reusing selector_candidate_engines (same source as enqueue/claim), so the frontend preview never diverges from backend dispatch.")
@audited
def engine_selector_preview(body: EngineSelectorPreviewBody,
                            user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.public import selector_candidate_engines
    repo_key = _resolve_repo_key(body.repo) if body.repo else ""
    matched, dropped = selector_candidate_engines(
        {"tags": body.tags or []}, body.agent_type or "",
        repo_key=repo_key, user_id=(user or {}).get("id", 0) or 0)
    engines = {}
    for m in matched:
        engines[str(m["runtime_id"])] = {"hit": True, "reason": ""}
    for d in dropped:
        engines[str(d["runtime_id"])] = {"hit": False, "reason": d.get("reason", "")}
    return {"matched": [m["runtime_id"] for m in matched],
            "dropped": dropped, "engines": engines}



def _scene_cat_icon(category_id: int, cat_map: dict | None = None) -> str:
    cat = None
    if cat_map is not None and category_id:
        try:
            cat = cat_map.get(int(category_id))
        except (TypeError, ValueError):
            cat = None
    if cat is None and category_id:
        from src.domains.mgmt.user.db import get_scene_category
        cat = get_scene_category(category_id)
    return cat.get('icon', '⚙') if cat else '⚙'


def _resolve_scene_icon(icon: str, category_id: int, obs_icon_key: str = "",
                        cat_map: dict | None = None) -> str:
    if obs_icon_key:
        try:
            from src.domains.runtime.public import get_storage
            storage = get_storage()
            if storage is not None:
                return storage.temporary_url(obs_icon_key)
        except Exception:
            pass
        if icon:
            return icon
        return _scene_cat_icon(category_id, cat_map)
    if icon:
        return icon
    return _scene_cat_icon(category_id, cat_map)

def _scene_category_payload(cat_l1_id: int = 0, cat_l2_id: int = 0) -> dict:
    from src.domains.mgmt.user.db import category_path
    return category_path(int(cat_l1_id or 0), int(cat_l2_id or 0))


def _scene_tag_suggestions(name: str = "", description: str = "") -> list[str]:
    return suggest_tags(name, description, candidates=(
        "开发", "运维", "测试", "部署", "自动化", "AI", "数据", "安全", "文档", "监控"))


def _normalize_scene_category(cat_l1_id: int, cat_l2_id: int) -> tuple[int, int]:
    from src.domains.mgmt.routes._category import normalize_category_pair
    return normalize_category_pair(cat_l1_id, cat_l2_id)


def _iter_scene_plugins(nodes: list) -> list[dict]:
    from src.domains.mgmt.plugins.resolver import get_agent_plugins, merge_plugin_scopes
    node_plugins: list[str] = []
    agent_plugins: list[str] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        for p in node.get("plugins") or []:
            if isinstance(p, str) and p.strip():
                node_plugins.append(p.strip())
        tag = (node.get("tag") or "").strip().lower()
        if tag:
            agent_plugins.extend(get_agent_plugins(tag))
    return merge_plugin_scopes(node=node_plugins, agent=agent_plugins)


def _lookup_plugin_market(name: str) -> tuple[object, str, str]:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.execute(
            "SELECT id, display_name FROM grape_t_plugin WHERE name=? AND status='active' "
            "ORDER BY updated_at DESC, id DESC LIMIT 1", (name,)).fetchone()
    if not row:
        return None, "unknown", ""
    market_id = row[0]
    try:
        market_id = int(market_id)
    except (TypeError, ValueError):
        pass
    return market_id, "listed", row[1] or ""


def _collect_missing_plugins(nodes: list) -> list[dict]:
    from src.domains.mgmt.plugins.registry import get_plugin
    missing: list[dict] = []
    for entry in _iter_scene_plugins(nodes):
        name = entry.get("name") or ""
        if not name:
            continue
        installed = get_plugin(name)
        if installed:
            continue
        market_id, market_status, market_display_name = _lookup_plugin_market(name)
        missing.append({
            "name": name,
            "display_name": market_display_name or name,
            "scope": entry.get("scope") or "node",
            "market_id": market_id,
            "market_status": market_status,
        })
    return missing


def _collect_plugin_credential_requirements(nodes: list, user_id: int | str = 0,
                                            repo_key: str = "") -> list[dict]:
    from src.domains.mgmt.user.db import get_credential
    from src.domains.mgmt.plugins.registry import get_plugin
    from src.domains.mgmt.plugins.resolver import resolve_plugin_credentials
    requirements = []
    for entry in _iter_scene_plugins(nodes):
        name = entry["name"]
        plugin = get_plugin(name, repo_key=repo_key, user_id=str(user_id or ""))
        if not plugin:
            continue
        declared = plugin.get("credentials") or []
        if not declared:
            continue
        configured = resolve_plugin_credentials(
            name, personal=get_credential(user_id, f"plugin:{name}") or {})
        missing = [
            {"key": f["key"], "label": f.get("label") or f["key"],
             "required": bool(f.get("required", False))}
            for f in declared
            if not str(configured.get(f["key"], "") or "").strip()
        ]
        if missing:
            requirements.append({
                "plugin": name,
                "display_name": plugin.get("display_name") or name,
                "missing_fields": missing,
                "required_fields": [f["key"] for f in missing if f["required"]],
            })
    return requirements


def _parse_scene_nodes(nodes_json) -> list[dict]:
    if isinstance(nodes_json, list):
        return [n for n in nodes_json if isinstance(n, dict)]
    try:
        nodes = json.loads(nodes_json) if nodes_json else []
    except Exception:
        return []
    return [n for n in nodes if isinstance(n, dict)]


def _parse_scene_skills(nodes_json: str) -> list[str]:
    try:
        nodes = json.loads(nodes_json) if nodes_json else []
    except Exception:
        return []
    return [n.get("skill", "") for n in nodes if n.get("skill")]

@router.get("/market/categories", operation_id="scenes_market_categories", summary="List scene market categories", description="Scene categories ordered by order_num; only is_active=1.")
def list_scene_categories(user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import list_scene_categories as _list_cats
    from src.domains.mgmt.user.db import list_category_tree
    return {"categories": _list_cats(), "tree": list_category_tree("scene")}

@router.get("/market", operation_id="scenes_market_list", summary="List scene market", description="Scene market list with search/category/sort/featured/paging/scope filters. limit>0 skips paging.")
def list_scenes_market(user: dict = Depends(get_current_user_or_api_key),
                       q: str = "", category_id: int = 0, sort: str = "latest",
                       scope: str = "", repo: str = "",
                       featured_only: int = 0, limit: int = 0,
                       page: int = Query(default=1, ge=1),
                       page_size: int = Query(default=20, ge=1),
                       cat_l1_id: int = 0, cat_l2_id: int = 0):
    from src.domains.mgmt.user.db import (list_scene_market, batch_scene_liked,
                             batch_scene_repo_count, list_category_dict,
                             category_path_from_map, list_scene_categories)
    from src.kernel.repo_key import to_repo_key

    repo_key = ""
    if repo or scope in ("repo",):
        repo_key = _resolve_scene_repo_key(repo or "", user)
    if scope == "repo" and not repo_key:
        return {"scenes": [], "total": 0, "page": page, "page_size": page_size}

    scenes, total = list_scene_market(q=q, category_id=category_id, sort=sort,
                               featured_only=featured_only, limit=limit,
                               page=page, page_size=page_size,
                               scope=scope, repo_key=repo_key,
                               user_id=user.get("id", 0),
                               cat_l1_id=cat_l1_id, cat_l2_id=cat_l2_id)
    if not scenes:
        return {"scenes": [], "total": total, "page": page, "page_size": page_size}

    scene_ids = [s["id"] for s in scenes]
    liked_map = batch_scene_liked(user.get("id", 0), scene_ids)
    repo_count_map = batch_scene_repo_count(scene_ids)

    try:
        _cat_map = {c["id"]: c for c in list_category_dict("scene")}
    except Exception:
        _cat_map = {}
    try:
        _icon_map = {c["id"]: c for c in list_scene_categories()}
    except Exception:
        _icon_map = {}
    result = []
    for s in scenes:
        _nodes = _parse_scene_nodes(s.get("nodes_json"))
        _health = None
        if repo_key and s.get("scope") == "repo":
            try:
                _st = _scene_engine_status_cached(
                    str(s["id"]), _nodes, repo_key=repo_key,
                    user_id=norm_uid(user.get("id") or 0),
                    viewer_name=(user or {}).get("username") or "")
                _health = {
                    "all_offline": bool(_st.get("all_offline")),
                    "offline_nodes": _st.get("offline_nodes") or [],
                    "selector_dead_nodes": _st.get("selector_dead_nodes") or [],
                    "degraded": bool(_st.get("health_unavailable")),
                }
            except Exception as _he:
                log.debug(f"scene-market health probe failed scene={s.get('id')}: {_he}")
        result.append({
            "id": s["id"],
            "name": s["name"],
            "display_name": s["display_name"],
            "version": s["version"],
            "market_description": s["market_description"],
            "icon": _resolve_scene_icon(s["icon"], s["category_id"], s.get("obs_icon_key", ""),
                                        cat_map=_icon_map),
            "category_id": s["category_id"],
            "cat_l1_id": s.get("cat_l1_id", 0),
            "cat_l2_id": s.get("cat_l2_id", 0),
            "category": category_path_from_map(
                _cat_map, s.get("cat_l1_id", 0), s.get("cat_l2_id", 0)),
            "tags": s.get("tags", [])[:MAX_TAGS],
            "is_featured": s["is_featured"],
            "like_count": s["like_count"],
            "liked_by_me": liked_map.get(s["id"], False),
            "skills": _parse_scene_skills(s["nodes_json"]),
            "recommended_template": s["recommended_template"],
            "repo_count": repo_count_map.get(s["id"], 0),
            "scope": s.get("scope", "official"),
            "health": _health,
        })
    if featured_only and result:
        try:
            from src.kernel.featured_order import get_featured_order
            _order = get_featured_order("scene")
            if _order:
                _order_map = {sid: i for i, sid in enumerate(_order)}
                result.sort(key=lambda x: _order_map.get(x["id"], 9999))
        except Exception:
            pass
    return {"scenes": result, "total": total, "page": page, "page_size": page_size}

def _pick_node_skill_id(node: dict, ref_map: dict) -> int:
    node = node if isinstance(node, dict) else {}
    try:
        sid = int(node.get("skill_id") or 0)
    except (TypeError, ValueError):
        sid = 0
    if sid:
        return sid
    try:
        return int((ref_map or {}).get(node.get("skill", ""), 0) or 0)
    except (TypeError, ValueError):
        return 0


@router.get("/tag-suggest", operation_id="scenes_tag_suggest",
            summary="Suggest scene tags", description="Rule-based tag candidates (max 3) for scene name/description.")
def suggest_scene_tags(name: str = "", description: str = "",
                       user: dict = Depends(get_current_user_or_api_key)):
    return {"tags": _scene_tag_suggestions(name, description)}


class SceneReactionRequest(BaseModel):

    value: int


class ScenePracticeRequest(BaseModel):

    title: str = ""
    description: str = ""
    how: str = ""
    result: str = ""


class SceneWishRequest(BaseModel):

    scene_name: str = ""
    problem: str = ""
    expected_flow: str = ""
    contact: str = ""


class SceneCommentRequest(BaseModel):

    content: str = ""


def _scene_id_or_4xx(raw) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "SCENE_ID_INVALID", "message": "场景标识无效"})


def _scene_bad_request(message: str, error_code: str) -> HTTPException:
    return HTTPException(status_code=400, detail={
        "code": 400, "error_code": error_code, "message": message})


def _load_scene_or_404(market_id: int):
    from src.domains.mgmt.user.db import get_scene_market_by_id
    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "SCENE_NOT_FOUND", "message": "场景不存在"})
    return scene


@router.post("/market/wishes", operation_id="scenes_market_wish_create",
             summary="Submit scene market wish",
             description="Records a user request for a new generic scene.")
@audited
def create_scene_wish(payload: SceneWishRequest,
                      user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import create_scene_wish as _create
    scene_name = (payload.scene_name or "").strip()
    problem = (payload.problem or "").strip()
    expected_flow = (payload.expected_flow or "").strip()
    contact = (payload.contact or "").strip()
    if not scene_name:
        raise _scene_bad_request("想要的场景不能为空", "WISH_SCENE_NAME_REQUIRED")
    if not problem:
        raise _scene_bad_request("请说明要解决什么问题", "WISH_PROBLEM_REQUIRED")
    if len(scene_name) > 60 or len(problem) > 2000 or len(expected_flow) > 2000 \
            or len(contact) > 120:
        raise _scene_bad_request("内容过长", "WISH_TOO_LONG")
    wish = _create(user.get("id", 0), user.get("username") or "", scene_name,
                   problem, expected_flow, contact)
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("scene_wish_create", operator_id=user.get("id") or 0,
            detail={"scene_name": scene_name[:60], "problem": problem[:80],
                    "has_contact": bool(contact)})
    except Exception as _ae:
        log.warning(f"scene_wish_create audit failed (write kept): {_ae}")
    return {"wish": wish}


@router.get("/market/{market_id}/practices", operation_id="scenes_market_practices",
            summary="List scene practices",
            description="Approved practice stories plus the caller's own pending ones.")
def list_scene_practices(market_id: str, page: int = Query(default=1, ge=1),
                         page_size: int = Query(default=10, ge=1, le=50),
                         user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import list_scene_practices as _list
    mid = _scene_id_or_4xx(market_id)
    _load_scene_or_404(mid)
    practices, total = _list(mid, user.get("id", 0), page, page_size)
    return {"practices": practices, "total": total, "page": page,
            "page_size": page_size}


@router.post("/market/{market_id}/practices", operation_id="scenes_market_practice_create",
             summary="Share a scene practice",
             description="Creates a pending practice story for the scene.")
@audited
def create_scene_practice(market_id: str, payload: ScenePracticeRequest,
                          user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import create_scene_practice as _create
    mid = _scene_id_or_4xx(market_id)
    _load_scene_or_404(mid)
    title = (payload.title or "").strip()
    description = (payload.description or "").strip()
    how = (payload.how or "").strip()
    result = (payload.result or "").strip()
    if not title:
        raise _scene_bad_request("标题不能为空", "PRACTICE_TITLE_REQUIRED")
    if not how:
        raise _scene_bad_request("做法不能为空", "PRACTICE_HOW_REQUIRED")
    if len(title) > 60:
        raise _scene_bad_request("标题最多 60 字", "PRACTICE_TITLE_TOO_LONG")
    if len(description) > 2000 or len(how) > 2000 or len(result) > 2000:
        raise _scene_bad_request("描述|做法|结果最多 2000 字", "PRACTICE_TEXT_TOO_LONG")
    practice = _create(mid, user.get("id", 0),
                       user.get("username") or user.get("display_name") or "",
                       title, description, how, result,
                       repo_key=bound_repo_key(user))
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("scene_practice_create", operator_id=user.get("id") or 0,
            detail={"scene_id": mid, "title": title[:60],
                    "repo_key": bound_repo_key(user)})
    except Exception as _ae:
        log.warning(f"scene_practice_create audit failed (write kept): {_ae}")
    return {"practice": practice}


@router.get("/market/{market_id}/comments", operation_id="scenes_market_comments_list",
            summary="List scene comments",
            description="Paged user comments for a scene (newest first). Login not required.")
def list_scene_comments(market_id: str,
                        page: int = Query(default=1, ge=1),
                        page_size: int = Query(default=20, ge=1, le=50),
                        user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import list_scene_comments as _list
    mid = _scene_id_or_4xx(market_id)
    _load_scene_or_404(mid)
    page = max(1, int(page or 1))
    page_size = min(_SCENE_COMMENT_PAGE_MAX,
                    max(1, int(page_size or _SCENE_COMMENT_PAGE_DEFAULT)))
    comments, total = _list(mid, page, page_size)
    return {"comments": comments, "total": total, "page": page,
            "page_size": page_size}


@router.post("/market/{market_id}/comments", operation_id="scenes_market_comments_create",
             summary="Post scene comment",
             description="Posts a plain-text user comment (login required, max 1000 chars).")
@audited
def create_scene_comment(market_id: str, payload: SceneCommentRequest,
                         user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import create_scene_comment as _create
    mid = _scene_id_or_4xx(market_id)
    _load_scene_or_404(mid)
    content = (payload.content or "").strip()
    if not content:
        raise _scene_bad_request("评论内容不能为空", "SCENE_COMMENT_EMPTY")
    if len(content) > _SCENE_COMMENT_MAX:
        raise _scene_bad_request(f"评论最多 {_SCENE_COMMENT_MAX} 字",
                                 "SCENE_COMMENT_TOO_LONG")
    name = (user.get("username") or user.get("display_name") or "用户")
    comment = _create(mid, user.get("id") or "", str(name)[:_SCENE_COMMENT_NAME_MAX],
                      content)
    from src.domains.mgmt.auth import audit as auth_audit
    auth_audit.log_audit("scene_comment_posted", operator_id=user.get("id") or 0,
        detail={"scene_id": mid, "comment_id": comment["id"],
                "chars": len(content)})
    return {"comment": comment}


@router.post("/market/{market_id}/reaction", operation_id="scenes_market_reaction",
             summary="Set scene reaction",
             description="One vote per user, up/down mutually exclusive; same vote cancels.")
@audited
def set_scene_reaction(market_id: str, payload: SceneReactionRequest,
                       user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import set_scene_reaction as _set
    mid = _scene_id_or_4xx(market_id)
    _load_scene_or_404(mid)
    if payload.value not in (1, -1, 0):
        raise _scene_bad_request("value 必须是 1 / -1 / 0", "REACTION_VALUE_INVALID")
    result = _set(mid, user.get("id", 0), payload.value)
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("scene_reaction", operator_id=user.get("id") or 0,
            detail={"scene_id": mid, "value": payload.value})
    except Exception as _ae:
        log.warning(f"scene_reaction audit failed (write kept): {_ae}")
    return result


@router.get("/market/{market_id}", operation_id="scenes_market_detail", summary="Get market scene detail", description="Scene market detail: full intro + skill chain + recommended template + used repo list.")
def get_scene_market_detail(market_id: str, user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import (is_scene_liked,
                             get_scene_repos, get_scene_category,
                             get_scene_reaction, get_scene_practice_count,
                             get_scene_repo_count, get_scene_comment_count)
    from src.kernel.session_manager import db, db_lock

    try:
        market_id_int = int(market_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "SCENE_ID_INVALID", "message": "场景标识无效"})
    market_id = market_id_int

    scene = _load_scene_or_404(market_id)

    skills_detail = []
    try:
        nodes = json.loads(scene["nodes_json"]) if scene["nodes_json"] else []
    except Exception:
        nodes = []
    with db_lock:
        _c_ref = db.cursor()
        _c_ref.execute(
            "SELECT skill_name, skill_id FROM scene_skill_ref WHERE scene_id=?",
            (scene["id"],),
        )
        ref_map = {r[0]: r[1] for r in _c_ref.fetchall()}

    skill_by_id = {}
    ref_skill_ids = [sid for sid in ref_map.values() if sid]
    if ref_skill_ids:
        for row in _rt_scenes.skills_by_ids(ref_skill_ids):
            skill_by_id[row[0]] = row

    skill_by_name = {}
    try:
        _need_names = [n.get("skill", "") for n in nodes
                       if n.get("skill") and not _pick_node_skill_id(n, ref_map)]
        if _need_names:
            for _n, _row in _rt_scenes.resolve_skills_by_names(_need_names).items():
                skill_by_name[_n] = _row
    except Exception as _e:
        log.warning(f"scenes_market_detail: skill name fallback failed: {_e}")

    for node in nodes:
        skill_name = node.get("skill", "")
        if not skill_name:
            continue
        skill_id = _pick_node_skill_id(node, ref_map)
        row = skill_by_id.get(skill_id) if skill_id else None
        if not row:
            row = skill_by_name.get(skill_name)
        skills_detail.append({
            "skill_id": (row[0] if row else skill_id),
            "name": skill_name,
            "display_name": (row[2] if row and row[2] else skill_name),
            "agent_type": (row[3] if row else "") or node.get("tag", ""),
            "role_desc": (row[4] if row else "") or "",
            "scope": (row[5] if row else "official") or "official",
            "skill_deleted": not bool(row),
        })

    template_info = None
    if scene["recommended_template"]:
        try:
            from src.domains.mgmt.routes.templates import _find_template
            ctx = _find_template(scene["recommended_template"])
            if ctx:
                tpl = ctx["template"]
                template_info = {
                    "id": tpl.get("id", ""),
                    "name": tpl.get("name", ""),
                    "description": tpl.get("description", ""),
                    "language": tpl.get("language", "") or tpl.get("tags", [""])[0] if isinstance(tpl.get("tags"), list) else "",
                    "stars": tpl.get("stats", {}).get("stars", 0) if isinstance(tpl.get("stats"), dict) else 0,
                    "source": tpl.get("source", ""),
                    "source_platform": tpl.get("source_platform", ""),
                    "source_repo": tpl.get("source_repo", ""),
                    "icon": tpl.get("icon", ""),
                }
        except Exception as e:
            log.warning(f"get_scene_market_detail: template lookup failed: {e}")

    repos = get_scene_repos(market_id)
    if repos and user.get("id"):
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_names = {r["full_name"] for r in get_user_repos(user["id"])}
        for r in repos:
            r["accessible"] = r.get("full_name", "") in user_repo_names
    else:
        for r in repos:
            r["accessible"] = False
    if is_repo_session(user):
        repos = [r for r in repos if r.get("accessible")]

    cat = get_scene_category(scene["category_id"])
    category_name = cat["name"] if cat else ""

    intro = {}
    try:
        _intro_raw = scene.get("intro_override")
        if _intro_raw:
            _parsed = json.loads(_intro_raw) if isinstance(_intro_raw, str) else _intro_raw
            if isinstance(_parsed, dict):
                intro = {k: v for k, v in _parsed.items() if v}
    except Exception as _ie:
        log.warning(f"get_scene_market_detail: intro parse failed scene={market_id}: {_ie}")
        intro = {}

    return {
        "id": scene["id"],
        "name": scene["name"],
        "display_name": scene["display_name"],
        "version": scene["version"],
        "market_description": scene["market_description"],
        "icon": _resolve_scene_icon(scene["icon"], scene["category_id"], scene.get("obs_icon_key", "")),
        "category_id": scene["category_id"],
        "category_name": category_name,
        "cat_l1_id": scene.get("cat_l1_id", 0),
        "cat_l2_id": scene.get("cat_l2_id", 0),
        "category": _scene_category_payload(scene.get("cat_l1_id", 0), scene.get("cat_l2_id", 0)),
        "tags": (scene.get("tags") or [])[:MAX_TAGS],
        "is_featured": scene["is_featured"],
        "like_count": scene["like_count"],
        "dislike_count": scene.get("dislike_count", 0),
        "intro": intro,
        "reaction": get_scene_reaction(market_id, user.get("id", 0)),
        "practice_count": get_scene_practice_count(market_id, user.get("id", 0)),
        "comment_count": get_scene_comment_count(market_id),
        "repo_count": get_scene_repo_count(market_id),
        "liked_by_me": is_scene_liked(user.get("id", 0), market_id),
        "skills": skills_detail,
        "template": template_info,
        "repos": repos,
        "recommended_template": scene["recommended_template"],
        "scope": scene.get("scope", "official"),
        "nodes_raw": nodes,
        "preset_custom_fields": scene.get("preset_custom_fields", "[]"),
    }

@router.get("/market/{market_id}/applied", operation_id="scenes_market_applied", summary="Check market scene applied", description="Checks whether a market scene is already applied to the current repo: {applied, scene_name}.")
def check_market_scene_applied(market_id: int, user: dict = Depends(get_current_user_or_api_key),
                                owner: str = "", repo: str = ""):
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock

    if not owner or not repo:
        return {"applied": False, "scene_name": ""}

    repo_key = _resolve_scene_repo_key(f"{owner}/{repo}", user)
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT name FROM devops_pipeline_scene "
            "WHERE market_scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
            (market_id, repo_key),
        )
        row = c.fetchone()

    return {"applied": bool(row), "scene_name": row[0] if row else ""}

class MarketApplyBody(BaseModel):
    display_name: str = ""

@router.post("/market/{market_id}/apply", operation_id="scenes_market_apply", summary="Apply market scene", description="Applies a market scene to the repo-level pipeline scene. Each application creates an independent repo-scoped scene with a fresh scene_id, so the same template can be applied multiple times in the same repo; only a duplicate scene name in the same repo returns 409. Scene names are owner-editable (falling back to the template display_name).")
@audited
def apply_market_scene(market_id: int, user: dict = Depends(require_no_session_token),
                       owner: str = "", repo: str = "", repo_key: str = "",
                       body: MarketApplyBody | None = None):
    import uuid
    from src.domains.mgmt.user.db import get_scene_market_by_id
    from src.domains.mgmt.pipeline_config import create_custom_scene, update_custom_scene
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock

    if not owner or not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "请先选择仓库"})

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    if (scene.get("scope") or "").lower() == "org":
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "ORG_SCENE_PROTECTED",
            "message": "组织流水线模板由组织 provisioning 自动创建，不能从场景市场应用",
        })

    if not repo_key:
        repo_key = _resolve_repo_key(f"{owner}/{repo}")
    nodes_json = scene["nodes_json"]
    try:
        nodes = json.loads(nodes_json) if nodes_json else []
    except Exception:
        nodes = []

    _rebase_scene_skill_ids(nodes, repo_key, f"market:{market_id}")

    _stripped_personal = _strip_personal_skills(
        nodes, repo_key, f"market:{market_id}")
    _stripped_plugins = _strip_personal_plugins(
        nodes, repo_key, f"market:{market_id}", user.get("id") or "")

    _validate_scene_skill_scope(nodes, repo_key)
    _validate_scene_plugin_scope(nodes, repo_key, user_id=user.get("id") or "")

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT skill_name, skill_id FROM scene_skill_ref WHERE scene_id=?", (market_id,))
        ref_rows = c.fetchall()
        if ref_rows:
            ref_map = {r[0]: r[1] for r in ref_rows}
            ref_skill_ids = [sid for sid in ref_map.values() if sid]
            existing_ids = set(_rt_scenes.skill_ids_active(ref_skill_ids))
            missing = [name for name, sid in ref_map.items() if sid and sid not in existing_ids]
            _unresolved = [name for name, sid in ref_map.items() if not sid]
            if _unresolved:
                _live_names = _rt_scenes.skill_names_active_scoped(_unresolved)
                missing += [n for n in _unresolved if n not in _live_names]
            if missing:
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"场景引用了已删除的技能: {', '.join(sorted(missing))}，无法应用"})


    display_name = ((body.display_name if body else "") or "").strip() or (scene["display_name"] or scene["name"])
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT name FROM devops_pipeline_scene "
            "WHERE name=? AND repo_key=? AND is_active=1 LIMIT 1",
            (display_name, repo_key),
        )
        conflict = c.fetchone()
    if conflict:
        raise HTTPException(status_code=409, detail={"code": 409, "message": f"仓库中已存在名为'{display_name}'的场景，请更换名称后重试", "field": "display_name"})

    try:
        def _node_skill_id(_n) -> int:
            try:
                return int(_n.get("skill_id") or 0)
            except (TypeError, ValueError):
                return 0

        _need = [n.get("skill", "") for n in (nodes or [])
                 if n.get("skill") and not _node_skill_id(n)]
        if _need:
            from src.domains.mgmt.user.db import resolve_skill_id as _resolve_scene_skill
            _filled = 0
            for _n in (nodes or []):
                if _n.get("skill") and not _node_skill_id(_n):
                    _sid = _resolve_scene_skill(
                        _n.get("skill"), repo_key=repo_key, allow_user=False)
                    if _sid:
                        _n["skill_id"] = _sid
                        _filled += 1
            log.info(f"apply_market_scene: filled {_filled}/{len(_need)} skill_id by name (market_id={market_id})")
    except Exception as _e:
        log.warning(f"apply_market_scene: fill skill_id by name failed: {_e}")

    new_scene_id = f"custom-{uuid.uuid4().hex[:8]}"
    _persist_scene_skill_ids(nodes, repo_key, new_scene_id)
    db_id = create_custom_scene(
        scene_id=new_scene_id, name=display_name or new_scene_id,
        description=scene["description"] or "",
        repo_key=repo_key, nodes=nodes, onboarding=scene["onboarding"] or "repo-onboarding",
        created_by=user.get("username", ""), user_id=user.get("id") or 0)
    scene_id = new_scene_id
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE devops_pipeline_scene SET market_scene_id=? WHERE id=?", (market_id, db_id))
            db.commit()
            log.info(f"apply_market_scene: UPDATE market_scene_id={market_id} WHERE id={db_id}, rowcount={c.rowcount}")
    except Exception as _e:
        log.warning(f"apply_market_scene: link market_scene_id failed: {_e}")

    try:
        _merge_preset_custom_fields(scene_id, repo_key, scene.get("preset_custom_fields", "[]"))
    except Exception as _e:
        log.warning(f"apply_market_scene: merge preset custom fields failed: {_e}")

    log.info(f"Market scene applied: market_id={market_id}, scene_id={scene_id}, repo={repo_key}")
    try:
        credential_required = _collect_plugin_credential_requirements(
            nodes, user.get("id", 0), repo_key=repo_key)
    except Exception as _e:
        log.warning(f"apply_market_scene: collect plugin credential requirements failed: {_e}")
        credential_required = []
    try:
        missing_plugins = _collect_missing_plugins(nodes)
    except Exception as _e:
        log.warning(f"apply_market_scene: collect missing plugins failed: {_e}")
        missing_plugins = []
    return {"message": f"场景 '{scene['display_name']}' 已创建", "scene_id": scene_id,
            "credential_required": credential_required,
            "missing_plugins": missing_plugins,
            "cleared_skills": _stripped_personal,
            "cleared_plugins": _stripped_plugins}

@router.get("/market/{market_id}/experience-check", operation_id="scenes_market_experience_check", summary="Market scene experience pre-check", description="Pre-check before experiencing: {repo_exists, scene_applied, full_name, scene_name}.")
def check_market_scene_experience(market_id: int, user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import get_scene_market_by_id
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.routes.templates import _find_template

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})

    if not scene["recommended_template"]:
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}

    tpl_ctx = _find_template(scene["recommended_template"])
    if not tpl_ctx:
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}

    tpl = tpl_ctx["template"]
    repo_name = tpl.get("default_repo_name", tpl.get("id", ""))

    _provider = _scene_user_provider(user)
    if not _provider:
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}
    try:
        user_login = _scene_user_login_via_card(user, _provider)
    except HTTPException:
        raise
    except Exception as _e:
        log.warning(f"experience-check: resolve {_provider} login failed: {_e}")
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}
    if not user_login:
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}

    from src.kernel.repo_key import from_repo_key
    _bound = bound_repo_key(user)
    if _bound:
        repo_key = _bound
        full_name = from_repo_key(_bound)
    else:
        full_name = f"{user_login}/{repo_name}"
        repo_key = _resolve_scene_repo_key(full_name, user)
    user_id = user.get("id", 0)

    repo_exists = False
    scene_applied = False

    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
        if c.fetchone():
            repo_exists = True
        else:
            c.execute(
                "SELECT 1 FROM user_repos WHERE user_id=? AND owner=? AND name=? LIMIT 1",
                (user_id, user_login, repo_name),
            )
            if c.fetchone():
                repo_exists = True

        c.execute(
            "SELECT name FROM devops_pipeline_scene "
            "WHERE market_scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
            (market_id, repo_key),
        )
        row = c.fetchone()
        if row:
            scene_applied = True
            scene_name = row[0]
        else:
            scene_name = ""

    return {"repo_exists": repo_exists, "scene_applied": scene_applied,
            "full_name": full_name, "scene_name": scene_name}

@router.post("/market/{market_id}/experience", operation_id="scenes_market_experience", summary="Experience market scene", description="Experiences a scene: creates/reuses the recommended-template project and applies the scene.")
@audited
async def experience_market_scene(market_id: int, user: dict = Depends(require_no_session_token)):
    import asyncio
    import uuid
    from src.domains.mgmt.user.db import get_scene_market_by_id
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.routes.templates import _find_template

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})

    if not scene["recommended_template"]:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "该场景暂无体验模板，无法体验"})

    tpl_ctx = _find_template(scene["recommended_template"])
    if not tpl_ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{scene['recommended_template']}' 不存在"})
    tpl = tpl_ctx["template"]
    repo_name = tpl.get("default_repo_name", tpl.get("id", ""))

    _provider = _scene_user_provider(user)
    if not _provider:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "当前账号没有可用的仓库平台：请先在「设置 → 凭据」绑定平台（GitCode/GitHub/Gitee/GitLab 等）",
        })
    try:
        user_login = await asyncio.wait_for(
            asyncio.to_thread(_scene_user_login_via_card, user, _provider),
            timeout=10,
        )
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail={"code": 504, "message": "获取平台用户身份超时，请重试"})
    except _SceneUserIdentityMissing as _e:
        log.warning(f"experience_market_scene: {_provider} identity missing: {_e}")
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "MISSING_IDENTITY",
            "message": f"无法获取当前用户 {_provider} 身份：请先在「设置 → 凭据」绑定/重新授权 {_provider} 平台身份后重试",
        })
    except Exception as _e:
        log.warning(f"experience_market_scene: resolve {_provider} login failed: {_e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"无法获取当前用户 {_provider} 身份"})
    if not user_login:
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "MISSING_IDENTITY",
            "message": f"无法获取当前用户 {_provider} 身份：请先在「设置 → 凭据」绑定/重新授权 {_provider} 平台身份后重试",
        })

    full_name = f"{user_login}/{repo_name}"
    user_id = user.get("id", 0)
    already_exists = False
    hosted = False
    host_error = ""

    repo_key = _resolve_repo_key(full_name)
    already_hosted = False
    repo_in_user_repos = False
    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
        already_hosted = c.fetchone() is not None
        if not already_hosted:
            c.execute(
                "SELECT 1 FROM user_repos WHERE user_id=? AND owner=? AND name=? LIMIT 1",
                (user_id, user_login, repo_name),
            )
            repo_in_user_repos = c.fetchone() is not None

    if already_hosted:
        already_exists = True
        hosted = True
    elif repo_in_user_repos:
        already_exists = True
        try:
            from src.domains.mgmt.routes.repos import RepoAction, host_repo
            host_repo(RepoAction(full_name=full_name), user)
            hosted = True
        except Exception as e:
            host_error = _host_error_message(e)
            log.warning(f"experience_market_scene: host_repo failed (non-fatal): {e}")
    else:
        try:
            from src.domains.mgmt.routes.templates import create_from_template, CreateTemplateRequest
            result = await asyncio.wait_for(
                create_from_template(
                    CreateTemplateRequest(template_id=scene["recommended_template"]), user),
                timeout=EXPERIENCE_TEMPLATE_CREATE_TIMEOUT,
            )
            full_name = result.get("full_name", full_name)
            hosted = bool(result.get("webhook_id"))
            if result.get("host_warning"):
                host_error = result.get("host_warning")
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail={"code": 504, "message": "创建模板仓库超时，请重试"})
        except HTTPException as e:
            detail = e.detail if isinstance(e.detail, str) else (e.detail.get("message", "") if isinstance(e.detail, dict) else str(e.detail))
            if "已存在" in detail or "已有内容" in detail or "push" in detail.lower() or "模板代码写入失败" in detail:
                already_exists = True
                log.warning(f"experience_market_scene: template push failed, trying host only: {detail}")
                try:
                    from src.domains.mgmt.routes.repos import RepoAction, host_repo
                    host_repo(RepoAction(full_name=full_name), user)
                    hosted = True
                except Exception as he:
                    host_error = _host_error_message(he)
                    log.warning(f"experience_market_scene: host_repo failed (non-fatal): {he}")
            else:
                raise

    experience_repo_key = _resolve_repo_key(full_name) if full_name else ""
    existing_scene_id = ""
    existing_row_id = 0
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT scene_id, id FROM devops_pipeline_scene "
            "WHERE market_scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
            (market_id, experience_repo_key),
        )
        existing = c.fetchone()
        if existing:
            existing_scene_id = existing[0]
            existing_row_id = existing[1]

    try:
        nodes = json.loads(scene["nodes_json"]) if scene["nodes_json"] else []
    except Exception:
        nodes = []
    _rebase_scene_skill_ids(nodes, experience_repo_key, f"market:{market_id}")
    _stripped_personal = _strip_personal_skills(
        nodes, experience_repo_key, f"market:{market_id}")
    _stripped_plugins = _strip_personal_plugins(
        nodes, experience_repo_key, f"market:{market_id}", user.get("id") or "")
    _validate_scene_plugin_scope(
        nodes, experience_repo_key, user_id=user.get("id") or "")
    nodes_json_str = json.dumps(nodes, ensure_ascii=False)

    display_name = scene["display_name"] or scene["name"]
    with db_lock:
        c = db.cursor()
        if existing_row_id:
            c.execute(
                "SELECT name FROM devops_pipeline_scene "
                "WHERE name=? AND repo_key=? AND is_active=1 AND id!=? LIMIT 1",
                (display_name, experience_repo_key, existing_row_id),
            )
        else:
            c.execute(
                "SELECT name FROM devops_pipeline_scene "
                "WHERE name=? AND repo_key=? AND is_active=1 LIMIT 1",
                (display_name, experience_repo_key),
            )
        conflict = c.fetchone()
    if conflict:
        raise HTTPException(status_code=409, detail={"code": 409, "message": f"仓库中已存在名为'{display_name}'的场景，请先修改已有场景名称后再应用", "full_name": full_name})

    if existing_scene_id:
        scene_id = existing_scene_id
        _persist_scene_skill_ids(nodes, experience_repo_key, scene_id)
        from src.domains.mgmt.pipeline_config import update_custom_scene
        update_custom_scene(
            scene_id=scene_id, repo_key=experience_repo_key, nodes=nodes,
            name=scene["display_name"], description=scene["description"],
            user_id=user.get("id") or 0,
        )
    else:
        scene_id = str(uuid.uuid4())
        _persist_scene_skill_ids(nodes, experience_repo_key, scene_id)
        nodes_json_str = json.dumps(nodes, ensure_ascii=False)
        with db_lock:
            c = db.cursor()
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()
            c.execute(
                "INSERT INTO devops_pipeline_scene "
                "(scene_id, name, description, repo_key, nodes_json, onboarding, "
                "is_active, created_at, updated_at, market_scene_id) "
                "VALUES (?,?,?,?,?,?,1,?,?,?)",
                (scene_id, scene["display_name"], scene["description"],
                 experience_repo_key, nodes_json_str,
                 scene["onboarding"], now, now, market_id),
            )
            db.commit()

    log.info(f"Market scene experienced: market_id={market_id}, repo={full_name}, "
             f"already_exists={already_exists}, hosted={hosted}, host_error={host_error}")
    msg = f"场景 '{scene['display_name']}' 已创建"
    if already_exists:
        msg = f"已跳转到现有项目 {full_name}，场景 '{scene['display_name']}' 已创建"
    if not hosted:
        _reason = host_error or "未知原因"
        if _reason.startswith(_HOST_WARNING_PREFIX):
            _reason = _reason[len(_HOST_WARNING_PREFIX):]
        msg = f"仓库 {full_name} 已创建，托管失败：{_reason}，可在仓库管理页重新托管"
        log.warning(f"experience_market_scene: host not completed for {full_name}: {_reason}")
    return {"full_name": full_name, "scene_id": scene_id,
            "already_exists": already_exists, "hosted": hosted,
            "host_error": host_error, "message": msg,
            "cleared_skills": _stripped_personal,
            "cleared_plugins": _stripped_plugins}

@router.post("/market/{market_id}/like", operation_id="scenes_market_like_toggle", summary="Toggle scene like", description="Toggles a scene like.")
@audited
def toggle_scene_like(market_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import toggle_scene_like as _toggle, get_scene_market_by_id

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})

    liked, like_count = _toggle(user.get("id", 0), market_id)
    return {"liked": liked, "like_count": like_count}

class CreateBranchRequest(BaseModel):

    branch_name: str
    refs: str = "main"

def _normalize_owner_repo(owner: str, repo: str) -> tuple[str, str]:
    from src.kernel.repo_key import strip_provider_prefix
    return strip_provider_prefix(owner), repo

def _detect_repo_provider(owner: str, repo: str) -> str:
    from src.domains.mgmt.user.db import db_lock, db
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.public import list_vcs_platforms

    try:
        _provs = list(list_vcs_platforms())
    except Exception:
        _provs = []

    def _hit(table: str, rk: str) -> bool:
        try:
            with db_lock:
                c = db.cursor()
                c.execute(f"SELECT 1 FROM {table} WHERE repo_key=? LIMIT 1", (rk,))
                return bool(c.fetchone())
        except Exception:
            return False

    if not _provs:
        return ""

    for prov in _provs:
        rk = to_repo_key(f"{owner}/{repo}", provider=prov)
        if _hit("managed_repos", rk):
            return prov

    _hits = [prov for prov in _provs
             if _hit("user_repos", to_repo_key(f"{owner}/{repo}", provider=prov))]
    if len(_hits) == 1:
        return _hits[0]
    return _provs[0]

def _probe_initial_branch_pages(client, path: str, append_page):
    data = client._card_or_legacy_get(f"{path}?per_page=100&page=1")
    if isinstance(data, dict) and data.get("error"):
        return 1, data
    if not isinstance(data, list) or not data:
        return 1, None
    append_page(data)
    if len(data) < 100:
        return 1, None
    if _BRANCHES_MAX_PAGES <= 1:
        return 2, None
    data2 = client._card_or_legacy_get(f"{path}?per_page=100&page=2")
    if isinstance(data2, dict) and data2.get("error"):
        return 2, data2
    if not isinstance(data2, list) or not data2:
        return 2, None
    append_page(data2)
    return (3 if len(data2) >= 100 else 2), None


def _fetch_branch_pages_rolling(client, path: str, first_page: int, append_page):
    next_page = first_page
    workers = _BRANCHES_FETCH_WORKERS

    def _fetch(_p):
        try:
            return True, client._card_or_legacy_get(
                f"{path}?per_page=100&page={_p}")
        except Exception as _e:
            return False, _e

    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        while next_page <= _BRANCHES_MAX_PAGES:
            if pool is None:
                batch = [next_page]
                results = {next_page: _fetch(next_page)}
            else:
                batch = list(range(
                    next_page,
                    min(next_page + workers, _BRANCHES_MAX_PAGES + 1)))
                if not batch:
                    break
                results = dict(zip(batch, pool.map(_fetch, batch)))
            for page in batch:
                ok, data = results.get(page, (False, None))
                if not ok:
                    return page, data
                if isinstance(data, dict) and data.get("error"):
                    return page, data
                if not isinstance(data, list) or not data:
                    return page, None
                append_page(data)
                if len(data) < 100:
                    return page, None
                next_page = page + 1
        return next_page, None
    finally:
        if pool is not None:
            pool.shutdown()


@router.get("/branches/{owner}/{repo}", operation_id="scenes_branches", summary="List repo branches", description="Lists all repo branches (for the advanced-options work-branch picker). Optional provider/repo_key query param overrides platform detection (2026-10-24: same-name GitHub repos could shadow managed GitCode repos). Issue #542: results are cached in-process for 90s; pass refresh=1 to bypass the cache (response carries a `cached` flag).")
def list_repo_branches(owner: str, repo: str, provider: str = "", repo_key: str = "",
                       refresh: int = Query(0, description="1=绕过缓存强制刷新（手动刷新入口）"),
                       user: dict = Depends(require_no_session_token)):
    from src.kernel.repo_key import parse_repo_key

    owner, repo = _normalize_owner_repo(owner, repo)
    if repo_key:
        _prov = parse_repo_key(repo_key)[0]
        provider = provider or _prov
    from src.domains.runtime.public import get_platform_card
    if provider and get_platform_card(provider) is not None:
        _detected = provider
    else:
        _detected = _detect_repo_provider(owner, repo)
        if not _detected:
            raise HTTPException(status_code=400, detail={"code": 400,
                    "message": "无法识别仓库所属平台：请通过 provider/repo_key 显式指定"})
    provider = _detected

    from src.kernel.repo_key import to_repo_key as _to_rk
    _require_scene_repo_read(user, _to_rk(f"{owner}/{repo}", provider=provider))

    _cache_key = _branches_cache_key(provider, owner, repo)
    if not refresh:
        _cached = _branches_cache_get(_cache_key)
        if _cached is not None:
            return {**_cached, "cached": True}

    from src.domains.mgmt.user.db import get_repo_token_with_refresh
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.public import VcsApiClient
    from src.domains.runtime.public import get_platform_card
    _card = get_platform_card(provider)
    _pname = _card.name if _card is not None else provider
    _rk = to_repo_key(f"{owner}/{repo}", provider=provider)
    token = get_repo_token_with_refresh(_rk) or ""
    if not token:
        raise HTTPException(status_code=503, detail={"code": 503, "message": f"{_pname} Bot Token 未配置，无法查询分支"})

    _client = VcsApiClient(provider, token, owner, repo)
    _path = _client._generic_path(f"/repos/{owner}/{repo}/branches", "/repository/branches")
    branches = []
    _err = None
    _log_prefix = f"List branches failed for {_pname} {owner}/{repo}"
    truncated = False

    def _append_page(data):
        for b in data:
            branches.append({
                "name": b.get("name", ""),
                "protected": bool(b.get("protected", False)),
            })

    try:
        next_page, _err = _probe_initial_branch_pages(_client, _path, _append_page)
        if _err is None and next_page == 3 and _BRANCHES_MAX_PAGES > 2:
            next_page, _err = _fetch_branch_pages_rolling(
                _client, _path, next_page, _append_page)
        truncated = next_page > _BRANCHES_MAX_PAGES
    except HTTPException:
        raise
    except Exception as e:
        _err = e
    if _err is not None:
        raise _vcs_error_map.map_vcs_error(
            _err, stage="scenes_branches", message="查询分支失败，请稍后重试",
            log_prefix=_log_prefix,
            retry_hint="可稍后重试；若持续失败请确认仓库地址与 Token 权限")

    payload = {"branches": branches, "truncated": bool(truncated)}
    _branches_cache_put(_cache_key, payload)
    return {**payload, "cached": False}

@router.post("/branches/{owner}/{repo}", operation_id="scenes_branch_create", summary="Create repo branch", description="Creates a new branch in the repo. Optional provider/repo_key query param overrides platform detection (2026-10-24).")
@audited
def create_repo_branch(owner: str, repo: str, body: CreateBranchRequest,
                        provider: str = "", repo_key: str = "",
                        force: bool = False,
                        user: dict = Depends(require_no_session_token)):
    from src.kernel.repo_key import parse_repo_key

    owner, repo = _normalize_owner_repo(owner, repo)
    if repo_key:
        _prov = parse_repo_key(repo_key)[0]
        provider = provider or _prov
    from src.domains.runtime.public import get_platform_card
    if provider and get_platform_card(provider) is not None:
        _detected = provider
    else:
        _detected = _detect_repo_provider(owner, repo)
        if not _detected:
            raise HTTPException(status_code=400, detail={"code": 400,
                    "message": "无法识别仓库所属平台：请通过 provider/repo_key 显式指定"})
    provider = _detected

    from src.kernel.repo_key import to_repo_key as _to_rk
    _require_scene_repo_write(user, _to_rk(f"{owner}/{repo}", provider=provider), "repo.scene.create")

    from src.domains.mgmt.user.db import get_repo_token_with_refresh
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.public import VcsApiClient
    from src.domains.runtime.public import get_platform_card
    _card = get_platform_card(provider)
    _pname = _card.name if _card is not None else provider

    if not body.branch_name or not body.branch_name.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "分支名不能为空"})

    _branch_name = body.branch_name.strip()
    _invalid_ref = validate_branch_name(_branch_name)
    if _invalid_ref:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_BRANCH_NAME",
            "message": _invalid_ref,
            "field": "branch_name",
        })

    _source_ref = (body.refs or "main").strip()
    _invalid_source = validate_source_ref(_source_ref)
    if _invalid_source:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_SOURCE_REF",
            "message": f"来源分支（refs）非法：{_invalid_source}",
            "field": "refs",
        })

    _rk = to_repo_key(f"{owner}/{repo}", provider=provider)
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete as _require_repo_creds,
    )
    _require_repo_creds(_rk, "创建仓库分支", user,
                        allow_incomplete_credentials=bool(force))
    token = get_repo_token_with_refresh(_rk) or ""
    if not token:
        raise HTTPException(status_code=503, detail={"code": 503, "message": f"{_pname} Bot Token 未配置，无法创建分支"})

    _client = VcsApiClient(provider, token, owner, repo)
    _log_prefix = f"Create branch failed for {_pname} {owner}/{repo}"
    _map_kwargs = dict(conflict_on=(409, 422),
                       conflict_markers=("already exists", "已存在"),
                       stage="scenes_branch_create",
                       message="创建分支被上游拒绝，请检查分支名与来源分支（refs）后重试",
                       permission_message="Token 权限不足或已过期：创建分支需要维护者权限，请更新后重试或改用 OAuth",
                       retry_hint="可稍后重试；若持续失败请确认仓库地址与 Token 权限",
                       log_prefix=_log_prefix)
    try:
        result = _client.create_branch(_branch_name, _source_ref)
    except HTTPException:
        raise
    except Exception as e:
        raise _vcs_error_map.map_upstream_error(
            _vcs_error_map.upstream_status_code(e), e, **_map_kwargs)
    if isinstance(result, dict) and result.get("error"):
        raise _vcs_error_map.map_upstream_error(
            _vcs_error_map.upstream_status_code(result), result, **_map_kwargs)

    log.info(f"Branch created: {body.branch_name} in {_pname} {owner}/{repo}")
    _branches_cache_invalidate(owner, repo)
    return {"name": _branch_name, "message": "分支已创建"}


class CreateMarketSceneRequest(BaseModel):
    name: str
    display_name: str = ""
    description: str = ""
    scope: str = "repo"
    nodes: list = []
    icon: str = ""
    obs_icon_key: str = ""
    file_id: int = 0
    category_id: int = 1
    cat_l1_id: int = 0
    cat_l2_id: int = 0
    tags: Optional[list] = None
    recommended_template: str = ""
    linked_repos: list = []

@router.post("/market", operation_id="scenes_market_create", summary="Create market scene", description="Creates a user custom scene in scene_market. scope=repo: repo scene visible to all repo users.")
@audited
def create_market_scene(body: CreateMarketSceneRequest, user: dict = Depends(require_no_session_token),
                        repo: str = ""):
    import uuid as _uuid
    from src.domains.mgmt.user.db import (create_scene_market, commit_uploaded_file,
                             delete_uploaded_file, get_uploaded_file)
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.public import get_storage

    if body.scope not in ("repo",):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 repo"})

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    else:
        try:
            _repo = app_current_repo()
            if _repo:
                repo_key = _resolve_repo_key(f"{_repo.get('owner','')}/{_repo.get('name','')}")
        except Exception:
            pass
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "请先选择仓库"})

    from src.domains.mgmt.user.db import check_scene_name_exists
    if len(body.name) > 40:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景标识不能超过40个字符"})
    if len(body.display_name) > 40:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景名称不能超过40个字符"})
    if check_scene_name_exists(name=body.name, scope=body.scope, repo_key=repo_key):
        raise HTTPException(status_code=409, detail={"code": 409, "message": f"场景 '{body.name}' 已存在"})

    _validate_scene_node_roles(body.nodes)
    _validate_scene_node_artifacts(body.nodes)

    _validate_scene_skill_scope(body.nodes, repo_key)
    _persist_scene_skill_ids(body.nodes, repo_key, "")

    cat_l1_id, cat_l2_id = _normalize_scene_category(body.cat_l1_id, body.cat_l2_id)

    from src.domains.mgmt.pipeline_config import fill_scene_nodes_skill_id as _fill_scene_skill_ids_c
    nodes_json = json.dumps(_fill_scene_skill_ids_c(body.nodes, repo_key), ensure_ascii=False)
    tag_items, overflow = prepare_tags(body.tags)
    if overflow:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"标签最多 {MAX_TAGS} 个，超出：{'、'.join(overflow)}",
            "overflow": overflow})

    try:
        market_id = create_scene_market(
            name=body.name, display_name=body.display_name, description=body.description,
            scope=body.scope, repo_key=repo_key, source_user_id=user.get("id", 0),
            nodes_json=nodes_json, icon=body.icon, obs_icon_key=body.obs_icon_key,
            category_id=body.category_id, recommended_template=body.recommended_template,
            created_by=user.get("username", ""), cat_l1_id=cat_l1_id,
            cat_l2_id=cat_l2_id, tags=encode_tags(tag_items),
        )
    except Exception as e:
        err_upper = str(e).upper()
        if "UNIQUE" in err_upper or "DUPLICATE" in err_upper:
            raise HTTPException(status_code=409, detail={"code": 409, "message": f"场景 '{body.name}' 已存在"})
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    _audit_scene_user_skill_bindings(body.nodes, repo_key, f"market:{market_id}", user)

    if body.file_id:
        final_icon, final_obs_key = _finalize_scene_icon(body.file_id, market_id, body.obs_icon_key, user)
        if final_icon:
            from src.kernel.session_manager import db, db_lock
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute("UPDATE scene_market SET icon=?, obs_icon_key=? WHERE id=?", (final_icon, final_obs_key, market_id))
                    db.commit()
            except Exception as e:
                log.warning(f"create_market_scene: update icon failed: {e}")

    log.info(f"Market scene created: id={market_id} name={body.name} scope={body.scope} repo={repo_key} by user={user.get('id')}")

    try:
        from src.domains.runtime.public import _rebuild_scene_skill_ref
        _rebuild_scene_skill_ref(market_id, body.nodes, body.name, repo_key)
    except Exception as e:
        log.warning(f"create_market_scene: rebuild scene_skill_ref failed: {e}")

    return {"id": market_id, "message": "场景创建成功"}

class UpdateMarketSceneRequest(BaseModel):
    name: str = ""
    display_name: str = ""
    description: str = ""
    nodes: list = []
    icon: str = ""
    obs_icon_key: str = ""
    file_id: int = 0
    category_id: int = 0
    cat_l1_id: int = 0
    cat_l2_id: int = 0
    clear_category: bool = False
    tags: Optional[list] = None
    recommended_template: str = ""
    linked_repos: list = []

@router.put("/market/{market_id}", operation_id="scenes_market_update", summary="Update market scene", description="Updates a custom market scene (scope != official).")
@audited
def update_market_scene(market_id: int, body: UpdateMarketSceneRequest,
                        user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import (update_scene_market, get_scene_market_by_id,
                             delete_uploaded_file, get_uploaded_files_by_ref)

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    if scene.get("source") == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方/系统场景不可编辑"})

    if body.nodes:
        _validate_scene_node_roles(body.nodes)
        _validate_scene_node_artifacts(body.nodes)

    if body.nodes:
        _validate_scene_skill_scope(body.nodes, scene.get("repo_key", ""))
        _persist_scene_skill_ids(body.nodes, scene.get("repo_key", ""),
                                 f"market:{market_id}")
        _audit_scene_user_skill_bindings(body.nodes, scene.get("repo_key", ""),
                                         f"market:{market_id}", user)

    from src.domains.mgmt.pipeline_config import fill_scene_nodes_skill_id as _fill_scene_skill_ids_u
    nodes_json = (json.dumps(
        _fill_scene_skill_ids_u(body.nodes, scene.get("repo_key", "") or ""),
        ensure_ascii=False) if body.nodes else "")

    if body.file_id:
        old_files = get_uploaded_files_by_ref("scene_market", market_id)
        for old_f in old_files:
            if old_f.get("file_type") == "scene_icon":
                _delete_scene_icon_file(delete_uploaded_file(old_f["id"]))
        final_icon, final_obs_key = _finalize_scene_icon(body.file_id, market_id, body.obs_icon_key, user)
        body.icon = final_icon
        body.obs_icon_key = final_obs_key

    if body.display_name and len(body.display_name) > 40:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景名称不能超过40个字符"})
    if body.name and len(body.name) > 40:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景标识不能超过40个字符"})
    if body.name and body.name != scene.get("name"):
        from src.domains.mgmt.user.db import check_scene_name_exists
        if check_scene_name_exists(
            name=body.name, scope=scene.get("scope", "repo"),
            repo_key=scene.get("repo_key", ""),
            source_user_id=scene.get("source_user_id", 0),
            exclude_id=market_id,
        ):
            raise HTTPException(status_code=409, detail={"code": 409, "message": f"场景 '{body.name}' 已存在"})

    tags_json = None
    if body.tags is not None:
        tag_items, overflow = prepare_tags(body.tags)
        if overflow:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"标签最多 {MAX_TAGS} 个，超出：{'、'.join(overflow)}",
                "overflow": overflow})
        tags_json = encode_tags(tag_items)

    cat_l1_id, cat_l2_id = (0, 0)
    if not body.clear_category and (body.cat_l1_id or body.cat_l2_id):
        cat_l1_id, cat_l2_id = _normalize_scene_category(body.cat_l1_id, body.cat_l2_id)

    success = update_scene_market(
        market_id=market_id, name=body.name, display_name=body.display_name,
        description=body.description, nodes_json=nodes_json,
        icon=body.icon, obs_icon_key=body.obs_icon_key,
        category_id=body.category_id, recommended_template=body.recommended_template,
        updated_by=user.get("username", ""), cat_l1_id=cat_l1_id,
        cat_l2_id=cat_l2_id, tags=tags_json, clear_category=body.clear_category,
    )
    if not success:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在或无更新"})

    try:
        from src.domains.runtime.public import _rebuild_scene_skill_ref
        _rebuild_scene_skill_ref(market_id, body.nodes, body.name or scene.get("name", ""),
                                  scene.get("repo_key", "") or "")
    except Exception as e:
        log.warning(f"update_market_scene: rebuild scene_skill_ref failed: {e}")

    log.info(f"Market scene updated: id={market_id} by user={user.get('id')}")
    return {"message": "场景更新成功"}

@router.delete("/market/{market_id}", operation_id="scenes_market_delete", summary="Delete market scene", description="Hard-deletes a custom market scene (scope != official).")
@audited
def delete_market_scene(market_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import (delete_scene_market, get_scene_market_by_id,
                             delete_uploaded_file, get_uploaded_files_by_ref)

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    if scene.get("source") == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方/系统场景不可删除"})

    old_files = get_uploaded_files_by_ref("scene_market", market_id)
    for old_f in old_files:
        if old_f.get("file_type") == "scene_icon":
            _delete_scene_icon_file(delete_uploaded_file(old_f["id"]))

    success = delete_scene_market(market_id)
    if not success:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在或不可删除"})
    log.info(f"Market scene deleted: id={market_id} by user={user.get('id')}")
    return {"message": "场景已删除"}

@router.get("/check-name", operation_id="scenes_check_name", summary="Check scene name availability", description="Checks scene name uniqueness within the same scope/user/repo.")
def check_scene_name(name: str, scope: str, user: dict = Depends(require_no_session_token),
                     repo: str = "", exclude_id: int = 0):
    from src.domains.mgmt.user.db import check_scene_name_exists
    from src.kernel.repo_key import to_repo_key

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    else:
        try:
            _repo = app_current_repo()
            if _repo:
                repo_key = _resolve_repo_key(f"{_repo.get('owner','')}/{_repo.get('name','')}")
        except Exception:
            pass

    exists = check_scene_name_exists(
        name=name, scope=scope, repo_key=repo_key,
        source_user_id=user.get("id", 0), exclude_id=exclude_id,
    )
    return {"exists": exists}

@router.post("/market/icon-upload", operation_id="scenes_market_icon_upload", summary="Upload scene icon", description="Uploads a scene icon (temporary file). Allowed jpg/png/webp/gif/svg <= 2MB. Returns {file_id, icon, obs_icon_key}.")
@audited
async def upload_scene_icon(file: UploadFile = File(...),
                            user: dict = Depends(require_no_session_token)):
    import uuid as _uuid
    from src.domains.mgmt.user.db import insert_uploaded_file
    from src.domains.runtime.public import get_storage

    allowed_types = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/svg+xml"}
    allowed_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}
    content_type = file.content_type or ""
    filename = file.filename or ""
    ext = os.path.splitext(filename)[1].lower()

    if content_type not in allowed_types and ext not in allowed_exts:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅支持 jpg/png/webp/gif/svg 格式"})

    content = await file.read()
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "图标文件不能超过 2MB"})

    if not ext:
        ext = ".png"

    tmp_uuid = _uuid.uuid4().hex[:12]
    file_key = f"scene-icons/tmp-{tmp_uuid}{ext}"

    storage = get_storage()
    if storage:
        storage.save_bytes(file_key, content)
        icon_url = storage.temporary_url(file_key)
        obs_icon_key = file_key
    else:
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
        os.makedirs(static_dir, exist_ok=True)
        local_path = os.path.join(static_dir, f"tmp-{tmp_uuid}{ext}")
        with open(local_path, "wb") as f:
            f.write(content)
        icon_url = f"/static/uploads/scene-icons/tmp-{tmp_uuid}{ext}"
        obs_icon_key = ""

    file_id = insert_uploaded_file(
        file_key=file_key, original_name=filename,
        file_size=len(content), mime_type=content_type,
        file_type="scene_icon", created_by=user.get("username", ""),
    )

    return {"file_id": file_id, "icon": icon_url, "obs_icon_key": obs_icon_key}

def _finalize_scene_icon(file_id: int, market_id: int, obs_icon_key: str, user: dict) -> tuple:
    from src.domains.mgmt.user.db import (get_uploaded_file, commit_uploaded_file,
                             delete_uploaded_file)
    from src.domains.runtime.public import get_storage
    from src.kernel.session_manager import db, db_lock

    file_rec = get_uploaded_file(file_id)
    if not file_rec:
        return "", ""

    old_key = file_rec["file_key"]
    ext = os.path.splitext(old_key)[1] or ".png"
    new_key = f"scene-icons/{market_id}{ext}"

    storage = get_storage()
    if storage:
        try:
            content = storage.read_bytes(old_key)
            if content:
                storage.save_bytes(new_key, content)
                storage.delete_object(old_key)
        except Exception as e:
            log.warning(f"Scene icon finalize (OBS): {e}")
        final_icon = storage.temporary_url(new_key) if hasattr(storage, 'temporary_url') else ""
        final_obs_key = new_key
    else:
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
        old_path = os.path.join(static_dir, os.path.basename(old_key))
        new_path = os.path.join(static_dir, f"{market_id}{ext}")
        try:
            if os.path.exists(old_path):
                os.rename(old_path, new_path)
        except Exception as e:
            log.warning(f"Scene icon finalize (local): {e}")
        final_icon = f"/static/uploads/scene-icons/{market_id}{ext}"
        final_obs_key = ""

    commit_uploaded_file(file_id, "scene_market", market_id)

    return final_icon, final_obs_key

def _delete_scene_icon_file(file_key: str):
    if not file_key:
        return
    from src.domains.runtime.public import get_storage

    storage = get_storage()
    if storage:
        try:
            storage.delete_object(file_key)
        except Exception as e:
            log.warning(f"Scene icon delete (OBS): {e}")
    else:
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
        local_path = os.path.join(static_dir, os.path.basename(file_key))
        try:
            if os.path.exists(local_path):
                os.remove(local_path)
        except Exception as e:
            log.warning(f"Scene icon delete (local): {e}")

@router.get("/skill-scope-audit", operation_id="scenes_skill_scope_audit", summary="Audit scene skill scope", description="Read-only audit (Issue #1564/#1721): scans active repo scenes and reports nodes whose skill scope conflicts (user-scope skills referenced by repo-shared scenes). Accepts session token (tk_) restricted to its bound repo, read-only. Returns violations[{scene_id,scene_name,node_id,node_tag,skill,actual_scope,expected_scope,suggested_skills}] plus summary counts; never writes.")
def audit_scene_skill_scope(repo: str = "", limit: int = Query(default=200, ge=1, le=1000),
                            user: dict = Depends(get_current_user_or_api_key)):
    if is_repo_session(user):
        _bound_repo_key = bound_repo_key(user)
        if not _bound_repo_key:
            raise HTTPException(status_code=403, detail={"code": 403,
                                                         "message": "会话 token 仅可体检绑定仓库的技能 scope"})
        if repo:
            from src.kernel.repo_key import bare_matches, same_repo_key
            if bare_matches(_bound_repo_key, repo):
                _explicit_repo_key = _bound_repo_key
            else:
                _explicit_repo_key = _resolve_repo_key(repo)
            if not same_repo_key(_explicit_repo_key, _bound_repo_key):
                raise HTTPException(status_code=403, detail={"code": 403,
                                                             "error_code": "REPO_OUT_OF_SESSION_SCOPE",
                                                             "message": "会话 token 仅可体检本仓技能 scope，越权仓库已拒绝"})
            repo_key = _explicit_repo_key
        else:
            repo_key = _bound_repo_key
    else:
        repo_key = _resolve_scene_repo_key(repo, user)
    if not repo_key:
        raise HTTPException(status_code=400,
                            detail={"code": 400, "message": "请先选择仓库"})
    if not isinstance(limit, int) or limit < 1:
        limit = 200
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT scene_id, name, display_name, nodes_json FROM devops_pipeline_scene "
                "WHERE repo_key=? AND is_active=1 ORDER BY id LIMIT ?",
                (repo_key, limit))
            rows = c.fetchall()
        except Exception as e:
            if "no such column" not in str(e).lower():
                raise
            c.execute(
                "SELECT scene_id, name, nodes_json FROM devops_pipeline_scene "
                "WHERE repo_key=? AND is_active=1 ORDER BY id LIMIT ?",
                (repo_key, limit))
            rows = [(r[0], r[1], "", r[2]) for r in c.fetchall()]
    violations = []
    conflict_scenes = set()
    for scene_id, name, display_name, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json) if nodes_json else []
        except Exception:
            nodes = []
        scene_name = display_name or name or scene_id
        for v in _collect_scene_skill_scope_violations(nodes, repo_key):
            item = _project_scene_scope_violation(v)
            item["scene_id"] = scene_id
            item["scene_name"] = scene_name
            item["suggested_skills"] = list(v.get("rebind_candidates") or [])
            item["root_cause"] = v.get("root_cause") or ""
            item["repair_paths"] = list(v.get("repair_paths") or [])
            violations.append(item)
            conflict_scenes.add(scene_id)
    return {
        "repo": repo_key,
        "read_only": True,
        "checked_scenes": len(rows),
        "conflict_scenes": len(conflict_scenes),
        "total_conflicts": len(violations),
        "violations": violations,
        "note": (
            "只读体检：下列场景节点引用了 user 级技能（按名引用属隐式漂移需处理；显式 skill_id 绑定为 #4041 合法口径，仅提示）。"
            "请改用 repo/official 级技能后重新保存场景；本接口不会改写任何数据。"
            "suggested_skills 仅为改绑指引，需仓库管理员显式改绑。"
            "可调用 POST /api/scenes/skill-scope-repair（mode=copy|unbind）批量修复。"
        ) if violations else "只读体检：未发现技能 scope 冲突。",
    }


@router.post("/skill-scope-repair", operation_id="scenes_skill_scope_repair",
             summary="Batch repair scene skill scope conflicts",
             description="Issue #6499: repairs active repo scenes whose nodes reference a user-scope skill by copying the personal skill to the repo (mode=copy) or clearing the mismatched reference (mode=unbind). dry_run=1 returns the planned actions without writing. Requires repo membership.",
             dependencies=[Depends(require_no_session_token)])
@audited
def repair_scene_skill_scope(repo: str = "",
                             mode: str = Query(default="unbind", description="unbind | copy"),
                             limit: int = Query(default=200, ge=1, le=1000),
                             dry_run: bool = Query(default=False),
                             user: dict = Depends(require_org_member)):
    repo_key = _resolve_scene_repo_key(repo, user)
    if not repo_key:
        raise HTTPException(status_code=400,
                            detail={"code": 400, "message": "请先选择仓库"})
    from src.domains.mgmt.routes.skills import _user_repo_keys
    from src.kernel.repo_key import same_repo_key
    _owned = _user_repo_keys(user)
    if not any(same_repo_key(repo_key, k) for k in _owned):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "无权修复该仓库的场景技能 scope（需托管该仓库）"})
    mode = (mode or "unbind").strip().lower()
    if mode not in ("unbind", "copy"):
        raise HTTPException(status_code=400,
                            detail={"code": 400, "message": "mode 必须为 unbind 或 copy"})
    from src.kernel.repo_key import from_repo_key
    from src.domains.mgmt.pipeline_config import update_custom_scene
    repo_display = from_repo_key(repo_key) or repo
    if not isinstance(limit, int) or limit < 1:
        limit = 200
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT scene_id, name, display_name, nodes_json FROM devops_pipeline_scene "
                "WHERE repo_key=? AND is_active=1 ORDER BY id LIMIT ?",
                (repo_key, limit))
            rows = c.fetchall()
        except Exception as e:
            if "no such column" not in str(e).lower():
                raise
            c.execute(
                "SELECT scene_id, name, nodes_json FROM devops_pipeline_scene "
                "WHERE repo_key=? AND is_active=1 ORDER BY id LIMIT ?",
                (repo_key, limit))
            rows = [(r[0], r[1], "", r[2]) for r in c.fetchall()]
    scenes: list[dict] = []
    total_actions = 0
    for scene_id, name, display_name, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json) if nodes_json else []
        except Exception:
            nodes = []
        scene_name = display_name or name or scene_id
        violations = _collect_scene_skill_scope_violations(
            nodes, repo_key, scene_id=scene_id, user_id=user.get("id") or "")
        if not violations:
            continue
        repaired_nodes, actions = _repair_scene_skill_scope_nodes(
            nodes, violations, mode, repo_display, user)
        if actions and not dry_run:
            update_custom_scene(scene_id, repo_key, nodes=repaired_nodes,
                                user_id=norm_uid(user.get("id") or 0))
        total_actions += len(actions)
        scenes.append({"scene_id": scene_id, "scene_name": scene_name,
                       "actions": actions})
    if not dry_run and scenes:
        try:
            from src.domains.mgmt.auth import audit as auth_audit
            auth_audit.log_audit(
                "scene_skill_scope_repair", operator_id=user.get("id") or 0,
                detail={"repo_key": repo_key, "mode": mode,
                        "repaired_scenes": len(scenes),
                        "total_actions": total_actions,
                        "scene_ids": [s["scene_id"] for s in scenes],
                        "actions_summary": [
                            {"scene_id": s["scene_id"],
                             "actions": [a.get("action") for a in s["actions"]]}
                            for s in scenes],
                        "operator": user.get("username") or ""})
        except Exception as _audit_err:
            log.warning(f"scene-skill-scope-repair audit failed repo={repo_key}: {_audit_err}")
    return {
        "repo": repo_key,
        "mode": mode,
        "dry_run": bool(dry_run),
        "checked_scenes": len(rows),
        "repaired_scenes": len(scenes),
        "total_actions": total_actions,
        "scenes": scenes,
        "note": ("计划动作，未写入任何数据（dry_run）。" if dry_run
                 else "已按 mode 修复；环境类冲突跳过，需人工处理。"),
    }


@router.post("/{scene_id}/custom-env/detect",
             operation_id="scenes_custom_env_detect",
             summary="Detect custom env vars from bound skills",
             description="AI-assisted detection: read each node's SKILL.md, recall candidate variables by rules, "
                         "then let the platform LLM decide which ones a user must fill in scene custom config. "
                         "Returns [{name, fill, placeholder, scope, skill}]. Read-only; result cached by skill content hash.")
@audited
def detect_scene_custom_env(scene_id: str, repo: str = "",
                            lang: str = Query(default="zh", description="提示语言：zh | en"),
                            user: dict = Depends(get_current_user_or_api_key)):
    from src.api.deps import check_repo_access

    repo_key = _resolve_scene_repo_key(repo, user)
    if repo_key:
        check_repo_access(user, repo_key)
    if not _scene_row_exists(scene_id, repo_key):
        if _scene_row_exists_in_other_repo(scene_id, repo_key):
            raise _scene_error("scene_forbidden", "场景不属于当前仓库")
        raise _scene_error("scene_not_found", "场景不存在")
    job_id = _start_detect_job(scene_id, repo_key, user.get("id"), lang,
                               owner_user_id=user.get("id"))
    return JSONResponse(status_code=202, content={"job_id": job_id, "status": "running"})


@router.get("/{scene_id}/custom-env/detect/jobs/{job_id}",
            operation_id="scenes_custom_env_detect_job",
            summary="Poll a custom-env detection job",
            description="Returns {status: running|done|error, items?, skipped?, count?, trace?, error?}. "
                        "Jobs expire after 10 minutes; ownership is re-checked per request.")
def poll_scene_custom_env(scene_id: str, job_id: str, repo: str = "",
                          user: dict = Depends(get_current_user_or_api_key)):
    from src.api.deps import check_repo_access
    from src.domains.mgmt.scene_env_detect import get_detect_job

    repo_key = _resolve_scene_repo_key(repo, user)
    if repo_key:
        check_repo_access(user, repo_key)
    if not _scene_row_exists(scene_id, repo_key):
        raise _scene_error("scene_not_found", "场景不存在")
    job = get_detect_job(job_id, scene_id=scene_id, user_id=user.get("id"))
    if not job:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "识别任务不存在或已过期"})
    out = {"status": job.get("status"), "error": job.get("error") or ""}
    if job.get("result"):
        out.update(job["result"])
    return out


@router.get("/{scene_id}", operation_id="scenes_detail", summary="Get scene detail", description="Scene detail with nodes + engine info. Dual: user (JWT/API key) and session token (tk_, agent reads its current scene pipeline on demand). Issue #4502: accepts optional `issue_number` (issue context, e.g. `4502` / `#4502`) and resolves the Issue-bound scene (same source as a2a handoff: get_issue_scene -> get_pipeline_config); scene_id=`auto|current|issue` resolves to the Issue's effective scene. Failures are distinguishable (non-bare 404): scene_not_found (404), scene_no_binding (409), scene_forbidden (403), each with an `alternative` hint (use issues detail pipeline.segments / pass --repo). Existing scene_id direct lookup semantics are preserved (direct hit wins). Issue #1721/#1758/#4041: each node additionally exposes resolvable (bool), skill_scope, skill_owner, is_user_skill and scope_check{ok,skill,actual_scope,skill_scope,owner,is_user_skill,expected_scope,reason} under the single judge (scene_skill_scope.evaluate). Issue #4041: a user-scope skill with a valid explicit skill_id is allowed (resolvable=true, is_user_skill=true) because the whole repo shares that personal asset; name-only user-scope skills are still rejected and an invalid/inactive skill_id falls back to name resolution. Issue #3582: `nodes` is the full scene definition (including disabled/unresolvable nodes) for display and diagnosis; the dispatchable set is `available_nodes` / `valid_targets` (same resolver as a2a handoff, so every listed target is accepted without 409). `valid_targets` contains each valid node's dispatchable role names — any name among the node id or display tag that falls in the platform dispatchable agent whitelist (org/legacy scenes: id=org_*/tag=issue yields `issue`), matching exactly what POST /api/a2a accepts.")
def get_scene_detail(scene_id: str, repo: str = "",
                     issue_number: str = Query(default="", description="Issue 上下文（编号，接受 4502 / #4502）；按 Issue 绑定场景解析，需会话 token 或显式 --repo"),
                     user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    repo_key = _resolve_scene_repo_key(repo, user)
    _require_scene_repo_read(user, repo_key)
    _issue_ctx = _resolve_issue_scene_context(repo, repo_key, user, issue_number)
    if scene_id in ("auto", "current", "issue") and _issue_ctx.get("effective_scene_id"):
        scene_id = _issue_ctx["effective_scene_id"]
        repo_key = _issue_ctx.get("repo_key") or repo_key
    cfg = get_pipeline_config(scene_id, repo_key=repo_key) if scene_id else None
    if not repo and user and is_repo_session(user):
        if cfg is None or not _scene_row_exists(scene_id, repo_key):
            cfg = _resolve_session_bound_scene(scene_id, user) or cfg
    if not cfg and _issue_ctx.get("explicit") and _issue_ctx.get("effective_scene_id"):
        _effective = _issue_ctx["effective_scene_id"]
        if _effective != scene_id:
            scene_id = _effective
            repo_key = _issue_ctx.get("repo_key") or repo_key
            cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if cfg and cfg.get("fallback"):
        cfg = None
    if not cfg:
        _bound_hint = _issue_ctx.get("effective_scene_id") or ""
        try:
            from src.domains.mgmt.pipeline_config import scene_candidates
            _candidates = scene_candidates(scene_id, repo_key)
        except Exception:
            _candidates = []
        if _issue_ctx.get("issue_id") and not _bound_hint:
            raise _scene_error(
                "scene_no_binding",
                f"Issue {_issue_ctx.get('issue_id')} 未绑定任何场景"
                f"（仓库 {repo_key or '-'} 也未配置默认场景）",
                issue=_issue_ctx.get("issue_id"), repo_key=repo_key,
                candidates=_candidates)
        if (_issue_ctx.get("explicit") and repo_key and scene_id
                and _scene_row_exists_in_other_repo(scene_id, repo_key)):
            raise _scene_error(
                "scene_forbidden",
                f"场景 '{scene_id}' 不在当前仓库 {repo_key} 的可见范围"
                "（可能属于其它仓库，请附 --repo <owner/repo> 或确认访问权限）",
                scene_id=scene_id, repo_key=repo_key, candidates=_candidates)
        raise _scene_error(
            "scene_not_found",
            f"场景 '{scene_id}' 不存在或未应用（跨仓库场景请附 --repo <owner/repo> 后重试）",
            scene_id=scene_id, repo_key=repo_key, bound_scene_id=_bound_hint,
            issue=_issue_ctx.get("issue_id") or "", candidates=_candidates)
    resolved_id = cfg.get("scene_id") or scene_id
    from src.api.scene_targets import resolve_scene_targets
    _res = resolve_scene_targets(resolved_id, repo_key=repo_key, cfg=cfg,
                                 operator_id=user.get("id") or 0)
    nodes = _res.get("nodes") or cfg.get("nodes") or []
    _ao = cfg.get("advanced_options") or {}
    _declared_options = {
        "work_branch": _ao.get("work_branch", "") or "",
        "a2a_tail_template": _ao.get("a2a_tail_template", "") or "",
        "evaluation_type": _ao.get("evaluation_type", "") or "",
    }
    return {"id": resolved_id, "name": cfg["name"], "nodes": nodes,
            "available_nodes": list(_res.get("available_nodes") or []),
            "valid_targets": list(_res.get("valid_targets") or []),
            "display_name": cfg.get("display_name") or cfg["name"],
            "onboarding": cfg.get("onboarding", ""),
            "scene_type": cfg.get("scene_type", "standard"),
            "advanced_options": _declared_options,
            "naming": cfg.get("naming") or {}}
@router.get("/skills/{agent_type}", operation_id="scenes_skills_for_agent", summary="List skills for agent type", description="Lists selectable skills for an agent type (search + scope filter + paging). Response contract: each skill item exposes (skill_id, scope, skill_name) which together form the unique selection key for frontend consumers — official/repo/user scoped skills may share the same skill_name, so skill_name alone MUST NOT be used as a selection/cache key.")
def list_skills_for_agent(agent_type: str, user: dict = Depends(get_current_user_or_api_key),
                          q: str = "", scope: str = "", repo: str = "",
                          page: int = Query(1, ge=1, description="页码，从 1 开始"),
                          page_size: int = Query(20, ge=1, le=200, description="每页条数，1-200")):
    from src.kernel.session_manager import db, db_lock
    skills = []

    repo_key = _resolve_scene_repo_key(repo or "", user)
    user_id = str(user.get("id", ""))
    total, _skill_rows = _rt_scenes.scene_skill_search(
        user_id, repo_key, q=q or "", scope=scope or "", page=page, page_size=page_size,
        agent_type=(agent_type or "").strip().lower())
    for r in _skill_rows:
        skills.append({"skill_id": r[0], "skill_name": r[1], "display_name": r[2] or r[1], "scope": r[3], "owner_id": r[4] or "", "description": r[5] or "", "agent_type": r[6] or ""})
    return {"skills": skills, "total": total}


@router.get("/plugins/{agent_type}", operation_id="scenes_plugins_for_agent",
            summary="List plugins for agent type",
            description=("Issue #5461: selectable plugins for a scene node (search + scope filter). "
                         "Each item exposes (plugin_name, scope) as the unique selection key plus "
                         "`installed` (registered server-side). scope=installed marks registry-only "
                         "plugins; official/repo/user follow the plugin market visibility rules."))
def list_plugins_for_agent(agent_type: str, user: dict = Depends(get_current_user_or_api_key),
                           q: str = "", scope: str = "", repo: str = ""):
    from src.kernel.session_manager import db, db_lock
    repo_key = _resolve_scene_repo_key(repo or "", user)
    user_id = str(user.get("id") or "")
    plugins = []
    seen = set()

    try:
        with db_lock:
            _cur = db.execute(
                "SELECT name, display_name, description, scope, owner_id FROM grape_t_plugin "
                "WHERE status='active' AND (scope='official' OR "
                "(scope='repo' AND owner_id=?) OR (scope='user' AND owner_id=?))",
                (repo_key, user_id))
            rows = [tuple(r) for r in _cur]
    except Exception as _e:
        log.warning(f"scenes_plugins_for_agent: market query failed: {_e}")
        rows = []
    for r in rows or []:
        name = r[0] or ""
        if not name:
            continue
        key = (name, r[3] or "official")
        if key in seen:
            continue
        seen.add(key)
        plugins.append({
            "plugin_name": name, "name": name,
            "display_name": r[1] or name,
            "description": r[2] or "",
            "scope": r[3] or "official",
            "owner_id": r[4] or "",
            "installed": False,
            "agent_type": agent_type or "",
        })

    try:
        from src.domains.mgmt.plugins.registry import list_plugins as _list_installed
        installed = {p.get("name"): p for p in (_list_installed() or []) if p.get("name")}
    except Exception as _e:
        log.warning(f"scenes_plugins_for_agent: registry query failed: {_e}")
        installed = {}
    for p in plugins:
        _row = installed.get(p["plugin_name"])
        if _row:
            p["installed"] = True
            if not p.get("display_name") or p["display_name"] == p["plugin_name"]:
                p["display_name"] = _row.get("display_name") or p["display_name"]
    for name, p in installed.items():
        if any(x["plugin_name"] == name for x in plugins):
            continue
        plugins.append({
            "plugin_name": name, "name": name,
            "display_name": p.get("display_name") or name,
            "description": p.get("description") or "",
            "scope": "installed", "owner_id": "",
            "installed": True, "agent_type": agent_type or "",
        })

    try:
        from src.domains.mgmt.plugins.resolver import get_agent_plugins
        _defaults = set(get_agent_plugins((agent_type or "").strip().lower()))
    except Exception:
        _defaults = set()
    for p in plugins:
        p["agent_default"] = p["plugin_name"] in _defaults

    _q = (q or "").strip().lower()
    _scope = (scope or "").strip()
    if _q:
        plugins = [p for p in plugins
                   if _q in " ".join([p["plugin_name"], p["display_name"],
                                      p["description"]]).lower()]
    if _scope:
        plugins = [p for p in plugins if p["scope"] == _scope]
    order = {"installed": 0, "official": 1, "repo": 2, "user": 3}
    plugins.sort(key=lambda p: (order.get(p["scope"], 9), p["plugin_name"]))
    return {"plugins": plugins, "total": len(plugins)}


SOUL_MAX_LEN = 20000


def _node_soul(node) -> str:
    if not isinstance(node, dict):
        return ""
    raw = node.get("soul")
    return str(raw).strip() if isinstance(raw, str) else ""


def _node_soul_name(node) -> str:
    if not isinstance(node, dict):
        return ""
    raw = node.get("soul_name")
    name = str(raw).strip() if isinstance(raw, str) else ""
    return name or str(node.get("tag") or node.get("id") or "").strip()


class SceneNodeInput(BaseModel):
    id: str
    tag: str = ""
    skill: str = ""
    skill_id: int = 0
    evaluation_type: str = ""
    soul: str = ""
    soul_name: str = ""
    skill_pending: str = ""
    mode: str = "emit"
    next: str = "done"
    handoff: str = "a2a"
    wait_for_dispatch: bool = False
    skip: list = []
    enabled: bool = True
    engine_runtime_ids: list = []
    plugins: list = []
    plugin_pending: list = []
    plugin_user_confirmed: list = []
    engine_runtime_uids: list = []
    engine_selector: dict = {}
    engine_priorities: dict = {}
    artifacts: dict = {}
    display_name: str | None = None
    duty: str | None = None

class CreateSceneRequest(BaseModel):
    scene_id: str = ""
    name: str
    description: str = ""
    scope: str = "repo"
    nodes: list[SceneNodeInput] = []
    icon: str = ""
    scene_type: str = "standard"
    pr_subscription_enabled: bool = False
    linked_repos: list = []
    naming: dict | None = None
    repo: str = ""

class UpdateSceneRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    nodes: list[SceneNodeInput] = []
    icon: str | None = None
    pr_subscription_enabled: bool | None = None
    linked_repos: list | None = None
    naming: dict | None = None

class ApplySceneRequest(BaseModel):
    scene_id: str
    strict: bool = False

def _validate_scene_node_roles(nodes: list):
    from src.domains.runtime.public import known_agent_roles
    _roles = known_agent_roles()
    for node in nodes:
        _id = (node.get("id") or "").strip() if isinstance(node, dict) else ""
        if _id and _id not in _roles:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"节点角色非法：'{_id}'（节点 id 必须为角色名），"
                           f"合法角色：{', '.join(sorted(_roles))}"})

NODE_DISPLAY_NAME_MAX_LEN = 50
NODE_DUTY_MAX_LEN = 200
NAMING_PRESET_MAX_LEN = 50
NAMING_KEYS = frozenset({"preset", "nodes"})
NAMING_NODE_KEYS = frozenset({"display_name", "duty"})


def _validate_node_naming_fields(node: dict, tag: str):
    for field, max_len in (("display_name", NODE_DISPLAY_NAME_MAX_LEN),
                           ("duty", NODE_DUTY_MAX_LEN)):
        if field not in node:
            continue
        value = node.get(field)
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"节点 {tag} 的 {field} 不能为空"})
        if len(value) > max_len:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"节点 {tag} 的 {field} 超长：当前 {len(value)} 字符，"
                            f"上限 {max_len} 字符")})


def _reject_unknown_keys(payload: dict, allowed, label: str):
    unknown = sorted(str(k) for k in payload if k not in allowed)
    if unknown:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"{label}包含未知字段：{'、'.join(unknown)}"})


def _validate_scene_naming(naming):
    if not isinstance(naming, dict):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "命名配置 naming 必须为对象"})
    _reject_unknown_keys(naming, NAMING_KEYS, "命名配置")
    if "preset" in naming:
        preset = naming.get("preset")
        if not isinstance(preset, str) or not preset.strip():
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "命名配置 preset 必须为非空字符串"})
        if len(preset) > NAMING_PRESET_MAX_LEN:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"命名配置 preset 超长：当前 {len(preset)} 字符，"
                            f"上限 {NAMING_PRESET_MAX_LEN} 字符")})
    if "nodes" not in naming:
        return
    nodes_map = naming.get("nodes")
    if not isinstance(nodes_map, dict):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "命名配置 naming.nodes 必须为对象映射"})
    from src.domains.runtime.public import known_agent_roles
    from src.kernel.agent_roles import ROLES as CANONICAL_ROLES
    allowed_roles = set(known_agent_roles()) | set(CANONICAL_ROLES)
    for key, entry in nodes_map.items():
        if key not in allowed_roles:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"命名配置节点 '{key}' 不是合法角色"})
        if not isinstance(entry, dict):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"命名配置节点 {key} 必须为对象"})
        _reject_unknown_keys(entry, NAMING_NODE_KEYS, f"命名配置节点 {key} ")
        _validate_node_naming_fields(entry, str(key))


def _extract_scene_naming(body) -> dict | None:
    if "naming" not in body.model_fields_set:
        return None
    _validate_scene_naming(body.naming)
    return body.naming


def _scene_nodes_payload(nodes: list) -> list:
    out = []
    for node in nodes:
        payload = node.model_dump()
        for field in ("display_name", "duty"):
            if field not in node.model_fields_set:
                payload.pop(field, None)
        out.append(payload)
    return out


def _validate_scene_nodes(nodes: list, *, require_configured: bool = True):
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        tag = str(node.get("tag") or node.get("id") or "").strip()
        _validate_node_naming_fields(node, tag)
        enabled = node.get("enabled", True) is not False
        raw_soul = node.get("soul")
        if isinstance(raw_soul, str) and len(raw_soul) > SOUL_MAX_LEN:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"节点 {tag} 的 Soul 超长：当前 {len(raw_soul)} 字符，"
                            f"上限 {SOUL_MAX_LEN} 字符")})
        if not enabled or not require_configured:
            continue
        if str(node.get("skill_pending") or "").strip():
            continue
        skill = str(node.get("skill") or "").strip()
        if not skill and not _node_soul(node):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"节点 {tag} 未配置技能或 Soul"})

def _validate_scene_node_artifacts(nodes: list):
    from src.domains.runtime.engine.node_artifacts import strict_check_nodes
    try:
        strict_check_nodes(nodes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})

def _selector_scene_values() -> list:
    try:
        from src.kernel.bulk_read import reader
        with reader() as c:
            rows = c.execute("SELECT DISTINCT name FROM scene_market WHERE is_active=1").fetchall()
        vals = sorted({str(r[0]).strip().lower() for r in rows if r and str(r[0] or "").strip()})
        return vals + ["default"] if "default" not in vals else vals
    except Exception as e:
        log.warning(f"_selector_scene_values: scene_market lookup failed: {e}")
        return ["default"]


def _coerce_engine_id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _filter_existing_engine_ids(eids) -> list:
    keep = []
    for eid in eids or []:
        _eid = _coerce_engine_id(eid)
        if _eid is None:
            log.warning(f"_filter_existing_engine_ids: 剔除非法引擎 ID {eid!r}")
            continue
        try:
            _row = _rt_scenes.runtime_with_credential(_eid)
        except Exception as _ge:
            log.warning(f"_filter_existing_engine_ids: 引擎 {_eid} 存在性查询失败（保留）: {_ge}")
            keep.append(_eid)
            continue
        if _row:
            keep.append(_eid)
        else:
            log.warning(f"_filter_existing_engine_ids: 剔除不存在的引擎 ID {_eid}")
    return keep


def _validate_scene_engine_ids(nodes: list, repo_key: str, username: str = "",
                               org_id: str = ""):
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import from_repo_key, repo_key_claim_fold
    from src.domains.runtime.public import node_agent_role, validate_selector_tags
    _repo_norm = repo_key_claim_fold((from_repo_key(repo_key) or "").strip())
    _filter_org = ""
    try:
        from src.domains.mgmt.user.org_db import is_org_personal
        if org_id and not is_org_personal(org_id):
            _filter_org = str(org_id)
    except Exception as _oe:
        log.warning(f"_validate_scene_engine_ids: org scope probe failed: {_oe}")
        _filter_org = ""
    _bound_repos: dict[int, set] = {}
    for node in nodes:
        tag = node_agent_role(node)
        eids = node.get("engine_runtime_ids") or []
        _raw_eids = list(eids)
        uids = [str(u or "").strip() for u in (node.get("engine_runtime_uids") or [])
                if str(u or "").strip()]
        selector = node.get("engine_selector") or {}
        _sel_tags = (selector.get("tags") or []) if isinstance(selector, dict) else []
        if not tag:
            continue
        if eids and uids:
            _legacy_dual = False
            if not _sel_tags:
                try:
                    from src.kernel.engine_uid import is_uid_str as _is_uid
                    from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid as _rid_of
                    _uid_rids = set()
                    for _u in uids:
                        if not _is_uid(_u):
                            break
                        _r = _rid_of(_u.lower())
                        if not _r:
                            break
                        _uid_rids.add(int(_r))
                    else:
                        try:
                            _eid_set = {int(e) for e in eids}
                        except (ValueError, TypeError):
                            _eid_set = None
                        _legacy_dual = _eid_set is not None and _uid_rids == _eid_set
                except Exception as _le:
                    log.warning(f"_validate_scene_engine_ids: legacy dual-write probe failed: {_le}")
                    _legacy_dual = False
            if _legacy_dual:
                log.info(f"节点 {tag} 检测到 T11 升格遗留 ids/uids 双写（集合一致），"
                         f"按 uids 权威归一后继续校验")
                eids = []
            else:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"节点 {tag} 的 engine_runtime_ids 与 engine_runtime_uids 不可同时非空"
                               f"（三模式互斥，请二选一保存）"})
        if _sel_tags and (eids or uids):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"节点 {tag} 的 engine_selector 与引擎清单绑定不可同时非空"
                           f"（按标签筛选 / 按引擎选择二选一，切换模式将清空另一模式）"})
        if _sel_tags:
            _err = validate_selector_tags(_sel_tags, scene_values=_selector_scene_values())
            if _err:
                raise HTTPException(status_code=400, detail={"code": 400, "message": _err})
        _prio = node.get("engine_priorities")
        if _prio not in (None, {}):
            _allowed = set()
            for _x in eids:
                try:
                    _allowed.add(str(int(_x)))
                except (TypeError, ValueError):
                    continue
            try:
                from src.domains.mgmt.pipeline_config import normalize_engine_priorities
                normalize_engine_priorities(_prio, _allowed, strict=True)
            except ValueError as _pve:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"节点 {tag} 的 {_pve}"})
        if not eids and not uids:
            continue
        from src.kernel.engine_uid import is_uid_str
        _resolved_eids = []
        for eid in eids:
            if isinstance(eid, str) and is_uid_str(eid.strip()):
                from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid
                _rid = get_runtime_id_by_engine_uid(eid.strip().lower())
                if not _rid:
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"节点 {tag} 绑定的引擎 uid 无效: {eid.strip()}（请从引擎详情面板复制有效 uid）"})
                _resolved_eids.append(_rid)
            else:
                _resolved_eids.append(eid)
        for u in uids:
            if is_uid_str(u):
                from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid
                _uid_rid = get_runtime_id_by_engine_uid(u.lower())
                if not _uid_rid:
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"节点 {tag} 绑定的引擎 uid 无效: {u}（请从引擎详情面板复制有效 uid）"})
                _resolved_eids.append(_uid_rid)
            else:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"节点 {tag} 绑定的引擎 uid 无效: {u}（请从引擎详情面板复制有效 uid）"})
        eids = _resolved_eids
        if _raw_eids and not uids:
            node["engine_runtime_ids"] = list(_resolved_eids)
        for eid in eids:
            _eid = _coerce_engine_id(eid)
            if _eid is None:
                continue
            with db_lock:
                row = _rt_scenes.runtime_with_credential(_eid)
            if not row or len(row) < 3:
                log.warning(f"_validate_scene_engine_ids: 节点 {tag} 的引擎 ID {_eid} 不存在或行数据异常（已跳过）")
                continue
            _cred_id, _scope, _owner_id = row[0] or 0, row[1] or "global", row[2] or ""
            if _scope == "repo" and _cred_id > 0:
                _own = _bound_repos.get(_cred_id)
                if _own is None:
                    _own = _rt_scenes.credential_repo_set_with_primary(
                        _cred_id, _owner_id, cache=_bound_repos,
                        log_tag="scenes.validate")
                if _rt_scenes.repo_set_excludes(_own, _repo_norm):
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"节点 {tag} 的引擎 {_eid} 不属于当前仓库 {_repo_norm}"
                                   f"（引擎凭据绑定：{', '.join(sorted(_own))}）"})
            if _filter_org:
                _engine_org = _rt_scenes.runtime_org_id(_eid)
                if _engine_org and _engine_org != _filter_org:
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"节点 {tag} 的引擎 {_eid} 属于组织 {_engine_org}，"
                                   f"不属于当前组织 {_filter_org}，不可绑定；"
                                   f"请选择本组织引擎或平台共享（global）引擎"})
            _cap_hit = _rt_scenes.runtime_capability_match(_eid, tag)
            if not _cap_hit:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"节点 {tag} 的引擎 {_eid} 没有该角色能力标签（{tag}），请重新选择"})


def _validate_scene_pool_capability(nodes: list, *, is_new: bool):
    from src.domains.runtime.public import node_agent_role
    _checked = set()
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        if node.get("enabled") is False:
            continue
        role = (node_agent_role(node) or "").strip().lower()
        if not role or role in _checked:
            continue
        _selector = node.get("engine_selector")
        _sel_tags = (_selector.get("tags") or []) if isinstance(_selector, dict) else []
        if (node.get("engine_runtime_ids") or node.get("engine_runtime_uids")
                or _sel_tags):
            continue
        _checked.add(role)
        try:
            total, caps_enabled, _cap_hit = _rt_scenes.pool_capability_snapshot(role)
        except Exception as e:
            log.warning(f"_validate_scene_pool_capability: capability probe failed "
                        f"for role={role}: {e}")
            continue
        if total <= 0:
            return
        if caps_enabled <= 0:
            log.debug(f"_validate_scene_pool_capability: capability table empty, "
                      f"treat as transient (role={role})")
            continue
        if _cap_hit:
            continue
        _msg = (f"场景声明了 {role} 节点，但当前没有任何启用中的引擎具备 {role} 能力"
                f"（引擎能力表既无 {role} 也无 'all' 通配）——该节点任务入队后将无引擎可认领，"
                f"会一直停留在排队中（Issue #4443）。请先在引擎详情里为该角色勾选 {role} 能力，"
                f"或为该节点显式绑定引擎。")
        if is_new:
            raise HTTPException(status_code=400, detail={"code": 400, "message": _msg})
        log.warning(f"_validate_scene_pool_capability (scene update): {_msg}")


def _upgrade_scene_nodes_uid(nodes: list):
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        eids = node.get("engine_runtime_ids") or []
        uids = node.get("engine_runtime_uids") or []
        if (node.get("engine_selector") or {}).get("tags"):
            continue
        if uids:
            if eids:
                node["engine_runtime_ids"] = []
            continue
        try:
            from src.domains.mgmt.user.db import get_engine_uid_by_runtime_id
            resolved = [get_engine_uid_by_runtime_id(int(x)) for x in eids]
        except (TypeError, ValueError):
            continue
        if not resolved or any(not u for u in resolved):
            continue
        node["engine_runtime_uids"] = [str(u).strip().lower() for u in resolved if u]
        node["engine_runtime_ids"] = []


@router.post("", operation_id="scenes_create", summary="Create scene", description="Creates a custom scene (associated only with the repo, no user-level).",
             dependencies=[Depends(require_no_session_token)])
@audited
def create_scene(body: CreateSceneRequest, user: dict = Depends(require_org_member), repo: str = "",
                 request: Request = None):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    from src.kernel.repo_key import to_repo_key
    import uuid

    if body.scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "不可创建官方场景"})
    if body.scope != "repo":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅支持仓库级场景"})

    if repo:
        repo_key = _resolve_repo_key(repo)
    elif (getattr(body, "repo", "") or "").strip():
        repo_key = _resolve_repo_key(body.repo.strip())
    else:
        repo_key = ""
        try:
            _repo = app_current_repo()
            if _repo:
                repo_key = _resolve_repo_key(f"{_repo.get('owner','')}/{_repo.get('name','')}")
        except Exception:
            repo_key = ""
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库级场景需要先选择仓库"})

    _require_scene_repo_write(user, repo_key, "repo.scene.create")

    _validate_scene_node_roles(nodes_json := _scene_nodes_payload(body.nodes))
    _validate_scene_nodes(nodes_json)
    _validate_scene_node_artifacts(nodes_json)
    _scene_naming = _extract_scene_naming(body)
    _validate_scene_engine_ids(nodes_json, repo_key, user.get("username") or "",
                                   user.get("org_id") or "")
    _validate_scene_pool_capability(nodes_json, is_new=True)
    _upgrade_scene_nodes_uid(nodes_json)

    scene_id = body.scene_id or str(uuid.uuid4())
    _linked_repos = _normalize_linked_repos(user, body.linked_repos or [])
    _operator_id = user.get("id") or 0
    _validate_scene_skill_scope(nodes_json, repo_key, scene_id=scene_id,
                                operator_id=_operator_id)
    _validate_scene_plugin_scope(nodes_json, repo_key, user_id=user.get("id") or "")
    _persist_scene_skill_ids(nodes_json, repo_key, scene_id,
                             operator_id=_operator_id)
    _audit_scene_user_skill_bindings(nodes_json, repo_key, scene_id, user, request)

    if body.pr_subscription_enabled:
        qa_node = next((n for n in body.nodes if n.tag == "qa"), None)
        _qa_ok = bool(qa_node) and qa_node.enabled and bool(
            str(qa_node.skill or "").strip() or str(qa_node.soul or "").strip())
        if not _qa_ok:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "开启 PR 订阅需要先配置 QA Agent 并启用技能或 Soul"})

    try:
        db_id = create_custom_scene(
            scene_id=scene_id, name=body.name, description=body.description,
            repo_key=repo_key, nodes=nodes_json, created_by=user.get("username") or "",
            icon=body.icon or "", scene_type="standard",
            pr_subscription_enabled=1 if body.pr_subscription_enabled else 0,
            linked_repos=_linked_repos, user_id=user.get("id") or 0,
            naming=_scene_naming)
    except Exception as e:
        err_upper = str(e).upper()
        if "UNIQUE" in err_upper or "DUPLICATE" in err_upper:
            raise HTTPException(status_code=409, detail={"code": 409, "message": f"场景 ID '{scene_id}' 已存在"})
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    log.info(f"Scene created: id={scene_id} repo={repo_key} by user={user.get('id')}")
    _audit_scene_linked_repos_set("create", scene_id, repo_key, _linked_repos, user, request)
    return {"scene_id": scene_id, "db_id": db_id, "message": "场景创建成功"}

def _scene_copy_source_meta(scene_id: str, repo_key: str):
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT created_by, advanced_options, icon FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                (scene_id, repo_key))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"scene copy: read source meta failed: {e}")
        return "", {}, "", False
    if not row:
        return "", {}, "", False
    created_by = row[0] or ""
    opts, parse_error = {}, False
    if row[1]:
        try:
            _o = json.loads(row[1])
            if isinstance(_o, dict):
                opts = _o
            else:
                parse_error = True
        except Exception:
            opts, parse_error = {}, True
    return created_by, opts, (row[2] or ""), parse_error

def _scene_copy_allowed_engines(repo_key: str, username: str, org_id: str = ""):
    from src.domains.runtime.public import query_engines
    _filter_org = 0
    try:
        from src.domains.mgmt.user.org_db import is_org_personal
        if org_id and not is_org_personal(org_id):
            _filter_org = str(org_id)
    except Exception:
        _filter_org = 0
    _cache: dict = {}

    def _ids(role: str) -> list:
        if role in _cache:
            return _cache[role]
        if not role:
            _cache[role] = []
            return _cache[role]
        try:
            engines = (query_engines(repo_key, "global", agent_type=role)
                       + query_engines(repo_key, "user", agent_type=role, username=username)
                       + query_engines(repo_key, "repo", agent_type=role)
                       + query_engines(repo_key, "local", agent_type=role, username=username))
        except Exception as e:
            log.warning(f"scene copy: query engines failed for role {role}: {e}")
            engines = []
        _ids_out, _seen = [], set()
        for e in engines:
            _rid = e.get("runtime_id")
            if _rid in _seen:
                continue
            _seen.add(_rid)
            if not engine_visible_for_org(e, _filter_org, viewer=username):
                continue
            _ids_out.append(_rid)
        _cache[role] = _ids_out
        return _ids_out

    return _ids

def _scene_copy_repo_accessible(user: dict, repo_key: str) -> bool:
    if not repo_key:
        return False
    if is_worker_or_api_key(user):
        return True
    uid = user.get("id", 0)
    if not uid:
        return False
    try:
        from src.kernel.repo_key import to_repo_key
        from src.domains.mgmt.user import db as user_db
        rk = to_repo_key(repo_key)
        from src.kernel.repo_key import repo_key_candidates
        candidates = set(repo_key_candidates(rk))
        return any((r or {}).get("repo_key") in candidates
                   for r in user_db.get_managed_repos(uid))
    except Exception as e:
        log.warning(f"scene copy: linked repo access check failed: {e}")
        return False

def _scene_copy_name(requested: str, source_name: str, existing_names) -> str:
    base = (requested or "").strip() or f"{(source_name or 'scene').strip()}-copy"
    base = base[:40]
    taken = {str(n).strip() for n in (existing_names or []) if n}
    if base not in taken:
        return base
    for i in range(2, 100):
        suf = str(i)
        cand = base[:40 - len(suf)] + suf
        if cand not in taken:
            return cand
    return base

class CopySceneRequest(BaseModel):
    name: str = ""

@router.post("/{scene_id}/copy", operation_id="scenes_copy", summary="Copy a scene", description="Copies a repo scene. The creator copies all custom-field values; other users only copy the field declarations (values cleared) and lose access to unavailable engines/skills/linked repos.")
@audited
def copy_scene(scene_id: str, body: CopySceneRequest | None = None,
               user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.domains.mgmt.pipeline_config import (
        create_custom_scene, _query_scene_by_id, _query_scenes_from_db)
    from src.kernel.scene_custom_env import normalize_custom_field
    import uuid

    repo_key = _resolve_repo_key(repo) if repo else ""
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})

    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.scene.copy")

    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在"})

    username = user.get("username") or ""
    source_created_by, source_opts, source_icon, source_parse_error = _scene_copy_source_meta(scene_id, repo_key)
    is_creator = bool(source_created_by) and username == source_created_by

    nodes = json.loads(json.dumps(existing.get("nodes") or [], ensure_ascii=False))
    _allowed = _scene_copy_allowed_engines(repo_key, username, user.get("org_id") or 0)
    dropped_engines, cleared_skills = [], []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        role = (node.get("id") or node.get("tag") or "").strip()
        _ok_ids = set(_allowed(role))
        _kept = []
        for eid in (node.get("engine_runtime_ids") or []):
            _eid = _coerce_engine_id(eid)
            if _eid is None:
                _eid = eid
            if _eid in _ok_ids:
                _kept.append(_eid)
            else:
                dropped_engines.append({"node_id": role, "engine_runtime_id": _eid})
        node["engine_runtime_ids"] = _kept
        _prio_src = node.get("engine_priorities")
        if isinstance(_prio_src, dict):
            try:
                from src.domains.mgmt.pipeline_config import normalize_engine_priorities
                _prio_kept = normalize_engine_priorities(_prio_src, [str(_x) for _x in _kept])
            except Exception:
                _prio_kept = {}
            if _prio_kept:
                node["engine_priorities"] = _prio_kept
            else:
                node.pop("engine_priorities", None)

    cleared_skills = _strip_personal_skills(nodes, repo_key, f"copy:{scene_id}")
    cleared_plugins = _strip_personal_plugins(nodes, repo_key, f"copy:{scene_id}",
                                              user.get("id") or "")

    _skill_violations = _collect_scene_skill_scope_violations(
        nodes, repo_key, username=username, user_id=user.get("id") or "",
        expected_scope="repo", scene_id=scene_id)
    for _v in _skill_violations:
        _tag = (_v.get("node_tag") or "").strip()
        _target = next((n for n in nodes if isinstance(n, dict)
                        and (n.get("id") or n.get("tag") or "").strip() == _tag), None)
        if _target is None:
            continue
        _orig_skill = _target.get("skill") or ""
        _target["skill_pending"] = _orig_skill
        _target["skill"] = ""
        _target["skill_id"] = 0
        if "skill_display_name" in _target:
            _target["skill_display_name"] = ""
        cleared_skills.append({"node_id": _tag, "skill": _orig_skill,
                               "owner": _v.get("owner_id") or ""})

    _validate_scene_nodes(nodes, require_configured=False)

    work_branch = source_opts.get("work_branch") or "main"
    redacted_fields, custom_fields = [], []
    for f in (source_opts.get("custom_fields") or []):
        if not isinstance(f, dict):
            continue
        nf = normalize_custom_field(f)
        if not nf.get("name"):
            continue
        _value = nf.get("value") or ""
        if not is_creator and _value:
            redacted_fields.append(nf["name"])
        custom_fields.append({
            "name": nf["name"],
            "value": _value if is_creator else "",
            "is_secret": bool(nf.get("is_secret")),
            "scope": nf.get("scope") or ["all"],
            "preset": bool(nf.get("preset")),
            "default_value": nf.get("default_value") or "",
            "description": nf.get("description") or "",
            "bind_repo": nf.get("bind_repo", ""),
        })
    preset_fields = [json.loads(json.dumps(f, ensure_ascii=False))
                     for f in (source_opts.get("preset_custom_fields") or [])
                     if isinstance(f, dict)]

    source_linked = source_opts.get("linked_repos")
    if source_linked is None:
        source_linked = existing.get("linked_repos") or []
    linked_repos, dropped_linked_repos = [], []
    for lr in (source_linked or []):
        if not isinstance(lr, dict):
            continue
        _rk = (lr.get("repo_key") or "").strip()
        if not _rk:
            continue
        _item = {"repo_key": _rk,
                 "branch": (lr.get("branch") or "").strip() or _DEFAULT_WORK_BRANCH}
        if not is_creator and not _scene_copy_repo_accessible(user, _rk):
            dropped_linked_repos.append(_rk)
            continue
        linked_repos.append(_item)

    pr_sub = int(existing.get("pr_subscription_enabled") or 0)
    pr_disabled = False
    if pr_sub:
        _qa = next((n for n in nodes if isinstance(n, dict)
                    and (n.get("id") == "qa" or n.get("tag") == "qa")), None)
        if not _qa or _qa.get("enabled") is False or not (
                str(_qa.get("skill") or "").strip() or _node_soul(_qa)):
            pr_sub = 0
            pr_disabled = True

    advanced_options = {
        "work_branch": work_branch,
        "custom_fields": custom_fields,
        "linked_repos": linked_repos,
    }
    if preset_fields:
        advanced_options["preset_custom_fields"] = preset_fields

    _ao_not_copied = []
    if str(work_branch or "main") != "main":
        _ao_not_copied.append("work_branch")
    _cf_names = [str(f.get("name")) for f in (custom_fields or [])
                 if isinstance(f, dict) and f.get("name")]
    if _cf_names:
        _ao_not_copied.append("custom_fields: " + ", ".join(_cf_names))

    _existing_names = []
    try:
        for s in (_query_scenes_from_db(repo_key=repo_key) or []):
            _existing_names.append(s.get("name") or "")
            _existing_names.append(s.get("display_name") or "")
    except Exception:
        pass
    final_name = _scene_copy_name(
        (body.name if body else "") or "",
        existing.get("display_name") or existing.get("name") or "",
        _existing_names)

    new_scene_id = str(uuid.uuid4())
    _rebase_scene_skill_ids(nodes, repo_key, new_scene_id)
    _persist_scene_skill_ids(nodes, repo_key, new_scene_id)
    try:
        db_id = create_custom_scene(
            scene_id=new_scene_id, name=final_name,
            description=existing.get("description") or "",
            repo_key=repo_key, nodes=nodes, display_name=final_name,
            created_by=username, icon=source_icon or "",
            scene_type=existing.get("scene_type") or "standard",
            pr_subscription_enabled=pr_sub,
            linked_repos=linked_repos, user_id=user.get("id") or 0,
            naming=existing.get("naming") or None)
    except Exception as e:
        err_upper = str(e).upper()
        if "UNIQUE" in err_upper or "DUPLICATE" in err_upper:
            raise HTTPException(status_code=409, detail={"code": 409, "message": f"场景 ID '{new_scene_id}' 已存在"})
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    log.info(f"Scene copied: src={scene_id} new={new_scene_id} repo={repo_key} "
             f"by={username} creator={is_creator}")
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit(
            "scene_copy", operator_id=user.get("id") or 0,
            detail={"scene_id": scene_id, "new_scene_id": new_scene_id, "repo_key": repo_key,
                    "operator": username, "is_creator": is_creator,
                    "redacted_field_count": len(redacted_fields),
                    "secret_field_count": sum(1 for f in custom_fields if f.get("is_secret")),
                    "dropped_engine_count": len(dropped_engines),
                    "cleared_skill_count": len(cleared_skills),
                    "cleared_plugin_count": len(cleared_plugins),
                    "dropped_linked_repo_count": len(dropped_linked_repos),
                    "pr_subscription_disabled": pr_disabled})
    except Exception as _audit_err:
        log.warning(f"Scene copy audit failed src={scene_id} new={new_scene_id}: {_audit_err}")
    return {
        "scene_id": new_scene_id,
        "db_id": db_id,
        "name": final_name,
        "is_creator": is_creator,
        "redacted_fields": redacted_fields,
        "cleared_skills": cleared_skills,
        "cleared_plugins": cleared_plugins,
        "dropped_engines": dropped_engines,
        "dropped_linked_repos": dropped_linked_repos,
        "pr_subscription_disabled": pr_disabled,
        "source_config_parse_error": source_parse_error,
        "advanced_options_copied": False,
        "advanced_options_not_copied": _ao_not_copied,
        "advanced_options_note": ("高级选项未随副本复制：请在副本的「高级选项」里重新配置"
                                  if _ao_not_copied else ""),
    }

def _scene_node_field(node, key: str, default=None):
    if isinstance(node, dict):
        return node.get(key, default)
    if node is None or isinstance(node, (str, int, float, bool, list)):
        return default
    return getattr(node, key, default)


def _sanitize_scene_engine_ids(nodes: list) -> list:
    cleaned = []
    try:
        for n in nodes:
            if not isinstance(n, dict):
                cleaned.append(n)
                continue
            eids = n.get("engine_runtime_ids") or []
            if not eids:
                cleaned.append(n)
                continue
            n = dict(n)
            n["engine_runtime_ids"] = _filter_existing_engine_ids(eids)
            cleaned.append(n)
        return cleaned
    except Exception as _se:
        log.warning(f"_sanitize_scene_engine_ids: 清洗失败（保持原样）: {_se}")
        return nodes


@router.put("/{scene_id}", operation_id="scenes_update", summary="Update scene", description="Updates a scene (repo/user scope directly; official immutable).",
            dependencies=[Depends(require_no_session_token)])
@audited
def update_scene(scene_id: str, body: UpdateSceneRequest, user: dict = Depends(require_org_member),
                 repo: str = "", request: Request = None):
    from src.domains.mgmt.pipeline_config import update_custom_scene, _query_scene_by_id
    from src.kernel.repo_key import to_repo_key

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    else:
        try:
            _repo = app_current_repo()
            if _repo:
                repo_key = _resolve_repo_key(f"{_repo.get('owner','')}/{_repo.get('name','')}")
        except Exception:
            pass

    _require_scene_repo_write(user, repo_key, "repo.scene.update")
    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在"})

    nodes_json = _scene_nodes_payload(body.nodes)
    _validate_scene_node_roles(nodes_json)
    _validate_scene_nodes(nodes_json)
    _validate_scene_node_artifacts(nodes_json)
    _scene_naming = _extract_scene_naming(body)
    if repo_key:
        _validate_scene_engine_ids(nodes_json, repo_key, user.get("username") or "",
                                   user.get("org_id") or "")
        _validate_scene_pool_capability(nodes_json, is_new=False)
    _orig_nodes_json = nodes_json
    nodes_json = _sanitize_scene_engine_ids(nodes_json)
    if repo_key and body.nodes:
        from src.domains.runtime.public import node_agent_role as _nar
        for _orig, _new in zip(_orig_nodes_json, nodes_json):
            if not isinstance(_orig, dict) or not isinstance(_new, dict):
                continue
            if not (_orig.get("engine_runtime_ids") or []):
                continue
            if _new.get("engine_runtime_ids") or []:
                continue
            _role = _nar(_orig)
            if _role == "sre":
                _msg = "SRE Agent 所选引擎均已不存在，请重新选择个人或仓库级机器"
            else:
                _msg = f"节点 {_role} 所选引擎均已不存在或无效，请重新选择引擎（不支持静默清空为广播）"
            raise HTTPException(status_code=400, detail={"code": 400, "message": _msg})
    _upgrade_scene_nodes_uid(nodes_json)

    _pr_sub_on = body.pr_subscription_enabled
    if _pr_sub_on is None:
        _pr_sub_on = bool(existing.get("pr_subscription_enabled", 0))
    if _pr_sub_on:
        _check_nodes = nodes_json if body.nodes else existing.get("nodes", [])
        qa_node = next((n for n in _check_nodes
                        if _scene_node_field(n, "tag", "") == "qa"
                        or _scene_node_field(n, "id", "") == "qa"), None)
        if qa_node:
            _qa_enabled = _scene_node_field(qa_node, "enabled", True)
            _qa_skill = _scene_node_field(qa_node, "skill", "")
            _qa_soul = _scene_node_field(qa_node, "soul", "")
        else:
            _qa_enabled = False
            _qa_skill = ""
            _qa_soul = ""
        if not _qa_enabled or not (str(_qa_skill or "").strip()
                                   or str(_qa_soul or "").strip()):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "开启 PR 订阅需要先配置 QA Agent 并启用技能或 Soul"})

    _update_nodes = nodes_json if body.nodes else existing.get("nodes", [])
    _linked_repos = None if body.linked_repos is None else _normalize_linked_repos(user, body.linked_repos)
    if repo_key and body.nodes:
        _operator_id = user.get("id") or 0
        _validate_scene_skill_scope(_update_nodes, repo_key, scene_id=scene_id,
                                    operator_id=_operator_id)
        _validate_scene_plugin_scope(_update_nodes, repo_key, user_id=user.get("id") or "")
        _persist_scene_skill_ids(_update_nodes, repo_key, scene_id,
                                 operator_id=_operator_id)
        _audit_scene_user_skill_bindings(_update_nodes, repo_key, scene_id, user, request)
    update_custom_scene(
        scene_id=scene_id, repo_key=repo_key, nodes=_update_nodes,
        name=body.name, description=body.description, icon=body.icon,
        pr_subscription_enabled=1 if _pr_sub_on else 0 if _pr_sub_on is not None else None,
        linked_repos=_linked_repos, user_id=user.get("id") or 0,
        naming=_scene_naming)

    log.info(f"Scene updated: id={scene_id} by user={user.get('id')}")
    if _linked_repos is not None:
        _audit_scene_linked_repos_set("update", scene_id, repo_key, _linked_repos, user, request)
    return {"message": "场景更新成功"}

@router.delete("/{scene_id}", operation_id="scenes_delete", summary="Delete scene", description="Deletes a custom scene (soft delete; official undeletable).")
@audited
def delete_scene(scene_id: str, user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.domains.mgmt.pipeline_config import delete_custom_scene, _query_scene_by_id
    from src.kernel.repo_key import to_repo_key

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    else:
        try:
            _repo = app_current_repo()
            if _repo:
                repo_key = _resolve_repo_key(f"{_repo.get('owner','')}/{_repo.get('name','')}")
        except Exception:
            pass

    _require_scene_repo_write(user, repo_key, "repo.scene.delete")

    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在"})

    delete_custom_scene(scene_id=scene_id, repo_key=repo_key)

    log.info(f"Scene deleted: id={scene_id} by user={user.get('id')}")
    return {"message": "场景已删除"}

def _collect_scene_skill_scope_violations(nodes: list, repo_key: str,
                                          expected_scope: str = "repo",
                                          username: str | None = None,
                                          user_id: str | int = "",
                                          cache: dict | None = None,
                                          scene_id: str = "") -> list:
    from src.api.scene_skill_scope import evaluate_scene_consistency
    agg = evaluate_scene_consistency(
        nodes, repo_key, expected_scope or "repo",
        scene_id=scene_id, operator_id=user_id, cache=cache)
    return list(agg.get("violations") or [])

_SCENE_SCOPE_VIOLATION_FIELDS = ("node_id", "node_tag", "skill",
                                "actual_scope", "expected_scope")

def _project_scene_scope_violation(v: dict) -> dict:
    return {k: v[k] for k in _SCENE_SCOPE_VIOLATION_FIELDS}


def _repair_scene_skill_scope_nodes(nodes: list, violations: list, mode: str,
                                    repo_display: str, user: dict):
    by_key: dict = {}
    for v in violations or []:
        for key in (v.get("node_id"), v.get("node_tag")):
            if key:
                by_key[str(key)] = v
    actions: list[dict] = []
    out: list = []
    for node in nodes or []:
        if not isinstance(node, dict):
            out.append(node)
            continue
        v = by_key.get(str(node.get("id") or "")) or by_key.get(str(node.get("tag") or ""))
        if not v:
            out.append(node)
            continue
        node_key = v.get("node_tag") or v.get("node_id") or ""
        skill = str(v.get("skill") or node.get("skill") or "").strip()
        if v.get("root_cause") not in ("", "scope_mismatch"):
            actions.append({"node": node_key, "skill": skill, "action": "skipped",
                            "reason": f"根因 {v.get('root_cause') or '-'} 非 scope 冲突，不自动修复"})
            out.append(node)
            continue
        if mode == "copy" and int(v.get("skill_id") or 0):
            try:
                from src.domains.mgmt.routes.skills import (
                    CopySkillToRepoRequest, copy_skill_to_repo)
                res = copy_skill_to_repo(
                    int(v["skill_id"]), CopySkillToRepoRequest(repo=repo_display), user)
                actions.append({"node": node_key, "skill": skill, "action": "copied",
                                "target_skill_id": res.get("skill_id") or 0})
                out.append(node)
                continue
            except Exception as e:
                actions.append({"node": node_key, "skill": skill,
                                "action": "copy_failed", "error": str(e)[:200]})
                out.append(node)
                continue
        repaired = dict(node)
        repaired["skill"] = ""
        repaired["skill_id"] = 0
        if skill:
            repaired["skill_pending"] = skill
        out.append(repaired)
        actions.append({"node": node_key, "skill": skill, "action": "unbound"})
    return out, actions

def _project_scene_plugin_violation(v: dict) -> dict:
    fields = ("node_id", "node_tag", "plugin", "actual_scope", "expected_scope")
    return {k: v[k] for k in fields}


def _collect_scene_plugin_scope_violations(nodes: list, repo_key: str,
                                           expected_scope: str = "repo",
                                           user_id: str | int = "") -> list:
    from src.api.scene_plugin_scope import evaluate, sync_plugin_pending
    violations = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        for entry in (node.get("plugins") or []):
            result = evaluate(entry, repo_key, expected_scope or "repo",
                              node=node, user_id=user_id)
            sync_plugin_pending(node, result)
            if result["ok"]:
                continue
            violations.append({
                "node_id": node.get("id") or node.get("tag") or "",
                "node_tag": node.get("tag") or node.get("id") or "",
                "plugin": result.get("plugin") or "",
                "actual_scope": result.get("actual_scope") or "",
                "expected_scope": result.get("expected_scope") or expected_scope,
                "owner_id": result.get("owner_id") or "",
                "reason": result.get("reason") or "",
                "source": result.get("source") or "",
            })
    return violations


def _validate_scene_plugin_scope(nodes: list, repo_key: str,
                                 expected_scope: str = "repo",
                                 user_id: str | int = "") -> None:
    violations = _collect_scene_plugin_scope_violations(
        nodes, repo_key, expected_scope=expected_scope, user_id=user_id)
    if not violations:
        return
    _msgs = [f"节点 {v['node_tag']} 引用插件 '{v['plugin']}' scope 不匹配："
             f"插件 scope={v['actual_scope'] or '-'}，场景 scope="
             f"{v['expected_scope'] or 'repo'}（{v['reason']}）"
             for v in violations]
    _first = violations[0]
    raise HTTPException(status_code=400, detail={
        "code": 400,
        "message": "；".join(_msgs),
        "plugin": _first["plugin"],
        "actual_scope": _first["actual_scope"],
        "expected_scope": _first["expected_scope"],
        "plugin_scope": _first["actual_scope"],
        "scene_scope": _first["expected_scope"],
        "violations": [_project_scene_plugin_violation(v) for v in violations],
    })

def _strip_personal_skills(nodes: list, repo_key: str,
                           scene_id: str = "") -> list:
    if not nodes:
        return []
    from src.api.scene_skill_scope import evaluate
    stripped = []
    cache: dict = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        _probe = dict(node)
        _probe["enabled"] = True
        _label = node.get("id") or node.get("tag") or "-"
        result = None
        try:
            result = evaluate(_probe, repo_key, "repo",
                              scene_id=scene_id, cache=cache, on_error="deny")
        except Exception as e:
            log.warning(f"_strip_personal_skills: evaluate failed, fail-closed as user "
                        f"(scene={scene_id or '-'} node={_label}): {e}")
        _db_error = result is None or result.get("source") == "db_error"
        if not _db_error and (result.get("actual_scope") or "") != "user":
            continue
        if _db_error:
            log.warning(f"_strip_personal_skills: scope probe failed, strip node as "
                        f"personal fail-closed (scene={scene_id or '-'} node={_label})")
        _orig = node.get("skill") or (result or {}).get("skill") or ""
        _tag = (node.get("id") or node.get("tag") or "").strip()
        node["skill_pending"] = _orig
        node["skill"] = ""
        node["skill_id"] = 0
        if "skill_display_name" in node:
            node["skill_display_name"] = ""
        stripped.append({"node_id": _tag, "skill": _orig,
                         "owner": (result or {}).get("owner_id") or ""})
    return stripped


def _strip_personal_plugins(nodes: list, repo_key: str, scene_id: str = "",
                           user_id: str | int = "") -> list:
    if not nodes:
        return []
    from src.api.scene_plugin_scope import evaluate
    stripped = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kept, pending, removed = [], [], []
        _probe = dict(node)
        _probe["enabled"] = True
        for entry in (node.get("plugins") or []):
            result = evaluate(entry, repo_key, "repo", node=_probe, user_id=user_id)
            _name = result.get("plugin") or ""
            if result.get("actual_scope") == "user" or result.get("source") == "db_error":
                removed.append({"plugin": _name,
                                "owner": result.get("owner_id") or ""})
                if _name:
                    pending.append(_name)
            else:
                kept.append(entry)
        if not removed:
            continue
        node["plugins"] = kept
        if pending:
            _existing_pending = [str(x).strip() for x in (node.get("plugin_pending") or [])
                                 if str(x).strip()]
            for _name in pending:
                if _name not in _existing_pending:
                    _existing_pending.append(_name)
            node["plugin_pending"] = _existing_pending
        node.pop("plugin_user_confirmed", None)
        stripped.extend([{"node_id": node.get("id") or node.get("tag") or "",
                          **r} for r in removed])
        log.info(f"_strip_personal_plugins: scene={scene_id or '-'} "
                 f"node={node.get('id') or node.get('tag') or '-'} "
                 f"stripped={[r['plugin'] for r in removed]}")
    return stripped


def _rebase_scene_skill_ids(nodes: list, repo_key: str, scene_id: str = "") -> int:
    if not nodes:
        return 0
    from src.domains.mgmt.user.db import get_skill_by_id
    cleared = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        try:
            _sid = int(node.get("skill_id") or 0)
        except (TypeError, ValueError):
            _sid = 0
        if not _sid:
            if "skill_id" in node:
                node.pop("skill_id", None)
            continue
        try:
            row = get_skill_by_id(_sid)
        except Exception as e:
            log.warning(f"_rebase_scene_skill_ids: read skill failed (id={_sid}): {e}")
            continue
        _scope = str((row or {}).get("scope") or "")
        _owner = str((row or {}).get("owner_id") or "")
        if not row or (_scope == "repo" and repo_key and _owner != repo_key):
            node.pop("skill_id", None)
            cleared += 1
            log.info(f"_rebase_scene_skill_ids: dropped non-portable skill_id={_sid} "
                     f"(scope={_scope or '-'} owner={_owner or '-'} target={repo_key} "
                     f"scene={scene_id or '-'} node={node.get('id') or node.get('tag') or '-'})")
    return cleared



def _audit_scene_user_skill_bindings(nodes, repo_key, scene_id, user, request=None):
    from src.domains.mgmt.user.db import get_skill_by_id
    from src.domains.mgmt.auth import audit as auth_audit
    for node in nodes or []:
        if not isinstance(node, dict) or node.get("enabled") is False:
            continue
        try:
            sid = int(node.get("skill_id") or 0)
        except (TypeError, ValueError):
            continue
        if not sid:
            continue
        try:
            row = get_skill_by_id(sid)
        except Exception as e:
            log.warning(f"scene-skill-user-binding audit: read skill failed (id={sid}): {e}")
            continue
        if not row or str(row.get("scope") or "") != "user":
            continue
        auth_audit.log_audit(
            "scene_skill_user_binding", operator_id=user.get("id") or 0,
            ip=(request.client.host if request and request.client else ""),
            detail={"scene_id": scene_id, "repo_key": repo_key,
                    "node_id": node.get("id") or node.get("tag") or "",
                    "node_tag": node.get("tag") or "",
                    "skill": str(node.get("skill") or ""),
                    "skill_id": sid,
                    "owner": row.get("created_by") or 0,
                    "operator": user.get("username") or ""})


def _persist_scene_skill_ids(nodes: list, repo_key: str, scene_id: str = "",
                             operator_id="") -> int:
    if not repo_key or not nodes:
        return 0
    from src.api.scene_skill_scope import evaluate
    _cache: dict = {}
    changed = 0
    for node in nodes:
        if not isinstance(node, dict) or node.get("enabled") is False:
            continue
        _name = str(node.get("skill") or "").strip()
        if not _name:
            continue
        try:
            result = evaluate(node, repo_key, "repo", scene_id=scene_id,
                              operator_id=operator_id, cache=_cache)
        except Exception as e:
            log.warning(f"_persist_scene_skill_ids: evaluate failed "
                        f"(scene={scene_id or '-'} node={node.get('id') or node.get('tag') or '-'}): {e}")
            continue
        if not result.get("ok"):
            continue
        _sid = int(result.get("skill_id") or 0)
        if not _sid:
            if int(node.get("skill_id") or 0):
                node.pop("skill_id", None)
                changed += 1
            continue
        _canonical = result.get("skill") or _name
        if int(node.get("skill_id") or 0) != _sid or node.get("skill") != _canonical:
            node["skill_id"] = _sid
            node["skill"] = _canonical
            changed += 1
        if node.pop("skill_pending", None) is not None:
            changed += 1
    return changed


def _scene_scope_save_degrade() -> bool:
    _val = (os.environ.get("GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH") or "").strip().lower()
    return _val in ("warn", "allow", "degrade")


def _validate_scene_skill_scope(nodes: list, repo_key: str,
                                expected_scope: str = "repo",
                                *, scene_id: str = "", operator_id=""):
    from src.api.scene_skill_scope import (
        evaluate_scene_consistency, format_rebind_hint)
    agg = evaluate_scene_consistency(
        nodes, repo_key, expected_scope or "repo",
        scene_id=scene_id, operator_id=operator_id)
    if agg["ok"]:
        return
    violations = agg["violations"]
    if _scene_scope_save_degrade():
        log.warning(
            f"scene_skill_scope: save degraded to warning (root_cause="
            f"{agg['root_cause']}) repo={repo_key} scene={scene_id or '-'} "
            f"violations={len(violations)}: {agg['message']}")
        return
    _msgs = []
    _rebind = []
    for v in violations:
        _cand = list(v.get("rebind_candidates") or [])
        _m = (f"节点 {v['node_tag']} 引用技能 '{v['skill']}' scope 不匹配："
              f"技能 scope={v['actual_scope'] or '-'}，场景 scope={v['expected_scope'] or 'repo'}，"
              f"repo 级场景不可按名引用 owner 对当前操作者/仓库属主不可用的 user 级技能")
        _m += f"；{format_rebind_hint(_cand)}"
        _msgs.append(_m)
        _rebind.append({
            "node_id": v.get("node_id") or "",
            "node_tag": v.get("node_tag") or "",
            "skill": v.get("skill") or "",
            "skill_scope": v.get("actual_scope") or "",
            "scene_scope": v.get("expected_scope") or "repo",
            "rebind_candidates": _cand,
        })
    _first = violations[0]
    raise HTTPException(status_code=400, detail={
        "code": 400,
        "message": "；".join(_msgs),
        "root_cause": agg["root_cause"],
        "repair_paths": agg["repair_paths"],
        "skill": _first["skill"],
        "actual_scope": _first["actual_scope"],
        "expected_scope": _first["expected_scope"],
        "skill_scope": _first["actual_scope"],
        "scene_scope": _first["expected_scope"],
        "rebind_candidates": _rebind[0]["rebind_candidates"],
        "rebinds": _rebind,
        "violations": [_project_scene_scope_violation(v) for v in violations],
    })

@router.post("/apply/{owner}/{repo}", operation_id="scenes_apply", summary="Apply scene to repository", description="Applies a scene to a repository.")
@audited
def apply_scene(owner: str, repo: str, body: ApplySceneRequest,
                      user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.pipeline_config import get_pipeline_config, _query_scene_by_id
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    from src.api.session_store import upsert_agent_session
    from src.domains.runtime.public import node_agent_role

    repo_key = _resolve_repo_key(f"{owner}/{repo}")
    _require_scene_repo_write(user, repo_key, "repo.scene.update")
    cfg = get_pipeline_config(body.scene_id, repo_key=repo_key)
    if not cfg:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{body.scene_id}' 不存在"})

    if cfg.get("fallback"):
        from src.domains.mgmt.pipeline_config import get_scenes
        try:
            _valid = [s.get("id", "") for s in get_scenes(repo_key=repo_key)]
        except Exception:
            _valid = []
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": (f"场景 '{body.scene_id}' 不存在（未做静默回退：传市场数字 id 或错名"
                        f"不会被当成 default 应用）"),
            "scene_ids": _valid,
        })

    nodes = cfg.get("nodes", [])

    nodes = [dict(n) for n in (cfg.get("nodes") or []) if isinstance(n, dict)]

    if not nodes:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景无 Agent 节点配置"})

    _validate_scene_skill_scope(nodes, repo_key, scene_id=body.scene_id,
                                operator_id=user.get("id") or 0)
    _validate_scene_plugin_scope(nodes, repo_key, user_id=user.get("id") or "")
    if _persist_scene_skill_ids(nodes, repo_key, body.scene_id,
                                operator_id=user.get("id") or 0):
        try:
            from src.domains.mgmt.pipeline_config import update_custom_scene
            update_custom_scene(body.scene_id, repo_key, nodes=nodes)
        except Exception as _pe:
            log.warning(f"apply_scene: persist skill_id failed (scene={body.scene_id}): {_pe}")

    updated = 0
    node_receipts = []
    skipped_receipts = []
    with db_lock:
        c = db.cursor()
        _pending = []
        for node in nodes:
            agent_type = node_agent_role(node)
            skill = node.get("skill", "")
            if not agent_type or not skill:
                continue
            if node.get("enabled") is False:
                continue
            declared_ids = list(node.get("engine_runtime_ids") or [])
            receipt = {
                "agent_type": agent_type,
                "skill": skill,
                "status": "failed",
                "effective_runtime_id": 0,
                "declared_runtime_ids": declared_ids,
                "reason": "",
            }
            try:
                runtime_id = 0
                if declared_ids:
                    _declared_state = ""
                    for eid in declared_ids:
                        try:
                            _row = _rt_scenes.runtime_status_healthy(eid)
                            if _row and _row[0] == "online" and _row[1] == 1:
                                runtime_id = eid
                                break
                            if _row and not _declared_state:
                                _declared_state = f"engine {eid} {_row[0]} healthy={_row[1]}"
                        except Exception:
                            pass
                    if not runtime_id:
                        _cur_rid = 0
                        try:
                            _rid = _rt_scenes.devops_session_runtime_id(repo_key, agent_type)
                            if _rid:
                                _cur_rid = int(_rid)
                        except Exception:
                            _cur_rid = 0
                        _reason = _declared_state or f"declared engines {declared_ids} unavailable"
                        receipt.update({
                            "status": "skipped",
                            "effective_runtime_id": _cur_rid,
                            "reason": (f"{_reason}, keep runtime "
                                       f"{_cur_rid if _cur_rid else 'none (no effective engine)'}"),
                        })
                        node_receipts.append(receipt)
                        skipped_receipts.append(receipt)
                        continue
                else:
                    try:
                        _rid = _rt_scenes.devops_session_runtime_id(repo_key, agent_type)
                        runtime_id = int(_rid) if _rid else 0
                    except Exception:
                        runtime_id = 0
                    if not runtime_id:
                        from src.domains.runtime.public import resolve_default_engine
                        runtime_id = resolve_default_engine(repo_key, agent_type) or 0
                receipt.update({
                    "status": "applied",
                    "effective_runtime_id": runtime_id,
                    "reason": (f"engine {runtime_id} applied" if runtime_id
                               else "applied (broadcast/default engine)"),
                })
                _pending.append((receipt, agent_type, skill, runtime_id,
                                int(node.get("skill_id") or 0)))
            except Exception as e:
                log.warning(f"Scene apply: resolve failed for {agent_type}: {e}")
                receipt.update({"status": "failed", "reason": str(e)})
            node_receipts.append(receipt)

        if body.strict and skipped_receipts:
            _skip_desc = "; ".join(
                f"{r['agent_type']}: {r['reason']}" for r in skipped_receipts)
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": (f"场景 '{cfg.get('name', body.scene_id)}' 应用被拒绝（strict 模式，"
                            f"{len(skipped_receipts)} 个节点声明引擎不健康）：{_skip_desc}"),
                "nodes": node_receipts,
            })

        from src.domains.mgmt.user.db import resolve_skill_dispatch
        for receipt, agent_type, skill, runtime_id, node_skill_id in _pending:
            try:
                _res = resolve_skill_dispatch(
                    skill, node_skill_id, repo_key=repo_key,
                    scene_id=body.scene_id, node_tag=agent_type,
                    agent_type=agent_type, allow_user=False)
                skill_id = int(_res.get("skill_id") or 0)
                _skill_name = _res.get("skill_name") or skill
                upsert_agent_session(
                    repo_key=repo_key, agent_type=agent_type,
                    runtime_id=runtime_id, skill=_skill_name, skill_id=skill_id,
                    status="idle",
                    enable=None, subscribe_events=None,
                )
                updated += 1
            except Exception as e:
                log.warning(f"Scene apply: failed for {agent_type}: {e}")
                receipt.update({"status": "failed", "reason": str(e)})
        db.commit()

    applied_cnt = sum(1 for r in node_receipts if r["status"] == "applied")
    skipped_cnt = sum(1 for r in node_receipts if r["status"] == "skipped")
    failed_cnt = sum(1 for r in node_receipts if r["status"] == "failed")

    log.info(f"Scene applied: scene={body.scene_id}, repo={repo_key}, updated={updated} agents")

    try:
        credential_required = _collect_plugin_credential_requirements(
            nodes, user.get("id", 0), repo_key=repo_key)
    except Exception as _e:
        log.warning(f"apply_scene: collect plugin credential requirements failed: {_e}")
        credential_required = []
    try:
        missing_plugins = _collect_missing_plugins(nodes)
    except Exception as _e:
        log.warning(f"apply_scene: collect missing plugins failed: {_e}")
        missing_plugins = []

    return {
        "message": f"场景 '{cfg.get('name', body.scene_id)}' 已应用",
        "updated": updated,
        "nodes": node_receipts,
        "applied": applied_cnt,
        "skipped": skipped_cnt,
        "failed": failed_cnt,
        "credential_required": credential_required,
        "missing_plugins": missing_plugins,
    }

def app_current_repo():
    return None

def _merge_preset_custom_fields(scene_id: str, repo_key: str, preset_json: str = "[]") -> None:
    import json as _j
    from src.kernel.session_manager import db, db_lock
    from src.kernel.scene_custom_env import normalize_custom_field

    try:
        preset_decls = _j.loads(preset_json) if preset_json else []
    except Exception:
        preset_decls = []
    if not preset_decls:
        return

    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT advanced_options FROM devops_pipeline_scene "
            "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
            (scene_id, repo_key))
        row = c.fetchone()
    opts = _j.loads(row[0]) if (row and row[0]) else {}

    existing = {(f.get("name") or "").strip() for f in (opts.get("custom_fields", []) or [])}
    _normalized_presets = []
    appended = 0
    for _p in preset_decls:
        _pf = normalize_custom_field(_p)
        _pf["preset"] = True
        _pf["value"] = _pf.get("default_value", "")
        _normalized_presets.append(_pf)
        if not _pf.get("name") or _pf["name"] in existing:
            continue
        opts.setdefault("custom_fields", []).append(_pf)
        existing.add(_pf["name"])
        appended += 1
    opts["preset_custom_fields"] = preset_decls

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE devops_pipeline_scene SET advanced_options=?, updated_at=? "
            "WHERE scene_id=? AND repo_key=? AND is_active=1",
            (_j.dumps(opts, ensure_ascii=False), now, scene_id, repo_key))
        db.commit()
    try:
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        invalidate_scene_cache(scene_id, repo_key)
    except Exception as _e:
        log.warning(f"merge_preset_custom_fields: invalidate_scene_cache failed: {_e}")
    if appended:
        log.info(f"merge_preset_custom_fields: scene={scene_id} repo={repo_key} appended={appended}")

class SceneNodeSkillBody(BaseModel):
    skill_id: int
    skill: str = ""
    strict: bool = False


@router.patch("/{scene_id}/nodes/{node_id}/skill", operation_id="scenes_node_skill_set",
              summary="Set one scene node's skill",
              description=("Replaces the skill bound to a single node and leaves every other node untouched. "
                           "Validates the skill exists/is active, that a repo-scoped scene does not reference a "
                           "user-scoped skill, then reads the scene back and returns the node. Use this instead of "
                           "re-submitting the whole scene for a one-skill change."))
@audited
def set_scene_node_skill(scene_id: str, node_id: str, body: SceneNodeSkillBody,
                         user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.domains.mgmt.pipeline_config import (
        update_custom_scene, _query_scene_by_id, invalidate_scene_cache, _query_scenes_from_db,
    )

    repo_arg = (repo or "").strip()
    if not repo_arg:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库（repo=owner/name）"})
    repo_key = _resolve_repo_key(repo_arg)
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.scene.update")
    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": (f"仓库 {repo_arg} 下没有场景 '{scene_id}'：节点技能只能改在仓库级场景副本上"
                        f"（先应用市场场景生成 custom-xxxxxxxx）。"),
            "scene_ids": [s.get("id", "") for s in (_query_scenes_from_db(repo_key=repo_key) or [])][:10],
        })

    nodes = [dict(n) for n in (existing.get("nodes") or []) if isinstance(n, dict)]
    target = (node_id or "").strip()
    idx = next((i for i, n in enumerate(nodes)
                if target and target in (str(n.get("id") or ""), str(n.get("tag") or ""))), None)
    if idx is None:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": f"场景 '{scene_id}' 没有节点 '{node_id}'",
            "node_ids": [str(n.get("id") or n.get("tag") or "") for n in nodes],
        })

    rows = _rt_scenes.skills_by_ids([body.skill_id])
    if not rows:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": f"技能 id={body.skill_id} 不存在或已停用",
        })
    row = rows[0]
    skill_name = (row[1] or "").strip()
    if body.skill and body.skill.strip() and body.skill.strip() != skill_name:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"skill_id={body.skill_id} 对应技能名是 '{skill_name}'，与传入 '{body.skill.strip()}' 不一致——只传 skill_id 即可",
        })

    before = {k: nodes[idx].get(k) for k in ("id", "tag", "skill", "skill_id")}
    nodes[idx]["skill"] = skill_name
    nodes[idx]["skill_id"] = int(body.skill_id)

    _validate_scene_node_roles(nodes)
    _validate_scene_nodes(nodes)
    try:
        _validate_scene_engine_ids(nodes, repo_key, user.get("username") or "",
                                   user.get("org_id") or "")
    except HTTPException:
        raise
    _validate_scene_skill_scope(nodes, repo_key, scene_id=scene_id,
                                operator_id=user.get("id") or 0)

    update_custom_scene(scene_id=scene_id, repo_key=repo_key, nodes=nodes)
    try:
        invalidate_scene_cache()
    except Exception as _e:
        log.warning(f"set_scene_node_skill: invalidate_scene_cache failed: {_e}")

    after = _query_scene_by_id(scene_id, repo_key=repo_key) or {}
    after_nodes = [n for n in (after.get("nodes") or []) if isinstance(n, dict)]
    node_after = next((n for n in after_nodes
                       if target in (str(n.get("id") or ""), str(n.get("tag") or ""))), None)
    log.info(f"scene node skill set: scene={scene_id} repo={repo_key} node={target} "
             f"{before.get('skill_id')}->{body.skill_id} by={user.get('username')}")
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("scene_node_skill_set", operator_id=user.get("id") or 0,
            detail={"scene_id": scene_id, "repo_key": repo_key, "node": target,
                    "before_skill_id": before.get("skill_id"),
                    "after_skill_id": int(body.skill_id)})
    except Exception as _ae:
        log.warning(f"scene_node_skill_set audit failed (write kept): {_ae}")
    return {
        "message": f"节点 {before.get('id') or target} 的技能已切换为 '{skill_name}'（id={body.skill_id}）",
        "scene_id": scene_id,
        "node": node_after or {"id": target, "skill": skill_name, "skill_id": int(body.skill_id)},
        "before": before,
        "nodes": after_nodes,
    }


class SceneNodePluginsBody(BaseModel):
    plugins: list = []
    confirmed: list = []


@router.patch("/{scene_id}/nodes/{node_id}/plugins", operation_id="scenes_node_plugins_set",
              summary="Set one scene node's plugins",
              description=("Issue #5461: replaces the plugin list bound to a single node and leaves "
                           "every other node untouched. Unknown plugins degrade to plugin_pending "
                           "(never block save); a repo-scoped scene cannot reference a user-scope "
                           "plugin unless explicitly confirmed. Reads the scene back and writes a "
                           "`scene_node_plugins_set` audit entry."))
@audited
def set_scene_node_plugins(scene_id: str, node_id: str, body: SceneNodePluginsBody,
                           user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.domains.mgmt.pipeline_config import (
        update_custom_scene, _query_scene_by_id, invalidate_scene_cache,
        _query_scenes_from_db,
    )
    from src.domains.mgmt.plugins.resolver import normalize_plugin_names

    repo_arg = (repo or "").strip()
    if not repo_arg:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "需要选择仓库（repo=owner/name）"})
    repo_key = _resolve_repo_key(repo_arg)
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.scene.update")
    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": (f"仓库 {repo_arg} 下没有场景 '{scene_id}'：节点插件只能改在仓库级"
                        f"场景副本上（先应用市场场景生成 custom-xxxxxxxx）。"),
            "scene_ids": [s.get("id", "") for s in
                          (_query_scenes_from_db(repo_key=repo_key) or [])][:10],
        })

    nodes = [dict(n) for n in (existing.get("nodes") or []) if isinstance(n, dict)]
    target = (node_id or "").strip()
    idx = next((i for i, n in enumerate(nodes)
                if target and target in (str(n.get("id") or ""),
                                         str(n.get("tag") or ""))), None)
    if idx is None:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": f"场景 '{scene_id}' 没有节点 '{node_id}'",
            "node_ids": [str(n.get("id") or n.get("tag") or "") for n in nodes],
        })

    plugins = normalize_plugin_names(body.plugins or [])
    confirmed = normalize_plugin_names(body.confirmed or [])
    before = {"id": nodes[idx].get("id"), "tag": nodes[idx].get("tag"),
              "plugins": list(nodes[idx].get("plugins") or []),
              "plugin_pending": list(nodes[idx].get("plugin_pending") or [])}
    nodes[idx]["plugins"] = plugins
    _new_plugin_names = set(plugins)
    _kept_pending = [str(x).strip() for x in (nodes[idx].get("plugin_pending") or [])
                     if str(x).strip() in _new_plugin_names]
    if _kept_pending:
        nodes[idx]["plugin_pending"] = _kept_pending
    else:
        nodes[idx].pop("plugin_pending", None)
    if confirmed:
        nodes[idx]["plugin_user_confirmed"] = confirmed
    else:
        nodes[idx].pop("plugin_user_confirmed", None)

    _validate_scene_plugin_scope(nodes, repo_key, user_id=user.get("id") or "")

    update_custom_scene(scene_id=scene_id, repo_key=repo_key, nodes=nodes)
    try:
        invalidate_scene_cache()
    except Exception as _e:
        log.warning(f"set_scene_node_plugins: invalidate_scene_cache failed: {_e}")

    after = _query_scene_by_id(scene_id, repo_key=repo_key) or {}
    after_nodes = [n for n in (after.get("nodes") or []) if isinstance(n, dict)]
    node_after = next((n for n in after_nodes
                       if target in (str(n.get("id") or ""),
                                     str(n.get("tag") or ""))), None)
    pending = list((node_after or {}).get("plugin_pending") or [])
    declared_not_loaded = None
    declared_not_loaded_error = ""
    try:
        from src.domains.runtime.engine.plugin_state import declared_not_loaded_plugins
        _role = ((node_after or {}).get("tag") or (node_after or {}).get("id")
                 or target)
        declared_not_loaded = declared_not_loaded_plugins(
            scene_id, _role, repo_key=repo_key, user_id=user.get("id") or "")
    except Exception as _dnl:
        declared_not_loaded_error = str(_dnl)
        log.warning(f"scene_node_plugins_set declared-not-loaded resolve failed: {_dnl}")
    log.info(f"scene node plugins set: scene={scene_id} repo={repo_key} node={target} "
             f"{before.get('plugins')}->{plugins} by={user.get('username')}")
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit(
            "scene_node_plugins_set", operator_id=user.get("id") or 0,
            detail={"scene_id": scene_id, "repo_key": repo_key, "node": target,
                    "before_plugins": before.get("plugins"),
                    "after_plugins": plugins,
                    "plugin_pending": pending,
                    "plugin_declared_not_loaded": declared_not_loaded,
                    "operator": user.get("username") or ""})
    except Exception as _ae:
        log.warning(f"scene_node_plugins_set audit failed (write kept): {_ae}")
    return {
        "message": f"节点 {before.get('id') or target} 的插件已更新（{len(plugins)} 个）",
        "scene_id": scene_id,
        "node": node_after or {"id": target, "plugins": plugins,
                               "plugin_pending": pending},
        "before": before,
        "plugins": plugins,
        "plugin_pending": pending,
        "plugin_declared_not_loaded": declared_not_loaded,
        "plugin_declared_not_loaded_error": declared_not_loaded_error,
        "nodes": after_nodes,
    }


class AdvancedOptionsRequest(BaseModel):
    work_branch: str = "main"
    custom_fields: list = []
    linked_repos: list = []
    a2a_tail_template: str | None = None
    evaluation_type: str | None = None


def _normalize_handoff_declaration(name: str, value, allowed: frozenset[str],
                                   keep: str = "") -> str:
    if value is None:
        return keep
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized and normalized not in allowed:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"{name} 非法，可选值: {'/'.join(sorted(allowed))}（留空表示未声明）"})
    return normalized


def _validate_linked_repo_access(user: dict, linked_repos: list) -> None:
    uid = str((user or {}).get("id") or (user or {}).get("user_id") or "").strip()
    if not uid or uid == "0" or not linked_repos:
        return
    from src.domains.mgmt.routes.repos import operable_repo_keys
    from src.kernel.repo_key import repo_key_candidates, to_repo_key

    allowed = operable_repo_keys(user)
    for lr in linked_repos:
        rk = (lr.get("repo_key") or "").strip() if isinstance(lr, dict) else ""
        if not rk:
            continue
        if ":" in rk:
            candidates = {to_repo_key(rk)}
        else:
            candidates = set(repo_key_candidates(rk))
        if not (candidates & allowed):
            raise HTTPException(
                status_code=403,
                detail={"code": 403, "message": f"关联仓库 {rk} 无操作权限，无法关联"})


def _audit_scene_linked_repos_set(action: str, scene_id: str, repo_key: str,
                                  linked_repos: "list | None", user: dict,
                                  request=None) -> None:
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        _linked = list(linked_repos or [])
        auth_audit.log_audit(
            "scene_linked_repos_set", operator_id=user.get("id") or 0,
            ip=(request.client.host if request and request.client else ""),
            detail={"scene_id": scene_id, "repo_key": repo_key, "action": action,
                    "linked_repo_count": len(_linked),
                    "linked_repo_keys": [str(lr.get("repo_key") or "")
                                         for lr in _linked if isinstance(lr, dict)]})
    except Exception as _ae:
        log.warning(f"scene_linked_repos_set audit failed (write kept): {_ae}")


def _normalize_linked_repos(user: dict, linked_repos: list | None) -> list:
    out = []
    for lr in (linked_repos or []):
        if not isinstance(lr, dict):
            continue
        _rk = (lr.get("repo_key") or "").strip()
        _br = (lr.get("branch") or "").strip()
        if _rk:
            out.append({"repo_key": _rk, "branch": _br or _DEFAULT_WORK_BRANCH})
    if len(out) > _MAX_LINKED_REPOS:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"关联仓库数量不能超过 {_MAX_LINKED_REPOS} 个"})
    _validate_linked_repo_access(user, out)
    return out


@router.get("/{scene_id}/advanced-options", operation_id="scenes_advanced_options_get", summary="Get scene advanced options", description="Reads scene advanced options (work branch + custom key:value).")
def get_advanced_options(scene_id: str, user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    import json as _json

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})

    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT advanced_options FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                (scene_id, repo_key))
            row = c.fetchone()
    except Exception:
        row = None

    if row and row[0]:
        try:
            opts = _json.loads(row[0])
        except Exception:
            opts = {}
        from src.kernel.scene_custom_env import normalize_custom_field
        _fields = []
        for f in (opts.get("custom_fields", []) or []):
            _nf = normalize_custom_field(f)
            if not _nf.get("name"):
                continue
            _is_sec = bool(_nf.get("is_secret"))
            _fields.append({
                "name": _nf["name"],
                "value": "" if _is_sec else _nf.get("value", ""),
                "is_secret": _is_sec,
                "has_value": bool(_nf.get("value")),
                "scope": _nf.get("scope", ["all"]),
                "preset": _nf.get("preset", False),
                "description": _nf.get("description", ""),
                "bind_repo": _nf.get("bind_repo", ""),
            })
        return {
            "work_branch": opts.get("work_branch", "main") or "main",
            "custom_fields": _fields,
            "linked_repos": opts.get("linked_repos", []) or [],
            "a2a_tail_template": opts.get("a2a_tail_template", "") or "",
            "evaluation_type": opts.get("evaluation_type", "") or "",
        }
    _linked_repos = []
    try:
        from src.domains.mgmt.pipeline_config import _query_scene_by_id
        _scene = _query_scene_by_id(scene_id, repo_key=repo_key)
        if _scene:
            _linked_repos = _scene.get("linked_repos") or []
    except Exception:
        pass
    return {"work_branch": "main", "custom_fields": [], "linked_repos": _linked_repos,
            "a2a_tail_template": "", "evaluation_type": ""}

class SceneAdvancedOptionsRevealBody(BaseModel):
    name: str = ""
    password: str = ""

@router.post("/{scene_id}/advanced-options/reveal", operation_id="scenes_advanced_options_reveal", summary="Reveal a scene custom-field secret once", description="Returns the plaintext value of one is_secret custom field once, after the user re-enters their Grape password. The response carries Cache-Control: no-store and a successful reveal is written to the audit log (scene/repo/field only, never the secret). Repeated reveals within a short window are rate-limited (429).")
@audited
def reveal_advanced_options_secret(scene_id: str, body: SceneAdvancedOptionsRevealBody,
                                   user: dict = Depends(require_no_session_token),
                                   repo: str = "", request: Request = None, response: Response = None):
    from src.kernel.session_manager import db, db_lock
    from src.kernel.scene_custom_env import normalize_custom_field
    from src.domains.mgmt.routes.settings import (
        _count_reveals_in_window, _record_reveal, _REVEAL_MAX_PER_WINDOW)
    import json as _json

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.scene.reveal")

    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "变量名不能为空"})

    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
    from src.domains.mgmt.auth.password import verify_password
    account = get_grape_account_by_id(user["id"]) or {}
    password_hash = account.get("password_hash") or ""
    if not password_hash:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "请先设置 Grape 密码后再取回明文", "need_set_password": True})
    if not verify_password(body.password or "", password_hash):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "当前密码错误"})

    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT advanced_options FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                (scene_id, repo_key))
            row = c.fetchone()
    except Exception:
        row = None
    if not row or not row[0]:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在"})
    try:
        opts = _json.loads(row[0]) or {}
    except Exception:
        opts = {}

    target = None
    for f in (opts.get("custom_fields", []) or []):
        _nf = normalize_custom_field(f) if isinstance(f, dict) else {}
        if _nf.get("name") == name:
            target = _nf
            break
    if not target:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"配置项 '{name}' 不存在"})
    if not target.get("is_secret"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "非密钥字段无需按需取回"})
    value = target.get("value") or ""
    if not value:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "该配置项未配置值"})

    if _count_reveals_in_window(user["id"]) >= _REVEAL_MAX_PER_WINDOW:
        ip = request.client.host if request and request.client else ""
        log.warning(f"scene secret reveal high-frequency: user={user['id']} scene={scene_id} "
                    f"repo={repo_key} field={name} ip={ip}")
        raise HTTPException(status_code=429, detail={
            "code": 429, "message": "明文取回过于频繁，请稍后再试"})

    ip = request.client.host if request and request.client else ""
    from src.domains.mgmt.auth import audit as auth_audit
    auth_audit.log_audit("scene_secret_reveal", user_id=user["id"], ip=ip,
                         detail={"scene_id": scene_id, "repo_key": repo_key, "name": name})
    _record_reveal(user["id"], "scene_advanced_options", name, ip)

    if response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return {"name": name, "value": value, "bind_repo": target.get("bind_repo", "")}

@router.put("/{scene_id}/advanced-options", operation_id="scenes_advanced_options_set", summary="Save scene advanced options", description="Saves scene advanced options (work branch + custom key:value).",
            dependencies=[Depends(require_no_session_token)])
@audited
def save_advanced_options(scene_id: str, body: AdvancedOptionsRequest,
                          user: dict = Depends(require_org_member), repo: str = ""):
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.pipeline_config import _query_scene_by_id
    import json as _json
    from datetime import datetime, timezone

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})

    if not body.work_branch or not body.work_branch.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "工作分支不能为空"})

    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        _avail = []
        try:
            from src.domains.mgmt.pipeline_config import get_scenes
            _avail = [s.get("id", "") for s in get_scenes(repo_key=repo_key)][:10]
        except Exception:
            _avail = []
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": (f"仓库 {repo} 下没有场景 '{scene_id}'：高级选项只能写在**仓库级场景副本**上。"
                        f"内建 default、市场数字 id 都不是仓库场景——先用 grape_apply_scene / 场景市场应用一次"
                        f"生成副本（id 形如 custom-xxxxxxxx），再对副本保存高级选项。"),
            "scene_ids": _avail,
        })

    from src.kernel.scene_custom_env import custom_env_error, normalize_custom_field, bind_repo_error
    seen_names = set()
    for f in (body.custom_fields or []):
        _n = (f.get("name") or "").strip() if isinstance(f, dict) else ""
        _err = custom_env_error(_n)
        if _err:
            raise HTTPException(status_code=400, detail={"code": 400, "message": _err})
        _bre = bind_repo_error(f.get("bind_repo") if isinstance(f, dict) else None)
        if _bre:
            raise HTTPException(status_code=400, detail={"code": 400, "message": _bre})
        if _n in seen_names:
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"配置项 name '{_n}' 重复"})
        seen_names.add(_n)
        _raw_scope = f.get("scope") if isinstance(f, dict) else None
        if _raw_scope:
            from src.kernel.scene_custom_env import _SCOPE_SET
            _items = _raw_scope if isinstance(_raw_scope, (list, tuple, set)) else [_raw_scope]
            _valid_items = {(str(x) or "").strip().lower() for x in _items if x not in (None, "")}
            if _valid_items and not (_valid_items & _SCOPE_SET):
                raise HTTPException(
                    status_code=400,
                    detail={"code": 400, "message": f"配置项 '{_n}' 的 scope 非法，可选值: all/vod/issue/coding/qa/sre"})

    _linked_repos = _normalize_linked_repos(user, getattr(body, 'linked_repos', None) or [])

    _custom_fields = [normalize_custom_field(f) for f in (body.custom_fields or []) if isinstance(f, dict)]
    _custom_fields = [f for f in _custom_fields if f.get("name")]
    from src.kernel.scene_custom_env import normalize_scope as _normalize_scope
    _old_ao = {}
    _old_cf_map = {}
    _preset_decl_map = {}
    try:
        with db_lock:
            _c2 = db.cursor()
            _c2.execute(
                "SELECT advanced_options FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                (scene_id, repo_key))
            _row2 = _c2.fetchone()
        if _row2 and _row2[0]:
            _old_ao = _json.loads(_row2[0]) or {}
        for _f in (_old_ao.get("custom_fields", []) or []):
            _nf = normalize_custom_field(_f)
            if _nf.get("name"):
                _old_cf_map[_nf["name"]] = _nf
        for _pf in (_old_ao.get("preset_custom_fields", []) or []):
            _pf = normalize_custom_field(_pf) if isinstance(_pf, dict) else {}
            if _pf.get("name"):
                _pf["preset"] = True
                _preset_decl_map[_pf["name"]] = _pf
        for _f in (_old_ao.get("custom_fields", []) or []):
            _nf = normalize_custom_field(_f)
            if _nf.get("preset") and _nf.get("name") and _nf["name"] not in _preset_decl_map:
                _nf["preset"] = True
                _preset_decl_map[_nf["name"]] = _nf
    except Exception:
        pass

    if _custom_fields:
        try:
            with db_lock:
                _c = db.cursor()
                _c.execute(
                    "SELECT advanced_options FROM devops_pipeline_scene "
                    "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                    (scene_id, repo_key))
                _row = _c.fetchone()
            _old = _json.loads(_row[0]) if (_row and _row[0]) else {}
            _keep_names = {
                (f.get("name") or "").strip()
                for f in (body.custom_fields or []) if isinstance(f, dict) and f.get("keep_value")
            }
            from src.kernel.scene_custom_env import preserve_custom_field_values
            _custom_fields = preserve_custom_field_values(
                _custom_fields, _old.get("custom_fields", []) or [], _keep_names)
        except Exception:
            pass

    for _pname, _pdecl in _preset_decl_map.items():
        if _pname not in {f.get("name") for f in _custom_fields}:
            _existing = _old_cf_map.get(_pname)
            _custom_fields.append({
                "name": _pname,
                "value": (_existing.get("value", "") if _existing else _pdecl.get("default_value", "")),
                "is_secret": _pdecl.get("is_secret", False),
                "scope": _pdecl.get("scope", ["all"]) or ["all"],
                "preset": True,
                "default_value": _pdecl.get("default_value", ""),
                "description": _pdecl.get("description", ""),
                "bind_repo": _pdecl.get("bind_repo", ""),
                "declaration": _pdecl.get("declaration", ""),
            })
    for _f in _custom_fields:
        _pdecl = _preset_decl_map.get(_f.get("name"))
        if not _pdecl:
            continue
        _old_v = _old_cf_map.get(_f["name"], {}).get("value", "")
        _f["preset"] = True
        _f["name"] = _pdecl["name"]
        _f["scope"] = _pdecl.get("scope", ["all"]) or ["all"]
        if "is_secret" in _pdecl:
            _f["is_secret"] = _pdecl.get("is_secret", False)
        _f["description"] = _pdecl.get("description", "")
        _f["bind_repo"] = _pdecl.get("bind_repo", "")
        _f["declaration"] = _pdecl.get("declaration", "")
        if not _f.get("value") or _f.get("value") in ("********", "#####"):
            _f["value"] = _old_v or _pdecl.get("default_value", "")
    for _f in _custom_fields:
        if _f.get("name") not in _preset_decl_map:
            _f["preset"] = False

    _a2a_tail_template = _normalize_handoff_declaration(
        "a2a_tail_template", body.a2a_tail_template,
        HANDOFF_TEMPLATE_VALUES, str(_old_ao.get("a2a_tail_template") or ""))
    _evaluation_type = _normalize_handoff_declaration(
        "evaluation_type", body.evaluation_type,
        HANDOFF_EVALUATION_TYPES, str(_old_ao.get("evaluation_type") or ""))
    opts = {
        "work_branch": body.work_branch.strip(),
        "custom_fields": _custom_fields,
        "linked_repos": _linked_repos,
    }
    if _a2a_tail_template:
        opts["a2a_tail_template"] = _a2a_tail_template
    if _evaluation_type:
        opts["evaluation_type"] = _evaluation_type
    opts_json = _json.dumps(opts, ensure_ascii=False)
    now = datetime.now(timezone.utc).isoformat()

    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE devops_pipeline_scene SET advanced_options=?, updated_at=? "
                "WHERE scene_id=? AND repo_key=? AND is_active=1",
                (opts_json, now, scene_id, repo_key))
            if c.rowcount == 0:
                raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在或未激活"})
            try:
                c.execute(
                    "UPDATE devops_pipeline_scene SET linked_repos=? WHERE scene_id=? AND repo_key=? AND is_active=1",
                    (_json.dumps(_linked_repos, ensure_ascii=False), scene_id, repo_key))
            except Exception:
                pass
            db.commit()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache(scene_id, repo_key)
    log.info(f"Advanced options saved: scene={scene_id} repo={repo_key} work_branch={body.work_branch} linked_repos={len(_linked_repos)}")
    try:
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        invalidate_scene_cache(scene_id, repo_key)
    except Exception as _e:
        log.warning(f"save_advanced_options: invalidate_scene_cache failed: {_e}")
    _audit_scene_linked_repos_set("advanced_options", scene_id, repo_key, _linked_repos, user)
    return {"message": "高级选项已保存"}

class SceneDeployUrlBody(BaseModel):
    deploy_url: str = ""

def _scene_deploy_url_guard(scene_id: str, repo: str, user: dict, write_capability: str = "") -> str:
    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})
    from src.api.deps import check_repo_access, check_repo_write_access
    check_repo_access(user, repo_key)
    if write_capability:
        check_repo_write_access(user, repo_key, write_capability)
    return repo_key

@router.get("/{scene_id}/deploy-url", operation_id="scenes_deploy_url_get", summary="Get scene deployment URL", description="Returns the scene-level access URL registered on the scene detail page.")
def get_scene_deploy_url(scene_id: str, user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.kernel.session_manager import db, db_lock
    repo_key = _scene_deploy_url_guard(scene_id, repo, user)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT deploy_url FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
                (scene_id, repo_key))
            row = c.fetchone()
    except Exception:
        row = None
    return {"deploy_url": (row[0] if row else "") or ""}

@router.put("/{scene_id}/deploy-url", operation_id="scenes_deploy_url_set", summary="Set scene deployment URL", description="Registers/updates the scene-level access URL (validated like the repo deploy URL).")
@audited
def set_scene_deploy_url(scene_id: str, body: SceneDeployUrlBody,
                         user: dict = Depends(require_no_session_token), repo: str = ""):
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.routes.repos import _validate_deploy_url
    deploy_url = _validate_deploy_url(body.deploy_url)
    repo_key = _scene_deploy_url_guard(scene_id, repo, user, "repo.scene.update")
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE devops_pipeline_scene SET deploy_url=? "
            "WHERE scene_id=? AND repo_key=? AND is_active=1",
            (deploy_url, scene_id, repo_key))
        if c.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在或未激活"})
        db.commit()
    log.info(f"Scene deploy url saved: scene={scene_id} repo={repo_key}")
    return {"message": "场景访问地址已更新", "deploy_url": deploy_url}



add_subgroup_routes(router)
