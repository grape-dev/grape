"""Scenes 路由：场景列表获取、CRUD、应用"""
from src.kernel.audit.decorators import audited

import json, os, re, threading, time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi.responses import JSONResponse
from src.domains.mgmt.scene_env_detect import (  # noqa: E402
    DETECT_JOB_TTL_SECONDS as _DETECT_JOB_TTL_SECONDS,
    start_detect_job as _start_detect_job,
)
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Query, Request, Response
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE

from pydantic import BaseModel

from src.kernel.domain_db import cursor as _domain_cursor
from src.kernel.user_ids import norm_uid
from src.kernel.org_scope import engine_visible_for_org
from src.api.deps import get_current_user_or_api_key, require_no_session_token, require_org_member
from src.api.auth_caps import bound_repo_key, is_repo_session, is_worker_or_api_key, principal_key
from src.api.oauth_token import with_oauth_token

from src.kernel.config import log
from src.kernel.handoff_instruction import (
    HANDOFF_EVALUATION_TYPES, HANDOFF_TEMPLATE_VALUES)
from src.kernel.git_ref import validate_branch_name, validate_source_ref
from src.kernel.tags import MAX_TAGS, encode_tags, prepare_tags, suggest_tags

# 技能/引擎/任务表归运行域：查询走该域 public（三库独立后 mgmt 连接看不到这些表）
from src.domains.runtime import public as _rt_scenes

# Issue #4169：上游错误统一分流（404/401/403/502 语义对齐 repos.py，兜底 502 不回吐上游原文）
from src.domains.mgmt.routes import _vcs_error_map
from src.kernel.subgroup_routing import add_subgroup_routes  # noqa: E402
from src.domains.mgmt import env_knobs

router = APIRouter(prefix="/api/scenes", tags=["scenes"])
#: 新增的 Loop 个人仓库相关端点定位为前端 UI 内部通道（QA A2/PR #4659）：
#: 本 PR 不在 grape CLI 里开放对应命令，接口描述显式写明，避免「开放 API 必须有 CLI」
#: 的口径被误判为遗漏；CLI 命令另行排期（需要在 grape-cli 仓登记）。
_UI_ONLY_NOTE = ("Internal UI channel: the web app calls this endpoint directly; "
                 "no grape CLI command is exposed in this change. ")

# Issue #862：体验模板创建总闸（#357 P1-C 引入，原 30s）。实测 domain-swarm
# 全流程 ≈30s 压线撞闸（shallow clone ~3s + git add ~3s + force push ~16s +
# 建仓/托管 API），模板工作区 ≈126MB。放宽至 45s 覆盖慢尾分布，仍远低于
# 外层 nginx 300s 与前端 300s；内层 git 操作超时（clone 120s / push 180s）不变。
# 根治（异步化/模板瘦身）见 Issue #862 M2。
EXPERIENCE_TEMPLATE_CREATE_TIMEOUT = 45

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-skill-mapping.json")

# host 失败详情：只提取面向用户的 message，dict detail 不直接透出；原始异常仅落日志。
_HOST_WARNING_PREFIX = "托管配置失败："

def _host_error_message(exc) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("message") or "")
    if isinstance(detail, str):
        return detail
    return ""

# Issue #542：branches 列表进程内 TTL 缓存（分支变更低频，可接受短暂陈旧；
# TTL 取分析文档建议区间 60~120s 的中值 90s；refresh=1 绕过，建分支主动失效）
_BRANCHES_CACHE_TTL = 90.0
# CS2-01（MR !3108 架构复审 Suggestion）：关联仓库解析的魔法值提取常量——
# 上限与默认分支此前为内联字面量（5 / "main"），多处出现，改值需逐处搜改。
_MAX_LINKED_REPOS = 5
_DEFAULT_WORK_BRANCH = "main"

# 与 VcsApiClient.paginate_pages 的默认 max_pages=20 对齐；校验侧
# org_repos._BRANCH_LIST_MAX_PAGES 也用同一窗口，避免 UI 与校验口径不一致。
_BRANCHES_MAX_PAGES = 20

# Issue #6780：场景评论分页/长度口径与技能评论对齐（默认 20，上限 50，纯文本 ≤1000 字）。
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
    """按 owner/repo 失效两平台缓存键（建分支后立即可见）。"""
    with _branches_cache_lock:
        try:
            from src.domains.runtime.public import list_vcs_platforms as _lvp
            _pros = _lvp() or []
        except Exception:
            _pros = []
        for prov in _pros:
            _branches_cache.pop(_branches_cache_key(prov, owner, repo), None)

def _resolve_repo_key(repo: str) -> str:
    """查 DB 确定 repo_key 实际前缀（S104/D78 候选集卡派生，含 gitee/gitlab）。"""
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo)
    if ":" in repo:
        return rk
    try:
        from src.kernel.repo_key import repo_key_candidates
        # 2026-11-19：候选集必须在 db_lock **之前**算完。它内部要读平台卡
        # （list_vcs_platforms → platform_card），而平台卡构建会走 DB 拿 db_lock；
        # 「db_lock 里算候选集」与「平台卡构建里要 db_lock」反序 = 整进程 ABBA 死锁
        # （2026-11-19 两次全站卡死）。锁内现在只剩一条纯 SELECT。
        _rks = tuple(repo_key_candidates(repo))
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            c = _db.cursor()
            row = c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({','.join('?' * len(_rks))}) LIMIT 1",
                            _rks).fetchone()
        if row:
            return row[0]
        # Issue #7244：非托管仓不再「静默回落」——留下一行可检索的结构化告警；
        # repo_key 字段供 Loki 过滤，与路由侧 hosted 守卫（403 unhosted）同源判据。
        log.warning("_resolve_repo_key: repo not in managed_repos repo=%s repo_key=%s",
                    repo, rk, extra={"repo": repo, "repo_key": rk})
    except Exception as exc:
        log.warning(f"_resolve_repo_key failed repo={repo} repo_key={rk}: "
                    f"exc_type={type(exc).__name__}: {exc}",
                    extra={"repo": repo, "repo_key": rk,
                           "exc_type": type(exc).__name__})
    return rk


class _SceneUserIdentityMissing(RuntimeError):
    """平台返回空 login（用户平台身份缺失/无效）——客户端状态问题，非上游故障。

    继承 RuntimeError 以保持 with_oauth_token 的 401(token) 刷新重试语义（按消息
    文本判定）不变；刷新后仍拿不到 login 时传播到调用方，按 4xx 处理而非 502。
    """


def _scene_user_provider(user: dict) -> str:
    """场景体验的用户平台选择：仓库平台卡目录 ∩ 用户已绑定平台。

    login_provider 命中的平台优先，其余按卡目录顺序；无可用平台返回 ""。
    禁止平台名字面量（gitee/gitlab/华为等一律由卡目录派生）。
    """
    try:
        from src.domains.runtime.public import list_vcs_platforms
        _catalog = list(list_vcs_platforms())
    except Exception:
        _catalog = []
    try:
        from src.domains.mgmt.auth.grape_account_db import list_platform_links
        # A 批：场景可用平台 = 身份行 ∪ PAT 凭据域（只配 PAT 也视为该平台可用）
        _bound = {i.get("provider") for i in (list_platform_links(str(user.get("id") or "")) or [])
                  if i.get("provider")}
    except Exception:
        _bound = set()
    if not _catalog or not _bound:
        return ""
    _login = (user.get("login_provider") or "").strip()
    _ordered = [p for p in _catalog if p in _bound]
    _ordered.sort(key=lambda p: 0 if p == _login else 1)  # 稳定排序：login_provider 优先
    return _ordered[0] if _ordered else ""


def _scene_user_login_via_card(user: dict, provider: str) -> str:
    """token → 平台 login（卡工厂端口 create_provider(p).get_user_login）。

    经 with_oauth_token 包一层：401/403(token) 预刷新+重试语义与存量一致
    （provider 无关包装器）。login 为空时按 401 抛错触发刷新（存量口径）。
    """
    from src.domains.mgmt.vcs import create_provider
    from src.domains.runtime.public import get_platform_card

    _prov = create_provider(provider)
    _card = get_platform_card(provider)
    _name = _card.name if _card is not None else provider

    def _get_login(token):
        login = _prov.get_user_login(token)
        if not login:
            # P3 小项二：消息不再伪造 "(401)"——HTTP 401（token 失效）由 _http 的
            # RuntimeError 自带 (401) 触发 with_oauth_token 刷新重试；而 API 200 但
            # login 为空 = 身份缺失（客户端状态），不触发刷新，直接传播给调用方
            # 按 409 MISSING_IDENTITY 处理。
            raise _SceneUserIdentityMissing(f"{_name} API GET /user returned empty login: no usable user identity")
        return login

    return with_oauth_token(user, provider, _get_login)


def _resolve_scene_repo_key(repo: str, user: dict) -> str:
    """解析场景查询的 repo_key（Issue #534）。

    优先级：显式 repo 参数 > 会话级 token（tk_）绑定的 repo_key > 请求中间件 repo_var 上下文。
    替换失效的 app_current_repo() placeholder（固定返回 None）导致的缺省 repo_key="" 问题。
    解析结果仍作为 get_scenes / get_pipeline_config 的 repo 作用域入参，走既有归属校验，权限不放松。

    2026-11-30 read-scope：场景读端点改 dual 后，会话 token（tk_）**不获得跨仓能力**——
    显式 repo 与 token 绑定仓库不一致直接 403（下载端点 skills_download 同口径）。
    """
    _u = user or {}
    # tk_ / tko_ 都是 repo 作用域会话；用能力位判定，不要用 auth_type 字面量。
    _is_session = is_repo_session(_u)
    _tok_repo = bound_repo_key(_u)
    if repo:
        # 2026-11-30 read-scope N2：会话没有绑定仓库时不能放行显式 repo（fail-closed），
        # 否则签发侧写出空 repo_key 就等于恢复跨仓读。
        if _is_session and not _tok_repo:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_OUT_OF_SESSION_SCOPE",
                "message": "会话 token 未绑定仓库，不能指定 repo 读取场景"})
        # N3：无前缀 repo 按 token 的 provider 归一，避免 to_repo_key 默认 gitcode 前缀误判
        from src.kernel.repo_key import bare_matches, same_repo_key
        if bare_matches(_tok_repo, repo):
            return _tok_repo
        # 显式 --repo 优先（向后兼容，行为不变）；对会话追加绑定仓库校验
        _repo_key = _resolve_repo_key(repo)
        if _tok_repo and _repo_key and not same_repo_key(_repo_key, _tok_repo):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_OUT_OF_SESSION_SCOPE",
                "message": "会话 token 只能读取其绑定仓库的场景（requested=%s, bound=%s）"
                           % (_repo_key, _tok_repo)})
        return _repo_key
    if _tok_repo:
        # 缺省回落 1：会话级 token 绑定的 repo_key（token 绑定仓库，自带前缀）
        return _tok_repo
    # 缺省回落 2：请求中间件解析的 repo 上下文（query param / 路径推导）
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


def _is_platform_admin_scene_user(user: dict) -> bool:
    from src.domains.mgmt.auth.platform_admin import is_platform_admin_user
    return is_platform_admin_user(user)


def _can_write_scene_repo(user: dict, repo_key: str) -> bool:
    if not repo_key:
        return False
    try:
        _require_scene_repo_read(user, repo_key)
        _require_scene_repo_write(user, repo_key, "repo.scene.update")
        return True
    except HTTPException as exc:
        if exc.status_code in (401, 403, 404):
            log.info(f"scene repo write denied: repo={repo_key} status={exc.status_code}")
            return False
        raise


def _require_market_scene_owner(user: dict, scene: dict, action: str) -> None:
    if _is_platform_admin_scene_user(user):
        return
    u = user or {}
    uid = str(u.get("id") or u.get("user_id") or "").strip()
    owner = str((scene or {}).get("source_user_id") or "").strip()
    if uid and uid != "0" and owner and owner not in ("0", "None") and uid == owner:
        return
    repo_key = str((scene or {}).get("repo_key") or "").strip()
    if repo_key and _can_write_scene_repo(user, repo_key):
        return
    raise HTTPException(status_code=403, detail={
        "code": 403, "error_code": "PERMISSION_DENIED",
        "message": f"无权{action}他人的场景市场模板"})


def _scene_row_exists(scene_id: str, repo_key: str) -> bool:
    """场景 scene_id 在 repo_key 下是否存在有效 DB 行（Issue #568 二级解析触发判据）。"""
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


def _scene_repo_key_for_scene(scene_id: str) -> str:
    """按 scene_id 反查活跃场景的 repo_key（用户凭据未显式传 repo 时的作用域解析）。"""
    if not scene_id:
        return ""
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT repo_key FROM devops_pipeline_scene "
                "WHERE scene_id=? AND is_active=1 ORDER BY repo_key LIMIT 1",
                (scene_id,))
            row = c.fetchone()
            return str(row[0] or "") if row else ""
    except Exception:
        return ""

# ===== Issue #4502：场景解析失败语义可区分（单一来源） =====
# scenes detail 与 a2a handoff 共用同一解析链（get_pipeline_config +
# scene_targets.resolve_scene_targets）。此前失败一律裸 404「场景不存在」，
# 会话 token 按 Issue 绑定场景解析失败（无绑定 / 无权 / 真不存在）无法区分，
# 也无法从响应得知替代途径。此处把三类失败收敛到可判别错误码 + 替代途径。
SCENE_ERR_NOT_FOUND = "scene_not_found"
SCENE_ERR_NO_BINDING = "scene_no_binding"
SCENE_ERR_FORBIDDEN = "scene_forbidden"

_SCENE_ERR_STATUS = {
    SCENE_ERR_NOT_FOUND: 404,
    SCENE_ERR_NO_BINDING: 409,
    SCENE_ERR_FORBIDDEN: 403,
}

# 三类失败统一标注替代途径（Spec AC2）：仅需 Issue 流水线阶段时改用
# issues detail 的 pipeline.segments，无需依赖场景解析。
_SCENE_ERR_ALTERNATIVE = (
    "如需查看当前 Issue 的流水线阶段与执行进度，可改用 issues detail 的 "
    "pipeline.segments（grape issues detail --number <N>）；跨仓库场景请附 "
    "--repo <owner/repo> 后重试；无绑定场景可先在场景中心为该 Issue 选择流水线。"
)


def _scene_error(error_code: str, message: str, **extra) -> HTTPException:
    """构造可区分场景解析错误（状态码 + error_code + 替代途径）。

    ``code`` 保留既有整数信封（与原裸 404 消费方兼容），可判别分类放
    ``error_code``（scene_not_found / scene_no_binding / scene_forbidden）。
    """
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
    """Issue 上下文入参归一：接受 4502 / '#4502'；非法返回空串。"""
    _raw = str(issue_number or "").strip().lstrip("#")
    if not _raw or not _raw.isdigit():
        return ""
    return f"#{_raw}"


def _scene_row_exists_in_other_repo(scene_id: str, repo_key: str) -> bool:
    """scene_id 是否存在于同 provider 的其它仓库（「无权访问」判别依据）。

    仅当当前 repo 下确无该场景行时调用；命中说明场景存在但不在调用方
    可见范围（跨仓库），据此区分 scene_forbidden 与 scene_not_found。
    """
    if not scene_id or not repo_key:
        return False
    try:
        from src.kernel.repo_key import parse_repo_key
        _provider = parse_repo_key(repo_key)[0] or ""
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            if _provider:
                # 前缀相等用 substr（provider 允许下划线，LIKE 的 `_` 是通配符）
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
    """会话 token → agent_tasks(session_key) → (issue_id, repo_key)。

    Issue #568 / #4502：会话绑定仓库为权威（跨流水线/关联仓库信任域会话的
    user.repo_key 可能与 issue 归属不一致）；无会话/无行返回 ("", "")。
    """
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
    """解析 Issue 上下文 → 绑定/生效场景（Issue #4502）。

    显式 ``issue_number``（接受 ``4502`` / ``#4502``）优先；未显式传时按会话
    token 的 agent_tasks 关联 Issue 推导，取值口径与 a2a handoff 的
    ``get_issue_scene`` 一致（issue 真实绑定 → 无绑定时回退仓库默认场景）。

    返回 ``{issue_id, repo_key, bound_scene_id, effective_scene_id,
    scene_source, explicit}``；无 Issue 上下文时 ``issue_id`` 为空。

    权限：会话 token 只在自身绑定仓库内解析 Issue；Issue 实际属于同 provider
    的其它仓库且本仓库无绑定 → ``scene_forbidden``（与「不存在」可区分）。
    """
    _u = user or {}
    # 直接函数调用（非 HTTP 入口）时默认值可能是 FastAPI 的 Query 对象，
    # 只有真正的字符串入参才视为显式 Issue 上下文（否则恒被判非法编号）。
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
                # 未显式 --repo：按会话绑定仓库解析（与 a2a handoff 同源）
                _ctx_repo = _bound_repo
            if _bound_repo and _ctx_repo == _bound_repo:
                try:
                    from src.domains.runtime.a2a_repo_scope import IssueRepoScope
                    from src.api.session_store import get_issue_bound_scene
                    _other = IssueRepoScope(_bound_repo).other_repo_with_issue(_issue_id)
                    _bound_here = bool(get_issue_bound_scene(_bound_repo, _issue_id)[0])
                except Exception as exc:
                    # 归属反查不可用 ≠「本仓无同号单」：访问控制不得随数据库错误放行，
                    # 保守拒绝并落 ERROR；degraded 字段让调用方可与「真越权」区分。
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
            # 非会话 token 且未带 --repo：无仓库作用域可解析 Issue 绑定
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
    """会话绑定场景解析（Issue #568：scenes detail 与 a2a handoff 可见性统一的第二级）。

    a2a handoff 的 `_scene_node_check` 以 issue 绑定场景（get_issue_scene）为权威；
    scenes detail 原仅按 repo 作用域（--repo / 会话 token 绑定 repo_key / repo_var）解析，
    会话绑定仓库与场景归属仓库不一致（跨流水线/关联仓库信任域会话）时 404，与 a2a
    409 携带 nodes 的口径分歧。此处补齐同一解析口径：session token →
    agent_tasks(session_key) → issue_id → get_issue_scene，命中请求 scene_id 时
    返回其 `get_pipeline_config` 结果（节点集合与 a2a 一致）。

    仅会话级 token 启用；不放宽权限——issue 必须归属会话绑定仓库（agent_tasks.repo_key
    优先，缺省回落会话绑定 repo_key），显式 --repo 路径不经过本函数。
    未命中返回 None（调用方维持 404）。
    """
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
    """读取 agent-skill-mapping.json 的场景配置（legacy fallback for apply）"""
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
    """返回所有可用场景列表（repo，不含 official）。

    分页（场景数量增长后项目场景页不再全量拉取，Issue #501）：
    - 不带 page 参数：全量返回（老调用方零改动，向后兼容）
    - page>=1：SQL LIMIT/OFFSET（ORDER BY id 稳定排序），page_size 上限 100
    - total 始终返回：COUNT 查询（不带 page 时也与数组长度一致）
    - 检索（Issue #501 增量）：q 非空按 name/display_name/description LIKE 过滤，
      total 为命中数；sort=id 稳定序 / latest 按创建时间倒序。q/sort 均可选，默认行为不变。
    """
    from src.domains.mgmt.pipeline_config import get_scenes, _count_scenes_from_db
    repo_key = _resolve_scene_repo_key(repo, user)
    _require_scene_repo_read(user, repo_key)
    # FastAPI 直调（测试）时 Query 默认值是 Query 实例而非 None/int——规范化
    if not isinstance(page, int) or page < 1:
        page = None
    if not isinstance(page_size, int) or page_size < 1:
        page_size = 20
    if not isinstance(q, str):
        q = ""
    if sort not in ("id", "latest"):
        sort = "id"
    _minimal = (fields == "minimal")
    # Issue #501: total 走 COUNT（不拉 nodes_json），带 page 时 SQL 层分页；q 过滤两处同 WHERE
    # fields=minimal（C 方案）：跳过 nodes_json 解析，供只要名字/图标的下拉类调用方
    total = _count_scenes_from_db(repo_key, q=q)
    if page is not None:
        _start = (page - 1) * page_size
        scenes = get_scenes(repo_key=repo_key, limit=page_size, offset=_start, q=q, sort=sort, minimal=_minimal)
    else:
        scenes = get_scenes(repo_key=repo_key, q=q, sort=sort, minimal=_minimal)
    # Issue #5486：非 minimal 列表为组织场景补 scene 级 ready/缺失技能（与预检同源）；
    # 普通场景 ready 恒 True，响应仅新增字段。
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
    """仓库级读接口的非托管判定（Issue #7244：失败语义可判别）。

    与 ``deps.check_repo_access`` 同口径：session_token / api_key 的 403 语义由作用域
    校验独占，本守卫只管 JWT / takeover 通道。``is_repo_hosted`` 在探针失败时按已托管
    放行，避免把「本进程繁忙」误报成不可重试的 403（#4246 三态口径）。
    """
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
    """返回场景列表 + 各场景流水线配置（含描述、工作分支、创建人）。

    优化：get_scenes 已在单次 DB 查询中返回 nodes_json，直接复用，
    不再逐场景调 get_pipeline_config 做二次 DB 查询。

    分页（与 /scenes 同参数同语义，前端项目场景页的翻页依赖这里）：
    - 不带 page：全量返回（老调用方零改动，向后兼容）
    - page>=1：SQL LIMIT/OFFSET + ORDER BY（含置顶序），total 走 COUNT
    - 技能显示名解析（enrich）只跑当前页，不再为看不到的页付解析成本
    - q/sort 与 /scenes 完全同参同语义（name/display_name/description LIKE + 置顶序）
    - created_by（「个人」作用域）：按创建人精确过滤，列表与 total 同条件，
      前端只在切换作用域时传参，不传即全仓
    """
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
        cfg["node_count"] = len(cfg.get("nodes") or [])
        # 给每个 node 补 skill_display_name（Issue #980：node 带 skill_id 时
        # 精确解析；否则按共用映射（含 user/repo/official 档位优先级））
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
        # Issue #4041：场景列表卡「个人技能·所有者」徽标需要节点级投影，
        # 判定复用 scene_targets 的单一投影（evaluate 结果），不在此重复推导。
        cfg["nodes"] = _attach_node_scope_checks(
            cfg.get("nodes") or [], repo_key, s["id"], operator_id=_uid_ctx,
            cache=_scope_cache)
        # Issue #5486：组织场景输出 scene 级 ready + 缺失技能清单（与建单预检同源判据），
        # 供前端置灰不可选；普通场景 ready 恒 True，行为不变。
        _ready, _missing_skills = True, []
        if str(s.get("scene_type") or "") == "org":
            from src.domains.runtime.scene_precheck import scene_skill_readiness
            _rd = scene_skill_readiness(cfg.get("nodes") or [], repo_key, _uid_ctx)
            _ready, _missing_skills = bool(_rd.get("ready")), list(_rd.get("missing") or [])
        # Issue #501: 引擎在线探测已从本接口移出——N 场景 × M 节点的探测改为
        # 按需接口 GET /scenes/{scene_id}/engine-status（需求中心弹窗选中场景时才探测）。
        # 本接口不再返回 offline_nodes/sre_unbound/all_offline。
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
                       "node_count": int(s.get("node_count") if s.get("node_count") is not None else cfg["node_count"]),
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
    """设置/取消场景置顶（仓库共享，不区分用户）。

    Issue #1735 复审（MR !1145 Critical-2 / Medium-1）：
    - 必须带仓库上下文：repo_key 为空时直接 400，禁止落到 `repo_key=''` 的全局/官方行；
    - 访问权无条件校验（不再以 repo_key 非空为前提）；
    - 写操作落 audit_logs（scene_pin），可按 actor/target 追溯。
    [rebase 并入 2026-11-12] 基线 #1735 端点（我方 c4 解算时误随重复块丢弃）。
    """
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

    # 存在性已校验；MySQL 对「值未变」的 UPDATE 返回 changed=0，不能据此再判 404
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
    """单引擎结构化健康条目（Issue #3508）：{id, name, health_score, reachability, reason, node}。

    双指标口径（与 Spec 对齐）：
    - reachability（物理可达性）：复用唯一判定真源 engine_claimable_ok（health.py），升级中的引擎与认领链同口径判不可认领；
    - health_score（健康分）：读 health_scorer（表即缓存，runtime_health_scores）；
    - reason：可读异常原因——物理不可达 / 健康分不足 / 查询降级，其余为空串。

    单引擎查询异常只降级该条目（reason=健康数据暂不可用），不中断整体响应。

    Issue #4506：健康分读取失败另置 health_degraded/health_error，日志提到 error 级并
    固定带 runtime id 与 "health_scorer" 前缀——2026-11-26T16:17:07Z 半部署事故里
    24 条只有 warning、无法检索、聚合判空，本次修复让失败在响应与 obs 两侧都可见。
    """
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
    # Issue #4506：健康分读取失败的结构化降级标记（与 query_failed 分开：
    # 前者是 health_scorer 不可用，后者是健康行查询失败，两者都可能同时发生）
    health_degraded = False
    health_error = ""
    _upg_block = ""
    # Issue #6501：引擎侧统一接活判定（与认领链同尺子），默认不阻断。
    dispatch_blocked = False
    dispatch_block_reason = ""
    dispatch_block_detail = {}
    try:
        # runtime_health_row 走运行域 public 的 any-cursor（三库独立拓扑下
        # mgmt 进程不直连 runtime 库；get_runtime 的 db_registry 通道仅限
        # runtime 进程域内调用，不能在 mgmt 路由里用）
        row = _rt_scenes.runtime_health_row(rid)
    except Exception as _ge:
        # Issue #3508 复审：查询抛错 ≠ 引擎不存在——库抖动不能把全部节点
        # 误报为物理不可达（reachability=unknown，且不计入 offline_nodes）。
        # Issue #4506：降级不再只留 warning——error 级 + runtime id。
        log.error(f"engine-status: runtime_health_row failed runtime={rid}: {_ge}")
        query_failed = True
    if row:
        name = row[0] or row[1] or name
        try:
            from src.domains.runtime.public import (
                engine_claimable_ok, heartbeat_failure_reason,
                upgrading_claim_block_reason)
            reachable = engine_claimable_ok(row[2], row[3], row[4], row[5], row[6])
            _upg_block = upgrading_claim_block_reason(row[3] or "", row[6])
            reachability = "reachable" if reachable else "unreachable"
            if not reachable:
                # Issue #6556 REQ-D14：原因码与 health_scorer 单一词表对齐——
                # 心跳判据共用 heartbeat_failure_reason（失联 heartbeat_lost /
                # 过期 heartbeat_expired），心跳达标却判否来自健康位或探活 →
                # probe_failed。本机直连引擎不参与远端心跳（probe 周期长于阈值），
                # 其 status 在线即按健康位判否归因。
                if _upg_block:
                    health_reason = _upg_block
                elif row[2]:
                    health_reason = (heartbeat_failure_reason(
                        row[3] or "", row[6]) or "probe_failed")
                else:
                    _online = (row[3] or "") in ("online", "active")
                    health_reason = "probe_failed" if _online else "heartbeat_lost"
        except Exception as _he:
            # Issue #4506 复审 Optional：可达性派生失败同属健康数据缺失，
            # 必须与健康分读取失败同口径落入 degraded_nodes，不能被聚合判空。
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
    # Issue #3508：仅对已存在的引擎读健康分——悬空 ID 不触发 get_health_score 的
    # 现算落库副作用（GET 查询不写 runtime_health_scores 脏行）。复审追加：
    # 查询路径改为只读（allow_compute=False），无健康档不现算落表。
    if row:
        try:
            from src.domains.runtime.public import get_health_score
            _data = get_health_score(rid, allow_compute=False) or {}
            if _data:
                health_score = int(_data.get("health_score") or 0)
                health_abnormal = bool(_data.get("health_abnormal"))
                if reachability == "reachable":
                    # 原因文案来自结构化 health_reason（后端单一事实源），不再仅凭
                    # is_healthy 猜测为「健康分不足」——连败/心跳判否不再误写文案。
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
            # Issue #4506：健康分读取失败必须显式降级——2026-11-26T16:17:07Z 部署包
            # 瞬时缺 src/domains/runtime/engine/health_scorer.py 时，24 条日志只有
            # warning、聚合判空，派发前预检「看不见」这次数据缺失。error 级 + 固定
            # "health_scorer" 前缀，保证 obs q=health_scorer 可检索（异常文案本身
            # 可能不含模块名，如库错误）。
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
             "dispatch_block_detail": dispatch_block_detail,
             "dispatch_block_label_key": "",
             "dispatch_block_detail_key": "",
             "dispatch_block_detail_params": {}}
    # Issue #5208：场景编辑页与派发拒绝错误体共用同一判定入口——逐引擎补
    # heartbeat/阈值/失败率/连败/命中规则/未达标差距（只读，不触发现算落表）。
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
            "dispatch_block_label_key": _dec.get("dispatch_block_label_key") or "",
            "dispatch_block_detail_key": _dec.get("dispatch_block_detail_key") or "",
            "dispatch_block_detail_params":
                _dec.get("dispatch_block_detail_params") or {},
            # Issue #6734：worker（凭据）维度 active/max 与认领链同尺子暴露。
            "worker_active": _dec.get("worker_active"),
            "worker_max_concurrent": _dec.get("worker_max_concurrent") or 0,
        })
        if health_score is None and _dec.get("health_score") is not None:
            entry["health_score"] = int(_dec.get("health_score"))
            health_score = entry["health_score"]
        # 同口径门槛差距文案（页面与错误体同一数值）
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
        elif _rc == "upgrading":
            entry["reason"] = "引擎升级中，暂不可派发"
    except Exception as _de:
        _dispatch_degraded = True
        log.warning(f"engine-status: dispatch decision failed runtime={rid}: {_de}")
    # Issue #4848：引擎卡片双维度——「健康分」与「是否被拒派」分开透出，避免
    # online + 低分被误读为可派发（历史上 score<30 但 status=online 即长期零吞吐）。
    # 派发判定可用时取反 dispatch_eligible（与派发错误体同源同口径）；判定降级、
    # 健康档缺失或不可达时一律按「拒派/未知」透出，不伪造「可派发」。
    _eligible = entry.get("dispatch_eligible")
    if _eligible is None:
        _unknown = (bool(health_degraded) or bool(_dispatch_degraded)
                    or health_score is None or bool(query_failed))
        _upg_fallback = _upg_block if row else ""
        entry["dispatch_blocked"] = bool(
            health_abnormal or _unknown or reachability != "reachable"
            or _upg_fallback)
        entry["dispatch_block_reason"] = (
            "upgrading" if _upg_fallback == "upgrading"
            else (entry.get("health_reason") or "health_unavailable"))
    else:
        # Issue #6501：dispatch_blocked 以 evaluate_engine_dispatch 的判定为准，
        # 已含引擎饱和/容量等拒派原因，不能仅用 eligible 反推覆盖。
        entry["dispatch_blocked"] = not bool(_eligible) or bool(
            entry.get("dispatch_blocked"))
        entry["dispatch_block_reason"] = (
            entry.get("dispatch_block_reason")
            or ("" if _eligible
                else (entry.get("reason_code")
                      or entry.get("health_reason") or "")))
    if entry.get("dispatch_blocked") and not entry.get("dispatch_block_label_key"):
        _reason = entry.get("dispatch_block_reason") or ""
        try:
            from src.domains.runtime.engine.claim_predicate import (
                dispatch_block_presentation)
            _pres = dispatch_block_presentation(
                _reason, entry.get("dispatch_block_detail") or {})
        except Exception as _pe:
            log.warning(
                f"engine-status: dispatch block presentation failed "
                f"runtime={rid}: {_pe}")
            from src.domains.runtime.engine.dispatch_block_keys import (
                fallback_presentation)
            _pres = fallback_presentation(_reason)
        entry["dispatch_block_label_key"] = _pres["label_key"]
        entry["dispatch_block_detail_key"] = _pres["detail_key"]
        entry["dispatch_block_detail_params"] = _pres["detail_params"]
    return entry


def _scene_engine_status(scene_id: str, cfg_nodes: list, repo_key: str = "",
                         user_id: int = 0, viewer_name: str = "") -> dict:
    """计算单个场景的引擎在线状态（Issue #501：从 with-pipeline 抽出，按需探测）。

    语义与原 with-pipeline 内联版完全一致：
    - 对每个绑定 engine_runtime_ids 的启用节点跑 get_scene_pool_engine_ids，
      返回 None = 该节点绑定引擎全部离线 → 记入 offline_nodes
    - Issue #3396：SRE 空绑定特例（sre_unbound）已删除——SRE 未绑定 = 广播模式
      （池内勾了 sre/all 的引擎可认领），不再是"无引擎"告警条件；字段保留恒 False
      以维持 API 兼容。
    - 校验失败降级为不标记（不让提示功能本身挡住需求创建入口）

    Issue #1208（L2 可见性徽标，复用入队校验查询同一把尺子）：
    - selector 节点 0 命中（全库无引擎携带该标签，配置死）→ selector_dead_nodes（红点）
    - selector 节点命中引擎当前全离线（瞬时死）→ selector_offline_nodes（黄点）
    - all_offline 聚合含两类 selector 异常（既有消费方警告条不回归）

    Issue #3508 双指标口径（保留旧字段兼容存量调用方）：
    - engines：每个绑定引擎的结构化健康条目（health_score/reachability/reason）；
    - offline_nodes：节点绑定引擎「全部物理不可达」；
    - low_score_nodes：节点存在「可达但健康分不足/连败」的引擎（与 offline 分列，
      覆盖「可达低分 + 物理不可达混合」「一低分多健康」等多引擎节点）；
    - uid 轨（#1208 D11）节点的绑定值以 engine_runtime_uids 为权威，先解析为
      runtime_id 再逐引擎取健康条目。

    Issue #4506 降级口径（健康数据缺失 ≠ 引擎异常）：
    - degraded_nodes：节点下存在健康行查询失败或健康分读取失败的引擎；
    - health_unavailable：本场景健康数据不可用——要么 degraded_nodes 非空，
      要么整体查询失败（全局 fallback 分支 degraded=True）。消费方应先看该布尔，
      再看 degraded/degraded_nodes 区分「局部降级」与「全局不可用」；
    - 降级引擎本身**不计入** offline_nodes / low_score_nodes，避免把「数据缺失」当
      「物理不可达/低分」误报；同一多引擎节点内若有其它可达引擎真实低分，该节点仍
      会单列进 low_score_nodes（降级与低分是两条并行口径，不是互斥分类）。

    Issue #5938 org_id 语义：显式 id/uid 绑定按引擎身份判定可达性，org_id 不参与
    /engine-status 与派发的引擎过滤（仅作为写侧可选绑定范围与场景复制清洗依据）。
    此处 reachability 复用派发侧同一 `_health_ok` 健康判据，但未按角色能力标签、
    后端可认领态与 /tmp 水位过滤——是派发的必要非充分条件，可作健康互证，
    不等于派发候选全集。

    Issue #5512：绑定声明非空但解析不到任何实例时显式记入 ``unbound_nodes``，
    并计入 ``all_offline``——消除「engines=[] 却 all_offline=false」三态矛盾。

    个人档（scope=user）引擎对非属主一律按不可用处理：认领侧只认属主本人任务，
    别人看它在场景里可达会把「派不出去」误报成健康。
    """
    offline_nodes: list[str] = []
    unbound_nodes: list[str] = []
    low_score_nodes: list[str] = []
    degraded_nodes: list[str] = []
    broadcast_disabled_members: list[dict] = []
    engines: list[dict] = []
    sre_unbound: bool = False  # Issue #3396：保留字段恒 False（API 兼容，禁广播特例已删）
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
            # Issue #5938：uids 为权威（D11 升格后绑定落 uids、ids 清空）。
            # Issue #5512：uids 非空时解析为空即 unbound，绝不回落 ids——派发侧 uid
            # 路径（get_scene_pool_engine_ids 严格模式）不回落，读侧回落会让
            # engine-status 显示 bound/partial 而派发按 unbound 失败，口径分叉。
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
            except Exception:  # noqa: BLE001 - 归属读失败按可用处理（不放宽认领）
                return False

        for n in (cfg_nodes or []):
            if not isinstance(n, dict):
                continue
            # Issue #955/#3508：统一 id 优先、tag 兜底的角色口径（不再 tag 优先）
            _tag = _nar(n)
            _eids = n.get("engine_runtime_ids") or []
            _uids = n.get("engine_runtime_uids") or []
            _sel = n.get("engine_selector") or {}
            if not _tag:
                continue
            if n.get("enabled") is False:
                continue
            if (_sel.get("tags") or []) and not _eids and not _uids:
                # selector 节点：复用入队候选集查询（同一把尺子），红/黄分层
                try:
                    _matched, _dropped = selector_candidate_engines(
                        _sel, _tag, repo_key=repo_key, user_id=user_id)
                    if _matched:
                        pass  # 有健康命中 → 不标记
                    elif any(d.get("reason") in ("offline", "stale", "upgrading")
                             for d in _dropped):
                        selector_offline_nodes.append(str(_tag))
                    else:
                        selector_dead_nodes.append(str(_tag))
                except Exception:
                    pass
                continue
            if not _eids and not _uids:
                # Issue #3396：空绑定=广播模式（SRE 禁广播特例已删），不再置 sre_unbound
                continue
            # Issue #5512：声明数（uid 优先）与可解析实例数对比，显式 unbound。
            # 声明与解析喂同一套去重口径（S3），再交 classify_binding 单一尺子（S4）：
            # 仅「声明了但一个都解析不到」记入 unbound_nodes；partial（仍有在线实例）
            # 与派发/巡检口径一致，不再被判为全灭。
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
            # Issue #3508：逐引擎结构化健康条目（单引擎异常隔离）
            _node_entries = []
            _broadcast_marks = {}
            try:
                for _bm in _rt_scenes.runtime_broadcast_member_marks(_visible_ids):
                    _broadcast_marks[int(_bm.get("runtime_id") or 0)] = _bm
            except Exception as _bme:
                log.warning(f"engine-status: broadcast mark probe failed: {_bme}")
                raise
            for _rid in _visible_ids:
                try:
                    _entry = _engine_health_entry(_rid, str(_tag))
                except Exception as _ee:
                    log.warning(f"engine-status: entry build failed runtime={_rid}: {_ee}")
                    continue
                _bm = _broadcast_marks.get(int(_rid))
                _b_ok = _bm is None
                _entry["broadcast_enabled"] = _b_ok
                _entry["broadcast_admissible"] = _b_ok
                _entry["broadcast_disabled"] = not _b_ok
                if not _b_ok:
                    broadcast_disabled_members.append({
                        "runtime_id": int(_rid),
                        "name": _entry.get("name") or _bm.get("name") or "",
                        "node": str(_tag),
                        "reason": "broadcast_disabled",
                        "message": _bm.get("message") or "",
                    })
                engines.append(_entry)
                _node_entries.append(_entry)
            if classify_binding(_declared_count, _resolved_count) == _UNBOUND:
                # 绑定声明非空但一个实例都解析不到：显式暴露，不再静默 continue
                # 导致 engines=[] 且 all_offline=false。
                unbound_nodes.append(str(_tag))
            if not _node_entries:
                continue
            # Issue #4506：健康数据缺失节点单列降级，不参与 offline/low_score 口径
            if any(e.get("health_degraded") or e.get("query_failed")
                   for e in _node_entries):
                degraded_nodes.append(str(_tag))
            # 双指标分列（覆盖多引擎混合场景）：
            # - 全部引擎物理不可达 → offline_nodes
            # - 有可达引擎但其中任一健康分不足/连败 → low_score_nodes
            # Issue #3508 复审：查询失败（reachability=unknown）不误报物理不可达——
            # 只要节点存在未知可达性的引擎，就不计入 offline_nodes（库抖动不波及全量）。
            _reachable = [e for e in _node_entries if e["reachability"] == "reachable"]
            _unknown = [e for e in _node_entries if e["reachability"] == "unknown"]
            if not _reachable:
                if _unknown:
                    continue
                offline_nodes.append(str(_tag))
                continue
            # 健康异常口径与 health_scorer._derive_health_flag 单一事实源一致
            # （low_score / consecutive_failures / heartbeat_lost），避免二次现算落表。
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
            "broadcast_disabled_members": broadcast_disabled_members,
            "dispatch_thresholds": _thresholds,
            "threshold_source": _thresholds.get("source", "")}


# Issue #6092 B4：scene-market 列表逐场景健康探测是热读 N+1，进程内 TTL 缓存
# 收敛重复探测；健康状态秒级可陈旧，30s 自愈，写路径（场景变更）靠短 TTL
# 自然失效，不额外维护失效钩子。节点签名入 key，避免同场景不同节点误命中。
# 数值口径（平台待决策清单 / MR !3080 B2 占位法，policy bound 非实测最终值）：
#   _SCENE_HEALTH_CACHE_TTL_SECONDS=30.0 <undecided: 需要场景健康探测
#     P95 耗时与列表刷新频率实测来收敛（TTL 内状态陈旧窗口=值本身）>
#   _SCENE_HEALTH_CACHE_MAX_ENTRIES=1024 <undecided: 需要单进程活跃
#     (repo,scene,user,节点签名) 基数峰值测量>
# 两者保留 env override，测量数据到位后收敛最终值（见 docs/issue-*/pending-values.md）。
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
# Issue #7864 B2：分支并发度 <undecided: 需要 GitCode 分支接口限流阈值与
# 多并发实测吞吐/错误率>；默认 1 保持原串行语义，env override 可配置，
# 测量数据到位后收敛最终值（见 docs/issue-7864/pending-values.md）。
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
    """带 TTL 的场景引擎状态探测（列表批量场景用；按需单场景仍走实时探测）。"""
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
            # 硬上限：过期项清完后仍超限（全为新鲜项）时按时间戳淘汰最旧，
            # 避免高基数场景下进程内缓存无界增长。
            if len(_scene_health_cache) > _SCENE_HEALTH_CACHE_MAX_ENTRIES:
                for _k, _ in sorted(_scene_health_cache.items(),
                                    key=lambda kv: kv[1][0])[:len(_scene_health_cache) - _SCENE_HEALTH_CACHE_MAX_ENTRIES]:
                    _scene_health_cache.pop(_k, None)
    return status


@router.get("/{scene_id}/engine-status", operation_id="scenes_engine_status",
            summary="Scene engine online status",
            description="On-demand engine probe for one scene (moved out of /scenes/with-pipeline, Issue #501). Returns offline_nodes / sre_unbound / all_offline for the given scene; probe failures degrade to no-warning. Issue #3508: adds per-engine structured health entries engines:[{id, name, health_score, reachability, reason, node}] plus low_score_nodes (engines reachable but below health threshold, distinct from physically unreachable offline_nodes); internal query errors degrade to 2xx {degraded, error} instead of a raw 500. Issue #4506: health-score read failures are marked explicitly — engines[] carry health_degraded/health_error, the payload adds degraded_nodes/health_unavailable, and degraded engines are never counted as offline/low-score. health_unavailable is the scene-wide flag: true when degraded_nodes is non-empty, and also true on the global-failure fallback where the whole status query failed (degraded=true, degraded_nodes empty). Issue #4848: each engine entry also carries dispatch_blocked (bool) and dispatch_block_reason — the inverse of dispatch_eligible when the decision is available, and blocked/unknown when the health record is missing, a dispatch decision degrades or the runtime is unreachable.")
def get_scene_engine_status(scene_id: str, user: dict = Depends(get_current_user_or_api_key), repo: str = ""):
    """返回单个场景的引擎在线状态（需求中心弹窗选中场景时按需调用，1 场景 × M 节点）。

    节点来源与 with-pipeline 一致：DB 场景（get_scenes）优先，查不到回退
    get_pipeline_config（official 模板 / pipelines.json）。
    场景不存在时返回 all_offline=False（不拦创建入口）。
    """
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    from src.kernel.repo_key import to_repo_key

    # Issue #3508：健康提示功能自身不允许裸 500——配置读取/状态计算任一异常
    # 都降级为 2xx + {degraded, error}，前端据此展示可读错误 + 重试入口。
    _degraded = {"scene_id": scene_id, "offline_nodes": [], "unbound_nodes": [],
                 "low_score_nodes": [],
                 "degraded_nodes": [], "health_unavailable": True,
                 "engines": [], "sre_unbound": False, "all_offline": False,
                 "degraded": True, "error": "引擎健康状态查询失败，请稍后重试"}
    # P3（Issue #501 深审）：与 /scenes 列表同一会话级 repo 解析（#534），
    # 不再只认显式 repo 参数——避免无 repo 上下文时退化到全局作用域探测错库。
    try:
        repo_key = _resolve_scene_repo_key(repo, user)
    except HTTPException:
        # N4：越权/未绑定仓库是鉴权结论，不能被降级成 2xx {degraded}（会让跨仓拒绝无迹可循）
        raise
    except Exception as _re:
        log.warning(f"engine-status: resolve repo_key failed scene={scene_id}: {_re}")
        return dict(_degraded)
    try:
        # 单场景单行查询（DB-first，走 60s 场景配置缓存），不再全量拉场景列表
        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
    except Exception as _ge:
        log.warning(f"engine-status: get_pipeline_config failed scene={scene_id} repo={repo_key}: {_ge}")
        return dict(_degraded)
    # P1（Issue #501 深审）：get_pipeline_config 第 4 级兜底会静默回退
    # pipelines.json 的 default 场景——不存在的场景 id 会拿别人的节点探测，
    # 返回误导性 sre_unbound 警告。回退（fallback=True 或解析出的 scene_id
    # 与请求不一致）时按「场景不存在」处理：不标记、不拦创建入口。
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


# ===== Issue #1208 v3：selector 命中预览（前端与后端判定同源同尺）=====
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
    """Selector 命中预览：直接复用 selector_candidate_engines 判定（同源同尺）。

    返回 engines：{runtime_id(str): {hit, reason}}，reason ∈
    selector/role/offline/stale/scope/capability（空 selector 时不做约束，由前端全命中处理）。
    """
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


# ===== Scene Market API（场景市场）=====

def _scene_cat_icon(category_id: int, cat_map: dict | None = None) -> str:
    """分类 emoji 兜底图标（Issue #2761 性能）。

    列表页先用 ``list_scene_categories()`` 建一次 map 传进来，避免每行一次
    ``scene_category`` 单条查询（N+1）；map 未命中（例如停用分类）再回落到
    原单条查询，保持既有语义不变。
    """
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
    """解析场景图标为可访问的 URL 或 emoji。
    obs_icon_key 非空 → OBS 模式，动态生成签名 URL。
    icon 非空且是本地路径（/static/ 开头）→ 本地路径。
    icon 非空且是 emoji → 直接返回。
    都为空或 OBS 失败 → 查 scene_category 表拿分类 emoji 图标兜底
    （``cat_map`` 为该请求的预取分类表 id→分类 dict，省掉逐行查询）。
    """
    if obs_icon_key:
        try:
            from src.domains.runtime.public import get_storage
            storage = get_storage()
            if storage is not None:
                return storage.temporary_url(obs_icon_key)
        except Exception:
            pass
        # OBS 失败时先尝试 icon 字段（可能是有效的本地路径/emoji），再 emoji 兜底
        if icon:
            return icon
        return _scene_cat_icon(category_id, cat_map)
    if icon:
        return icon
    return _scene_cat_icon(category_id, cat_map)

def _scene_category_payload(cat_l1_id: int = 0, cat_l2_id: int = 0) -> dict:
    """分类路径 {l1, l2}（Issue #2761）。"""
    from src.domains.mgmt.user.db import category_path
    return category_path(int(cat_l1_id or 0), int(cat_l2_id or 0))


def _scene_tag_suggestions(name: str = "", description: str = "") -> list[str]:
    """规则型标签候选：仅返回真实命中项（最多 3 个）。"""
    return suggest_tags(name, description, candidates=(
        "开发", "运维", "测试", "部署", "自动化", "AI", "数据", "安全", "文档", "监控"))


def _normalize_scene_category(cat_l1_id: int, cat_l2_id: int) -> tuple[int, int]:
    """校验并归一化场景分类（Issue #2761）。

    统一口径见 `_category.normalize_category_pair`（与技能写路径共用）：
    - 一级/二级 ID 必须存在且层级正确（一级 level=1、二级 level=2）；
    - 二级必须属于所给一级（只给二级时由 parent_id 反推一级）。
    """
    from src.domains.mgmt.routes._category import normalize_category_pair
    return normalize_category_pair(cat_l1_id, cat_l2_id)


def _iter_scene_plugins(nodes: list) -> list[dict]:
    """场景节点声明的插件清单（Issue #5515）。

    复用 ``merge_plugin_scopes`` 的统一继承链口径：节点级多选 + Agent 类型种子
    默认（按节点 tag 读取 agent-description.json）合并去重，保留最高优先级来源。
    返回 ``[{"name": 插件名, "scope": "node"|"agent"}]``；采集异常由调用方兜底。
    """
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
    """查插件市场在架记录（Issue #5515）。

    返回 ``(market_id, market_status, display_name)``：market_status 为
    ``"listed"``（市场 ``status='active'`` 可安装）/``"unknown"``（市场未收录）。
    market_id 缺失为 None；市场表 id 为 TEXT（uuid）时按原值返回，数字 id 统一转 int。
    """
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
    """收集场景声明但未安装的插件清单（Issue #5515）。

    安装事实源 = ``grape_t_plugin_registry``（``get_plugin`` 含 disabled）：
    registry 无命中即缺件；命中但 ``disabled`` 不算缺件（与 #5490 口径一致）。
    市场表（``grape_t_plugin``，``status='active'``）在售补 ``market_id`` +
    ``market_status='listed'``，未收录为 ``unknown``。采集异常由调用方兜底 ``[]``，
    不阻塞 apply。
    """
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
    """收集场景插件中"凭据未配置"的协商清单（Issue #1089 挂点①，应用场景时弹凭据配置）。

    继承链合并生效（Issue #1089 验收3，A4 #1082 契约 seam）：
    - 插件集合 = merge_plugin_scopes(node=节点级多选, agent=Agent 类型种子默认
      （按节点 tag 读取 agent-description.json agent.plugins，挂点③）)，
      高优先级作用域标记来源；repo/personal 级插件声明源归 A4 #1082；
    - 凭据值 = resolve_plugin_credentials(name, personal=user_credentials
      provider=plugin:{name}) 键级覆盖合并（repo/agent/node 级凭据源暂无
      存储入口，缺省为空 → 等价个人级直取，为后续作用域来源预留统一合并点）。

    - 跨作用域/跨节点去重；未注册插件（插件市场未上架）视为软引用，不阻塞应用；
    - 逐字段对比插件 credentials 声明与合并后配置，给出 missing_fields
      （含可选字段，供弹窗完整展示）与 required_fields。
    """
    from src.domains.mgmt.user.db import get_credential
    from src.domains.mgmt.plugins.registry import get_plugin
    from src.domains.mgmt.plugins.resolver import resolve_plugin_credentials
    requirements = []
    for entry in _iter_scene_plugins(nodes):
        name = entry["name"]
        plugin = get_plugin(name, repo_key=repo_key, user_id=str(user_id or ""))
        if not plugin:
            continue  # 软引用：未注册插件不阻塞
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
    """nodes_json → 节点清单（Issue #6092 场景健康标记用；容错空值）。"""
    if isinstance(nodes_json, list):
        return [n for n in nodes_json if isinstance(n, dict)]
    try:
        nodes = json.loads(nodes_json) if nodes_json else []
    except Exception:
        return []
    return [n for n in nodes if isinstance(n, dict)]


def _parse_scene_skills(nodes_json: str) -> list[str]:
    """从 nodes_json 提取节点显示名列表（市场卡片环形图标签）。

    2026-12-28 用户拍板：环形图节点名与场景详情页一致——display_name 优先，
    缺省回落角色名（vod→Aligner 等，与前端 nodeDisplayName 同口径）；
    不再显示技能名（技能与节点同名时曾造成 vod/issue/... 的观感混乱）。
    """
    from src.kernel.agent_roles import to_role
    try:
        nodes = json.loads(nodes_json) if nodes_json else []
    except Exception:
        return []
    out = []
    for n in nodes:
        if not isinstance(n, dict) or n.get("enabled") is False:
            continue
        custom = str(n.get("display_name") or "").strip()
        if custom:
            out.append(custom)
            continue
        role = to_role(str(n.get("tag") or n.get("id") or "").strip())
        if role and role not in ("chat", "auto", "org"):
            out.append(role.capitalize())
    return out

@router.get("/market/categories", operation_id="scenes_market_categories", summary="List scene market categories", description="Scene categories ordered by order_num; only is_active=1.")
def list_scene_categories(user: dict = Depends(get_current_user_or_api_key)):
    """场景分类列表：保持旧一级列表（旧分类 tab），并附统一分类树（Issue #2761）。"""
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
    """场景市场列表：支持搜索 + 分类过滤 + 排序 + 精选过滤 + 分页 + scope 过滤。
    limit>0 时不分页（精选场景用），否则按 page/page_size 分页。
    scope: official / repo / org；空=普通市场（不返回 org 系统模板）。
    repo: scope=repo 时按 repo_key 过滤（owner/repo 格式）。
    """
    from src.domains.mgmt.user.db import (list_scene_market, batch_scene_liked,
                             batch_scene_repo_count, list_category_dict,
                             category_path_from_map, list_scene_categories)
    from src.kernel.repo_key import to_repo_key

    repo_key = ""
    if repo or scope in ("repo",):
        # 与 scenes 其余读端点同口径：tk_ 显式跨仓 403，缺省回落 token 绑定仓库
        repo_key = _resolve_scene_repo_key(repo or "", user)
    # Issue #6092 C：scope=repo 但无仓库上下文时 fail-closed 返回空，
    # 避免 list_scene_market 因 repo_key 为空而返回跨仓仓库场景。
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

    # 批量查 liked_by_me
    scene_ids = [s["id"] for s in scenes]
    liked_map = batch_scene_liked(user.get("id", 0), scene_ids)
    # 批量查 repo_count
    repo_count_map = batch_scene_repo_count(scene_ids)

    try:
        _cat_map = {c["id"]: c for c in list_category_dict("scene")}
    except Exception:
        _cat_map = {}
    # Issue #2761 性能：分类 emoji 兜底一次取全表，替代逐行 scene_category 单条查询（N+1）。
    try:
        _icon_map = {c["id"]: c for c in list_scene_categories()}
    except Exception:
        _icon_map = {}
    result = []
    for s in scenes:
        _nodes = _parse_scene_nodes(s.get("nodes_json"))
        # Issue #6092 B4：已应用仓库场景的引擎全离线可见标记（scene-market 徽标）。
        # 仅 scope=repo/显式 repo 的已应用场景有意义（官方模板无引擎绑定，不探测）；
        # 探测失败降级为不标记，不影响市场列表主路径。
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
            except Exception as _he:  # noqa: BLE001 - 健康标记失败不阻断列表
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
    # 精选场景按 admin 管理台设置的顺序排列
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
    """节点技能 id 的唯一取法（三档同名防覆盖，2026-11-13）。

    节点自带 skill_id 即用户实际选中的档位（#979 权威）；没有才回退 scene_skill_ref
    （老场景/老前端产物）。ref 表是按名字重建的，可能已被解析成别的档位，
    所以**不能**反过来用它覆盖节点上的 id。
    """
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
    """场景赞/踩入参（Issue #6577）：1=赞 / -1=踩 / 0=取消。"""

    value: int


class ScenePracticeRequest(BaseModel):
    """分享实践入参（Issue #6577，仅四项）。"""

    title: str = ""
    description: str = ""
    how: str = ""
    result: str = ""


class SceneWishRequest(BaseModel):
    """市场留言入参（Issue #6577）。"""

    scene_name: str = ""
    problem: str = ""
    expected_flow: str = ""
    contact: str = ""


class SceneCommentRequest(BaseModel):
    """场景评论入参（Issue #6780，纯文本）。"""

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


def _ensure_scene_readable(scene: dict, user: dict) -> None:
    """个人 Loop（scope=user）只对属主可见/可用。

    QA A9（PR #4659）：列表按属主过滤、编辑/删除有守卫，但按 market_id 的读/用入口
    （详情、应用、体验、评论、实践、赞踩）此前只按 id 取行——非属主可枚举 id 读取并
    应用他人的个人 Loop。这里统一收敛成一处守卫，非属主按「不存在」处理（404），
    不泄露该 id 是否存在。
    """
    if str((scene or {}).get("scope") or "") != "user":
        return
    if str((scene or {}).get("source_user_id") or "") != str((user or {}).get("id") or ""):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "SCENE_NOT_FOUND", "message": "场景不存在"})


def _load_scene_or_404(market_id: int):
    """Return the market scene row, raising the shared 404 when it is absent."""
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
    """市场留言：两条必填校验，落库 status=submitted。"""
    from src.domains.mgmt.user.db import create_scene_wish as _create
    scene_name = (payload.scene_name or "").strip()
    problem = (payload.problem or "").strip()
    expected_flow = (payload.expected_flow or "").strip()
    contact = (payload.contact or "").strip()
    if not scene_name:
        raise _scene_bad_request("想要的场景不能为空", "WISH_SCENE_NAME_REQUIRED")
    if not problem:
        raise _scene_bad_request("请说明要解决什么问题", "WISH_PROBLEM_REQUIRED")
    # QA B2（Issue #6583）：场景市场留言字段上限——当前为临时工作值，定案需实测收敛。
    # 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
    #   1. 取值来源：本批场景市场新增（Issue #6577），非既有配置迁移
    #   2. 上游约束：无——本服务自管校验参数
    #   3. 影响面：用户留言各字段长度上限（scene_name 60 / problem 2000 / expected_flow 2000 / contact 120）
    #   4. 回退路径：无 env 覆盖——改值须发版（校验在请求入口，非运行期可调）
    #   5. 定案证据：<undecided: 需要用户留言字段长度分布实测来收敛
    #      （上限过大库表膨胀/前端渲染慢，过小截断有效描述）>
    if len(scene_name) > 60 or len(problem) > 2000 or len(expected_flow) > 2000 \
            or len(contact) > 120:
        raise _scene_bad_request("内容过长", "WISH_TOO_LONG")
    wish = _create(user.get("id", 0), user.get("username") or "", scene_name,
                   problem, expected_flow, contact)
    # QA C3（Issue #6577）：场景市场留言是用户写操作——补审计（谁在何时提交了什么留言）。
    # contact 不落明文（只记是否提供），审计失败只告警不回滚（与 scene_node_skill_set 同口径）。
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
                         # QA B2（Issue #6583）：分页 page_size 上限 50——临时工作值，定案需实测。
                         # 五源注释见 docs/issue-6583/pending-values.md。
                         page_size: int = Query(default=10, ge=1, le=50),  # <undecided: pending-values>
                         user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import list_scene_practices as _list
    mid = _scene_id_or_4xx(market_id)
    _ensure_scene_readable(_load_scene_or_404(mid), user)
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
    _ensure_scene_readable(_load_scene_or_404(mid), user)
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
    # QA C3（Issue #6577）：场景实践分享是用户写操作——补审计（谁在何时为哪个场景分享了实践）。
    # 审计失败只告警不回滚（与 scene_node_skill_set 同口径）。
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
    """场景用户评论（Issue #6780）：默认最新在前，每页 20 条、上限 50。"""
    from src.domains.mgmt.user.db import list_scene_comments as _list
    mid = _scene_id_or_4xx(market_id)
    _ensure_scene_readable(_load_scene_or_404(mid), user)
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
    """发表场景评论（Issue #6780）：纯文本，限 1000 字，写审计。"""
    from src.domains.mgmt.user.db import create_scene_comment as _create
    mid = _scene_id_or_4xx(market_id)
    _ensure_scene_readable(_load_scene_or_404(mid), user)
    content = (payload.content or "").strip()
    if not content:
        raise _scene_bad_request("评论内容不能为空", "SCENE_COMMENT_EMPTY")
    if len(content) > _SCENE_COMMENT_MAX:
        raise _scene_bad_request(f"评论最多 {_SCENE_COMMENT_MAX} 字",
                                 "SCENE_COMMENT_TOO_LONG")
    name = (user.get("username") or user.get("display_name") or "用户")
    comment = _create(mid, user.get("id") or "", str(name)[:_SCENE_COMMENT_NAME_MAX],
                      content)
    # C3 非查询操作审计：评论发布留痕（detail 只记标识与字数，不落评论原文）。
    # 审计失败向上抛（与 skills.py:1607 skill_comment_posted 同口径），不得吞异常。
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
    _ensure_scene_readable(_load_scene_or_404(mid), user)
    if payload.value not in (1, -1, 0):
        raise _scene_bad_request("value 必须是 1 / -1 / 0", "REACTION_VALUE_INVALID")
    result = _set(mid, user.get("id", 0), payload.value)
    # QA C3（Issue #6577）：场景赞踩是用户写操作——补审计（谁在何时对哪个场景投了什么票）。
    # 审计失败只告警不回滚（与 scene_node_skill_set 同口径）。
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("scene_reaction", operator_id=user.get("id") or 0,
            detail={"scene_id": mid, "value": payload.value})
    except Exception as _ae:
        log.warning(f"scene_reaction audit failed (write kept): {_ae}")
    return result


@router.get("/market/{market_id}", operation_id="scenes_market_detail", summary="Get market scene detail", description="Scene market detail: full intro + skill chain + recommended template + used repo list.")
def get_scene_market_detail(market_id: str, user: dict = Depends(get_current_user_or_api_key)):
    """场景详情：完整介绍 + 技能链路详解 + 推荐模板 + 在用仓库列表

    Issue #5002：market_id 改由字符串自行解析——非法标识返回 400「场景标识无效」，
    合法但不存在返回 404，不再向用户暴露 Pydantic 422 校验明细。
    """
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
    _ensure_scene_readable(scene, user)

    # 解析 nodes_json，批量查 scene_skill_ref + skill 表（避免 N+1）
    skills_detail = []
    try:
        nodes = json.loads(scene["nodes_json"]) if scene["nodes_json"] else []
    except Exception:
        nodes = []
    # scene_skill_ref 归 mgmt 域（本地连接）；skill 归运行域（owner 连接）——分开取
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

    # 名字兜底：历史数据/首次同步竞态会让 scene_skill_ref 留下 skill_id=0，
    # 只按 id 查就整排判「已删除」，而技能其实还在。按名字（限定 official/repo 作用域）再查一次。
    skill_by_name = {}
    try:
        _need_names = [n.get("skill", "") for n in nodes
                       if n.get("skill") and not _pick_node_skill_id(n, ref_map)]
        if _need_names:
            for _n, _row in _rt_scenes.resolve_skills_by_names(_need_names).items():
                skill_by_name[_n] = _row
    except Exception as _e:  # 兜底失败只降级为旧行为
        log.warning(f"scenes_market_detail: skill name fallback failed: {_e}")

    # 组装结果（基于 scene_skill_ref 的 skill_id 精确查询）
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

    # 查 recommended_template 对应的模板信息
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
                    # S103/UC10：下发 source_platform——前端 scene-market.js 模板跳转
                    # 走 _repoWebHost(source_platform+':'+repo) 派生 host 的前提字段
                    "source_platform": tpl.get("source_platform", ""),
                    "source_repo": tpl.get("source_repo", ""),
                    "icon": tpl.get("icon", ""),
                }
        except Exception as e:
            log.warning(f"get_scene_market_detail: template lookup failed: {e}")

    # 查在用仓库列表 + 标记当前用户是否有权限访问
    repos = get_scene_repos(market_id)
    if repos and user.get("id"):
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_names = {r["full_name"] for r in get_user_repos(user["id"])}
        for r in repos:
            r["accessible"] = r.get("full_name", "") in user_repo_names
    else:
        for r in repos:
            r["accessible"] = False
    # 2026-11-30 read-scope：该端点改 dual 后，会话 token（tk_）只回自己可见的仓库条目——
    # 「哪些仓库用了这个模板」是跨租户信息，agent 排障不需要。
    if is_repo_session(user):
        repos = [r for r in repos if r.get("accessible")]

    # 分类名称
    cat = get_scene_category(scene["category_id"])
    category_name = cat["name"] if cat else ""

    # Issue #6577：场景介绍坏 JSON / 空串一律回空对象，前端据此不渲染介绍卡。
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
    """检查市场场景是否已应用到当前仓库。

    返回: {"applied": bool, "scene_name": str}
    """
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock

    if not owner or not repo:
        return {"applied": False, "scene_name": ""}

    # 2026-11-30 read-scope：与 scenes 其余读端点同口径（tk_ 跨仓 403 / 缺省回落绑定仓库）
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
    # 应用时把 Loop 的技能同步成仓库技能；默认不同步（与前端勾选默认一致），
    # 勾选后官方/个人技能都落成仓库技能并回绑节点
    sync_skills: bool = False

@router.post("/market/{market_id}/apply", operation_id="scenes_market_apply", summary="Apply market scene", description="Applies a market scene to the repo-level pipeline scene. Each application creates an independent repo-scoped scene with a fresh scene_id, so the same template can be applied multiple times in the same repo; only a duplicate scene name in the same repo returns 409. Scene names are owner-editable (falling back to the template display_name).")
@audited
def apply_market_scene(market_id: int, user: dict = Depends(require_no_session_token),
                       owner: str = "", repo: str = "", repo_key: str = "",
                       body: MarketApplyBody | None = None):
    """应用场景：从市场复制配置到仓库级 devops_pipeline_scene。

    - scope='repo'（方案 B：场景只与仓库关联，无 user 级）
    - 每次应用都创建独立的 custom-{uuid} 场景，应用后归用户所有；market_scene_id 仅作来源标记，不参与查重
    - 唯一冲突判定：同一仓库内已存在同名场景 → 409（应用弹窗可改名）
    - display_name 为空时回退模板 display_name，再回退模板 name
    """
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
    _ensure_scene_readable(scene, user)
    if (scene.get("scope") or "").lower() == "org":
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "ORG_SCENE_PROTECTED",
            "message": "组织流水线模板由组织 provisioning 自动创建，不能从场景市场应用",
        })

    # repo_key：优先用传入的（保留 provider 前缀），否则默认 gitcode:
    if not repo_key:
        repo_key = _resolve_repo_key(f"{owner}/{repo}")
    nodes_json = scene["nodes_json"]
    try:
        nodes = json.loads(nodes_json) if nodes_json else []
    except Exception:
        nodes = []

    # Issue #3789：模板里的显式 skill_id 可能属模板属仓（跨仓不可移植）或已失效，
    # 先清掉再校验，否则跨仓应用会按 id 判 owner 不一致直接 400。
    _rebase_scene_skill_ids(nodes, repo_key, f"market:{market_id}")

    # 应用时把 Loop 的技能同步为仓库技能（默认开）：官方/个人档技能先复制（或复用）成同名
    # 仓库技能并回绑节点——应用后的 Loop 用仓库技能，不再跟随官方市场更新；仍解析不到的
    # 才按原口径剥离为 skill_pending。
    _synced_skills: list[dict] = []
    if (body.sync_skills if body else False):
        _synced_skills = _sync_market_skills(
            nodes, repo_key, str(user.get("id") or ""), user)

    # Issue #4041：市场模板里的个人技能不跨仓携带——剥离为 skill_pending 并在回执列出。
    _stripped_personal = _strip_personal_skills(
        nodes, repo_key, f"market:{market_id}")
    _stripped_plugins = _strip_personal_plugins(
        nodes, repo_key, f"market:{market_id}", user.get("id") or "")

    # Issue #1758：应用市场模板前复核技能 scope——repo 级场景按名引用 user
    # 技能一律拒绝（含创建者本人），显式有效 skill_id 已在上一步剥离。
    _validate_scene_skill_scope(nodes, repo_key)
    # Issue #5461：应用前复核插件 scope——未安装/不在市场降级 plugin_pending，
    # user 档已在剥离阶段移除，残留冲突仍按 400 阻断。
    _validate_scene_plugin_scope(nodes, repo_key, user_id=user.get("id") or "")

    # 检查场景引用的 skill 是否都存在（基于 scene_skill_ref 的 skill_id 查 skill 表）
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
            # 绑定为 0（首次同步竞态 / 历史数据）时按名字兜底，否则整个场景永远无法应用；
            # 只认 official/repo，避免同名个人技能把「真实删除」洗白。
            _unresolved = [name for name, sid in ref_map.items() if not sid]
            if _unresolved:
                _live_names = _rt_scenes.skill_names_active_scoped(_unresolved)
                missing += [n for n in _unresolved if n not in _live_names]
            if missing:
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"场景引用了已删除的技能: {', '.join(sorted(missing))}，无法应用"})

    # weekly-09 决策（平台主人确认）：scope=repo 的场景每次应用都是一个全新场景
    # （custom-{uuid}），同一仓库基于同一模板创建多份自己的场景是正当需求，不能被
    # 幂等复用挡住（应用后场景归用户所有，可自由改名/改配置）。market_scene_id 仅作
    # 来源标记，不参与查重；唯一冲突判定是"仓库内同名场景"（见下）。

    # display_name 来源：用户输入（应用弹窗可编辑）→ 模板 display_name → 模板 name。
    # weekly-09：每次应用都弹窗让用户确认/改名；撞名 409 让用户改名重试。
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

    # 新建（scope='repo'）。
    # weekly-09：scene_id 不再用模板 name（扁平命名空间会互相覆盖/409 挡路），
    # 每次应用生成独立 custom-{uuid}，多个用户应用同一模板互不影响。
    # 绑定兜底：市场模板 nodes 里 skill_id 可能为 0，写入前按名字补全（作用域限定），
    # 否则派单/运行期按 id 解析会落空。
    try:
        def _node_skill_id(_n) -> int:
            """模板里的 skill_id 可能是非数字（脏数据），与 _pick_node_skill_id 同口径防护。"""
            try:
                return int(_n.get("skill_id") or 0)
            except (TypeError, ValueError):
                return 0

        _need = [n.get("skill", "") for n in (nodes or [])
                 if n.get("skill") and not _node_skill_id(n)]
        if _need:
            # Issue #4040：市场模板应用是场景名字通道，按名补全只认 repo→official
            # （allow_user=False），同名个人档不得被静默绑进仓库级模板。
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
    # Issue #3789：按目标 repo_key 解析并固化节点 skill_id（模板可能无 id / 带模板属仓 id），
    # 落库后派发以 id 为权威，不再回退名字降级。
    _persist_scene_skill_ids(nodes, repo_key, new_scene_id)
    db_id = create_custom_scene(
        scene_id=new_scene_id, name=display_name or new_scene_id,
        description=scene["description"] or "",
        repo_key=repo_key, nodes=nodes, onboarding=scene["onboarding"] or "repo-onboarding",
        created_by=user.get("username", ""), user_id=user.get("id") or 0)
    scene_id = new_scene_id
    # 回写 market_scene_id 关联（仅来源标记，不再参与幂等判断）
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE devops_pipeline_scene SET market_scene_id=? WHERE id=?", (market_id, db_id))
            db.commit()
            log.info(f"apply_market_scene: UPDATE market_scene_id={market_id} WHERE id={db_id}, rowcount={c.rowcount}")
    except Exception as _e:
        log.warning(f"apply_market_scene: link market_scene_id failed: {_e}")

    # 合并预置自定义参数（Issue #246）：仅追加缺失项，不覆盖用户已有配置
    try:
        _merge_preset_custom_fields(scene_id, repo_key, scene.get("preset_custom_fields", "[]"))
    except Exception as _e:
        log.warning(f"apply_market_scene: merge preset custom fields failed: {_e}")

    log.info(f"Market scene applied: market_id={market_id}, scene_id={scene_id}, repo={repo_key}")
    # Issue #1089 挂点①：应用市场场景时按模板 nodes.plugins 协商插件凭据
    try:
        credential_required = _collect_plugin_credential_requirements(
            nodes, user.get("id", 0), repo_key=repo_key)
    except Exception as _e:
        log.warning(f"apply_market_scene: collect plugin credential requirements failed: {_e}")
        credential_required = []
    # Issue #5515：节点声明但未安装的插件清单（采集异常兜底 []，不阻塞 apply）
    try:
        missing_plugins = _collect_missing_plugins(nodes)
    except Exception as _e:
        log.warning(f"apply_market_scene: collect missing plugins failed: {_e}")
        missing_plugins = []
    return {"message": f"场景 '{scene['display_name']}' 已创建", "scene_id": scene_id,
            "credential_required": credential_required,
            "missing_plugins": missing_plugins,
            "cleared_skills": _stripped_personal,
            "cleared_plugins": _stripped_plugins,
            "synced_skills": _synced_skills}

@router.get("/market/{market_id}/experience-check", operation_id="scenes_market_experience_check", summary="Market scene experience pre-check", description="Pre-check before experiencing: {repo_exists, scene_applied, full_name, scene_name}.")
def check_market_scene_experience(market_id: int, user: dict = Depends(get_current_user_or_api_key)):
    """体验前检查：项目仓库是否已存在 + 是否已应用过此场景。

    返回: {"repo_exists": bool, "scene_applied": bool, "full_name": str, "scene_name": str}
    """
    from src.domains.mgmt.user.db import get_scene_market_by_id
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.routes.templates import _find_template

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    _ensure_scene_readable(scene, user)

    if not scene["recommended_template"]:
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}

    tpl_ctx = _find_template(scene["recommended_template"])
    if not tpl_ctx:
        return {"repo_exists": False, "scene_applied": False, "full_name": "", "scene_name": ""}

    tpl = tpl_ctx["template"]
    repo_name = tpl.get("default_repo_name", tpl.get("id", ""))

    # Issue #343 修复: 不吞 401 异常——token 过期时正确抛给前端，不返回假数据
    # 卡驱动：平台 = 卡目录 ∩ 已绑定平台（login_provider 优先），
    # login 走 create_provider(p).get_user_login（无平台名分支）。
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

    # 2026-11-30 read-scope：会话（tk_/tko_）体检的是**自己绑定的仓库**，不是模板默认仓；
    # 用模板仓名去解析会让 agent 恒被判越权（N5）。非会话维持原有推导语义。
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
        # 仓库是否已托管
        c.execute("SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
        if c.fetchone():
            repo_exists = True
        else:
            # user_repos 里有记录也算已存在
            c.execute(
                "SELECT 1 FROM user_repos WHERE user_id=? AND owner=? AND name=? LIMIT 1",
                (user_id, user_login, repo_name),
            )
            if c.fetchone():
                repo_exists = True

        # 该仓库是否已应用过此市场场景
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
    """体验场景：基于场景关联的推荐模板创建/复用项目并应用场景。

    流程：
    1. 查 scene_market 拿 recommended_template + nodes_json + onboarding
    2. 查模板的 default_repo_name + 用户的平台 login（卡目录 ∩ 绑定平台）
    3. 查 user_repos 里是否已有 {平台 login}/{default_repo_name}
       - 已有仓库 → 检查是否已托管，未托管则先托管
       - 没有仓库 → 调 create_from_template 创建+托管
    4. 创建/复用用户级 devops_pipeline_scene（scope='user', scene_id=custom-{uuid}）
    5. 调 apply_scene 应用场景配置到仓库的 agent_session
    6. 返回 {full_name, scene_id, already_exists, message}

    P1-C (Issue #357): External HTTP calls run in thread pool with 10s timeout
    to prevent 124s single-request queue blocking. 平台 login 走 with_oauth_token（预刷新语义不变）。
    """
    import asyncio
    import uuid
    from src.domains.mgmt.user.db import get_scene_market_by_id
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.routes.templates import _find_template

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    _ensure_scene_readable(scene, user)

    if not scene["recommended_template"]:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "该场景暂无体验模板，无法体验"})

    # 拿模板的 default_repo_name
    tpl_ctx = _find_template(scene["recommended_template"])
    if not tpl_ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{scene['recommended_template']}' 不存在"})
    tpl = tpl_ctx["template"]
    repo_name = tpl.get("default_repo_name", tpl.get("id", ""))

    # 拿用户的平台 login（卡驱动：平台 = 卡目录 ∩ 已绑定平台，login_provider 优先）
    # P1-1 返工：login 为空按 (401) 抛错，让 with_oauth_token 触发刷新重试。
    # P1-C: Run in thread pool with 10s timeout to avoid blocking event loop.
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
        # P3 小项二：身份缺失是客户端状态问题（无可用平台身份），非网关/上游故障
        # ——语义纠正为 409 MISSING_IDENTITY 并附明确指引；上游真故障仍走 502 分支。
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
    # 托管结果显式回传：host 失败不再被吞成"成功"，前端据此提示并可重新托管
    hosted = False
    host_error = ""

    # 查 managed_repos 里是否已托管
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
        # 已托管 → 直接复用
        already_exists = True
        hosted = True
    elif repo_in_user_repos:
        # 仓库已存在（user_repos 有记录）但未托管 → 直接托管
        already_exists = True
        try:
            from src.domains.mgmt.routes.repos import RepoAction, host_repo
            host_repo(RepoAction(full_name=full_name), user)
            hosted = True
        except Exception as e:
            host_error = _host_error_message(e)
            log.warning(f"experience_market_scene: host_repo failed (non-fatal): {e}")
    else:
        # 仓库不存在 → 调 create_from_template（建仓库+推代码+托管）
        # 如果仓库在 GitCode 上存在但 user_repos 未同步，push 可能失败——不视为致命错误
        # P1-C (#357): Wrap external HTTP call with timeout (create_from_template is
        # async but internally calls blocking GitCode API; the timeout caps total
        # wait). #862: raised 30s -> 45s, full pipeline measures ~30s and trips
        # the old gate; see EXPERIENCE_TEMPLATE_CREATE_TIMEOUT above.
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
            # 仓库已存在有内容 / 源模板不存在 / push 失败 → 仓库已创建，继续托管+应用场景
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

    # 创建/复用仓库级 devops_pipeline_scene（只与仓库关联，方案 B）
    # 幂等：同一仓库同一市场场景不重复创建（按 market_scene_id + repo_key 查重）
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
    # Issue #3789：模板带的显式 skill_id 可能属模板属仓/已失效，先清掉再由下方按目标
    # repo_key 重新解析固化，避免跨仓体验时按 id 判 owner 不一致 400。
    _rebase_scene_skill_ids(nodes, experience_repo_key, f"market:{market_id}")
    # Issue #4041：体验市场模板同样不携带他人个人技能，剥离回执随响应返回。
    _stripped_personal = _strip_personal_skills(
        nodes, experience_repo_key, f"market:{market_id}")
    _stripped_plugins = _strip_personal_plugins(
        nodes, experience_repo_key, f"market:{market_id}", user.get("id") or "")
    # Issue #5461：体验路径同样按单一判官复核插件 scope（未安装降级 plugin_pending）。
    _validate_scene_plugin_scope(
        nodes, experience_repo_key, user_id=user.get("id") or "")
    nodes_json_str = json.dumps(nodes, ensure_ascii=False)

    # display_name 查重：仓库内不能有同名场景（排除自己）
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
        # 已有 repo 场景 → 更新
        scene_id = existing_scene_id
        # Issue #3789：按目标 repo_key 解析并固化节点 skill_id（派发以 id 为权威）
        _persist_scene_skill_ids(nodes, experience_repo_key, scene_id)
        from src.domains.mgmt.pipeline_config import update_custom_scene
        update_custom_scene(
            scene_id=scene_id, repo_key=experience_repo_key, nodes=nodes,
            name=scene["display_name"], description=scene["description"],
            user_id=user.get("id") or 0,
        )
    else:
        # 不存在 → 新建
        scene_id = str(uuid.uuid4())
        # Issue #3789：新建场景同样先固化 skill_id（模板无 id 时不再 name_degraded）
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
        # Host 失败不再静默：显式告知仓库已创建但未托管，可到仓库管理页重新托管
        _reason = host_error or "未知原因"
        # create_from_template 的 host_warning 自带「托管配置失败：」前缀，避免二次包装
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
    """场景点赞 toggle：已赞→取消，未赞→点赞"""
    from src.domains.mgmt.user.db import toggle_scene_like as _toggle, get_scene_market_by_id

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    _ensure_scene_readable(scene, user)

    liked, like_count = _toggle(user.get("id", 0), market_id)
    return {"liked": liked, "like_count": like_count}

class CreateBranchRequest(BaseModel):
    """建分支入参（Issue #3922）。

    - ``branch_name``：只收**分支名**（不收 ``refs/heads/x`` 全 ref）；非法即
      400 ``INVALID_BRANCH_NAME``（field=branch_name）。
    - ``refs``：来源分支名**或提交 SHA**（commit-ish），默认 ``main``；非法即
      400 ``INVALID_SOURCE_REF``（field=refs）。
    """

    branch_name: str
    refs: str = "main"

def _normalize_owner_repo(owner: str, repo: str) -> tuple[str, str]:
    """清洗路径参数中的 provider 前缀污染（如 owner="github:foo"）。

    to_repo_key 对已带冒号的串幂等返回，会掩盖污染并让 DB 查询
    "碰巧"命中；必须在拼外部 API URL 前把前缀剥掉。
    """
    # 前缀集由平台卡目录派生（strip_provider_prefix）——gitee/gitlab 等新平台
    # 与存量双平台同口径，禁止平台名字面量枚举
    from src.kernel.repo_key import strip_provider_prefix
    return strip_provider_prefix(owner), repo

def _detect_repo_provider(owner: str, repo: str) -> str:
    """判断 owner/repo 属于哪个平台：managed_repos 事实源 → user_repos 无歧义命中。

    平台集合唯一权威 = 仓库平台卡目录（list_vcs_platforms），不再按
    gitcode/github 双前缀硬编码（gitee/gitlab 仓同样可判定）。

    两轮干净结构（2026-10-24 修复，生产 github 同名碰撞事故）：
    - 第一轮**只查 managed_repos**（平台托管事实源），全部在册平台都查，命中即返回；
    - 第二轮才查 user_repos，且**同名冲突（多平台都有用户绑定记录）时不返回、
      回退卡目录首个平台**——用户绑定记录没有资格裁决平台归属的歧义。

    旧实现按 provider 外层循环、managed/user 内层交错，导致"user_repos 里 github: 同名
    记录"压过"managed_repos 里 gitcode: 记录"：GitHub 上存在别人建的同名仓（只有一个
    main 分支）时，分支下拉只显示 main。实测（生产 grape-dev/grape，2026-10-24）：
    GitCode 侧 133 个分支被误判成 GitHub 仓库后只剩 main。
    """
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

    # 第一轮：managed_repos（托管事实源，查到即返回）
    for prov in _provs:
        rk = to_repo_key(f"{owner}/{repo}", provider=prov)
        if _hit("managed_repos", rk):
            return prov

    # 第二轮：user_repos（仅无歧义时采用；同名冲突回退卡目录首个平台）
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
                       user: dict = Depends(require_no_session_token),
                       request: Request = None):
    """列出仓库所有分支（供高级选项工作分支选择）

    provider/repo_key（可选，2026-10-24 新增）：显式指定平台，跳过猜测逻辑。
    前端托管仓场景应直接传（/repos/managed 返回的 repo_key 自带前缀）。
    Issue #542：TTL 缓存 90s（分支变更低频），refresh=1 强制穿透；仅缓存成功结果。
    """
    from src.kernel.repo_key import parse_repo_key

    owner, repo = _normalize_owner_repo(owner, repo)
    if repo_key:
        # repo_key 优先：自带前缀，直接解析（S85/D60③：统一走 parse_repo_key，
        # 原内联三元把 gitee:/gitlab: 仓折叠成 gitcode）
        _prov = parse_repo_key(repo_key)[0]
        provider = provider or _prov
    # 显式 provider：平台卡在册即采信（不再被双平台白名单打回猜测逻辑，
    # gitee/gitlab 显式传参生效）；否则按托管事实源判定。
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

    # Issue #542：缓存命中直接返回（不穿透外部 API；响应附 cached 标记）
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
    # R12.13: get_repo_token_with_refresh（路径 B 仓库返回用户 token，不会 403）
    token = get_repo_token_with_refresh(_rk) or ""
    if not token:
        _local_fixture = False
        if request is not None and request.client is not None:
            if request.client.host in {"127.0.0.1", "::1"} and request.url.hostname in {"127.0.0.1", "localhost"}:
                from src.kernel.mysql_compat import get_db_backend
                from src.kernel.security_config import is_production
                _local_fixture = not is_production() and get_db_backend() == "sqlite"
        if _local_fixture:
            payload = {
                "branches": [
                    {"name": "main", "protected": True},
                    {"name": "develop", "protected": False},
                    {"name": "feature/loop-edit-demo", "protected": False},
                ],
                "truncated": False,
            }
            return {**payload, "cached": False}
        raise HTTPException(status_code=503, detail={"code": 503, "message": f"{_pname} Bot Token 未配置，无法查询分支"})

    # 卡驱动（VcsApiClient）：dialect 决定路径（gitlab 走 /projects/{o}%2F{r}/repository/branches），
    # api_base/api_auth 来自平台卡；不再有"非 github ⇒ gitcode.com/api/v5"的分叉。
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
    """在仓库中创建新分支

    provider/repo_key（可选，2026-10-24 新增）：显式指定平台，跳过猜测逻辑。
    """
    from src.kernel.repo_key import parse_repo_key

    owner, repo = _normalize_owner_repo(owner, repo)
    if repo_key:
        # S85/D60③：统一走 parse_repo_key（原内联三元折叠非 gitcode 平台）
        _prov = parse_repo_key(repo_key)[0]
        provider = provider or _prov
    # 显式 provider：平台卡在册即采信（不再被双平台白名单打回猜测逻辑，
    # gitee/gitlab 显式传参生效）；否则按托管事实源判定。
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

    # Issue #3922：ref 规则前置校验——非法分支名在服务端短路（不取凭据、不触达上游），
    # 返回 400 + 可操作原因；否则上游 400（输入非法）会被误映射成 502「服务不可用」。
    _branch_name = body.branch_name.strip()
    _invalid_ref = validate_branch_name(_branch_name)
    if _invalid_ref:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_BRANCH_NAME",
            "message": _invalid_ref,
            "field": "branch_name",
        })

    # Issue #3922：来源 ref（refs，默认 main）走同一套 ref 规则（提交 SHA 除外），
    # 避免非法来源分支只靠上游 4xx 兜底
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
    # Issue #7037 D2：建场景分支会写仓，凭据不完整先拒绝（管理员可 force）。
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete as _require_repo_creds,
    )
    _require_repo_creds(_rk, "创建仓库分支", user,
                        allow_incomplete_credentials=bool(force))
    # R12.13: get_repo_token_with_refresh（路径 B 仓库返回用户 token，不会 403）
    token = get_repo_token_with_refresh(_rk) or ""
    if not token:
        raise HTTPException(status_code=503, detail={"code": 503, "message": f"{_pname} Bot Token 未配置，无法创建分支"})

    # 卡驱动（VcsApiClient.create_branch）：gitlab /projects 形态、refs_sha 形态、
    # form 形态全部由卡能力位（dialect / branch_create_form）决定。
    _client = VcsApiClient(provider, token, owner, repo)
    # Issue #4169/#3922：上游错误单点分流——404/401/403 不折叠成 502，409/422 仍 409，
    # 其余 4xx 逐档透传（可读原因经脱敏），仅 5xx/传输异常映射 502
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
    # Issue #542：建分支成功后失效 branches 缓存（新分支立即可见）
    _branches_cache_invalidate(owner, repo)
    return {"name": _branch_name, "message": "分支已创建"}


class CreateMarketSceneRequest(BaseModel):
    name: str
    display_name: str = ""
    description: str = ""
    scope: str = "repo"  # repo
    nodes: list = []
    icon: str = ""
    obs_icon_key: str = ""
    file_id: int = 0  # uploaded_files 表 id（图标临时文件）
    category_id: int = 1
    cat_l1_id: int = 0
    cat_l2_id: int = 0
    tags: Optional[list] = None
    recommended_template: str = ""
    linked_repos: list = []  # [{repo_key, branch}] 关联仓库（跨仓库协同开发）

@router.post("/market", operation_id="scenes_market_create", summary="Create market scene", description="Creates a user custom scene in scene_market. scope=repo: repo scene visible to all repo users.")
@audited
def create_market_scene(body: CreateMarketSceneRequest, user: dict = Depends(require_no_session_token),
                        repo: str = ""):
    """创建用户自定义场景（写入 scene_market 表）。

    scope=repo: 仓库场景（仓库所有用户可见）
    """
    import uuid as _uuid
    from src.domains.mgmt.user.db import (create_scene_market, commit_uploaded_file,
                             delete_uploaded_file, get_uploaded_file)
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.public import get_storage

    if body.scope not in ("repo",):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 repo"})

    # 获取 repo_key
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

    # 校验 name 是否重复
    from src.domains.mgmt.user.db import check_scene_name_exists
    if len(body.name) > 40:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景标识不能超过40个字符"})
    if len(body.display_name) > 40:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "场景名称不能超过40个字符"})
    if check_scene_name_exists(name=body.name, scope=body.scope, repo_key=repo_key):
        raise HTTPException(status_code=409, detail={"code": 409, "message": f"场景 '{body.name}' 已存在"})

    # Issue #955：市场场景写侧同样校验节点 id 角色枚举（market apply 会拷贝
    # 节点进 repo 场景，不能留脏数据入库通道）
    _validate_scene_node_roles(body.nodes)
    _validate_scene_node_artifacts(body.nodes)  # Issue #4362：artifacts 声明严格校验（重复 key 400）

    # Issue #1564 R1：市场模板为全仓共享配置，**按名**引用 user scope 一律拒绝（含创建者本人）；
    # Issue #4041：显式有效 skill_id 的 user 技能放行，应用/复制时由 _strip_personal_skills 剥离。
    _validate_scene_skill_scope(body.nodes, repo_key)
    # Issue #3789：保存时解析并固化节点 skill_id（此时市场行尚未插入，场景标识留空）
    _persist_scene_skill_ids(body.nodes, repo_key, "")

    # Issue #2761：一/二级分类必须存在且层级匹配（二级归属一级）
    cat_l1_id, cat_l2_id = _normalize_scene_category(body.cat_l1_id, body.cat_l2_id)

    # Issue #3914 E：存名必存 id（市场模板 scope 强制 repo → user_id=0）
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

    # 架构守护 C3（第2轮）：市场模板是全仓共享配置，显式个人技能绑定同样必须留审计痕。
    _audit_scene_user_skill_bindings(body.nodes, repo_key, f"market:{market_id}", user)

    # 图标文件落定：临时 key → 正式 key
    if body.file_id:
        final_icon, final_obs_key = _finalize_scene_icon(body.file_id, market_id, body.obs_icon_key, user)
        # 更新 scene_market 的 icon 为正式路径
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

    # 重建 scene_skill_ref（仓库场景也需要）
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
    # 自定义 Loop 介绍；可写槽位见 INTRO_SLOTS（适用范围/配置要求/产出说明/人工评审点），
    # 空 dict=不修改；其它键在落库前被白名单丢弃
    intro: Optional[dict] = None
    nodes: list = []
    icon: str = ""
    obs_icon_key: str = ""
    file_id: int = 0  # 新上传的图标临时文件 id（0=未更换图标）
    category_id: int = 0
    cat_l1_id: int = 0
    cat_l2_id: int = 0
    clear_category: bool = False  # Issue #2761：显式清空一/二级分类
    tags: Optional[list] = None
    recommended_template: str = ""
    linked_repos: list = []  # [{repo_key, branch}] 关联仓库（跨仓库协同开发）

@router.put("/market/{market_id}", operation_id="scenes_market_update", summary="Update market scene", description="Updates a custom market scene (scope != official).")
@audited
def update_market_scene(market_id: int, body: UpdateMarketSceneRequest,
                        user: dict = Depends(require_no_session_token)):
    """更新用户自定义场景（source != 'official'）。"""
    from src.domains.mgmt.user.db import (update_scene_market, get_scene_market_by_id,
                             delete_uploaded_file, get_uploaded_files_by_ref)

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    if scene.get("source") == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方/系统场景不可编辑"})
    _require_personal_scene_owner(scene, user, "编辑")

    _require_market_scene_owner(user, scene, "编辑")

    # Issue #955：市场场景更新同样校验节点 id 角色枚举（与 create 口径一致）
    if body.nodes:
        _validate_scene_node_roles(body.nodes)
        _validate_scene_node_artifacts(body.nodes)  # Issue #4362：artifacts 声明严格校验（重复 key 400）

    # Issue #1564 R1：市场模板保存**按名**引用 user scope 一律拒绝（含创建者本人）；
    # Issue #4041：显式有效 skill_id 的 user 技能放行，应用/复制时剥离。
    # update 无 repo 入参，repo_key 取市场行自身归属。
    if body.nodes:
        _validate_scene_skill_scope(body.nodes, scene.get("repo_key", ""))
        # Issue #3789：保存时解析并固化节点 skill_id（场景标识用 market:{id}，便于排障定位）
        _persist_scene_skill_ids(body.nodes, scene.get("repo_key", ""),
                                 f"market:{market_id}")
        # 架构守护 C3（第2轮）：市场模板保存写入个人技能绑定同样落审计（与仓库级两入口同口径）。
        _audit_scene_user_skill_bindings(body.nodes, scene.get("repo_key", ""),
                                         f"market:{market_id}", user)

    # Issue #3914 E：存名必存 id（沿用市场行自身 repo_key / scope；update 无 repo 入参）
    from src.domains.mgmt.pipeline_config import fill_scene_nodes_skill_id as _fill_scene_skill_ids_u
    nodes_json = (json.dumps(
        _fill_scene_skill_ids_u(body.nodes, scene.get("repo_key", "") or ""),
        ensure_ascii=False) if body.nodes else "")
    # 自定义 Loop 介绍：只写非空槽位；显式传空 dict 视为清空（改回市场默认介绍）
    intro_json: str | None = None
    if body.intro is not None:
        # 槽位白名单走注册表（CS1-11）：只收前端可编辑的四段，避免游离子段写回
        _slots = {k: str(body.intro.get(k) or "").strip()
                  for k in INTRO_SLOTS if isinstance(body.intro, dict)}
        intro_json = json.dumps({k: v for k, v in _slots.items() if v}, ensure_ascii=False) \
            if any(_slots.values()) else ""

    # 图标文件落定
    if body.file_id:
        # 删除旧图标文件
        old_files = get_uploaded_files_by_ref("scene_market", market_id)
        for old_f in old_files:
            if old_f.get("file_type") == "scene_icon":
                _delete_scene_icon_file(delete_uploaded_file(old_f["id"]))
        # _finalize_scene_icon 只做文件操作，返回正式路径
        final_icon, final_obs_key = _finalize_scene_icon(body.file_id, market_id, body.obs_icon_key, user)
        body.icon = final_icon
        body.obs_icon_key = final_obs_key

    # name 变更时校验重复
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

    # Issue #2761：分类校验（存在 + 二级归属一级）；clear_category 显式清空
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
        intro_override=intro_json,
    )
    if not success:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在或无更新"})

    # 重建 scene_skill_ref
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
    """硬删除用户自定义场景（source != 'official'）。"""
    from src.domains.mgmt.user.db import (delete_scene_market, get_scene_market_by_id,
                             delete_uploaded_file, get_uploaded_files_by_ref)

    scene = get_scene_market_by_id(market_id)
    if not scene:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "场景不存在"})
    if scene.get("source") == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方/系统场景不可删除"})
    _require_personal_scene_owner(scene, user, "删除")
    _require_market_scene_owner(user, scene, "删除")

    # 删除关联的图标文件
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
    """检查场景名称是否重复（同 scope 同用户同仓库下名称唯一）。"""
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

@router.post("/market/icon-upload", operation_id="scenes_market_icon_upload", summary="Upload scene icon", description="Uploads a scene icon (temporary file). Allowed jpg/png/webp/gif <= 2MB. Returns {file_id, icon, obs_icon_key}.")
@audited
async def upload_scene_icon(file: UploadFile = File(...),
                            user: dict = Depends(require_no_session_token)):
    """上传场景图标（临时文件，保存时落定）。

    限制：格式 jpg/png/webp/gif，大小 ≤ 2MB。
    返回 {file_id, icon, obs_icon_key}。
    """
    import uuid as _uuid
    from src.domains.mgmt.user.db import insert_uploaded_file
    from src.domains.runtime.public import get_storage
    from src.domains.runtime.storage.upload_guard import validate_upload

    allowed_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
    content_type = file.content_type or ""
    filename = file.filename or ""

    content = await file.read()
    ext = validate_upload(filename, content_type, content, allowed_exts,
                          max_size=2 * 1024 * 1024, label="图标文件")

    # 生成临时 key
    tmp_uuid = _uuid.uuid4().hex[:12]
    file_key = f"scene-icons/tmp-{tmp_uuid}{ext}"

    storage = get_storage()
    if storage:
        # OBS 模式
        storage.save_bytes(file_key, content)
        icon_url = storage.temporary_url(file_key)
        obs_icon_key = file_key
    else:
        # 非 OBS 模式：写本地
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
        os.makedirs(static_dir, exist_ok=True)
        local_path = os.path.join(static_dir, f"tmp-{tmp_uuid}{ext}")
        with open(local_path, "wb") as f:
            f.write(content)
        icon_url = f"/static/uploads/scene-icons/tmp-{tmp_uuid}{ext}"
        obs_icon_key = ""

    # 插入 uploaded_files 记录
    file_id = insert_uploaded_file(
        file_key=file_key, original_name=filename,
        file_size=len(content), mime_type=content_type,
        file_type="scene_icon", created_by=user.get("username", ""),
    )

    return {"file_id": file_id, "icon": icon_url, "obs_icon_key": obs_icon_key}

def _finalize_scene_icon(file_id: int, market_id: int, obs_icon_key: str, user: dict) -> tuple:
    """将临时图标文件落定为正式文件（重命名 key + 更新 uploaded_files + 更新 scene_market icon 字段）。"""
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
        # OBS 模式：copy 到正式 key + 删临时 key
        try:
            content = storage.read_bytes(old_key)
            if content:
                storage.save_bytes(new_key, content)
                storage.delete_object(old_key)
        except Exception as e:
            log.warning(f"Scene icon finalize (OBS): {e}")
        # 更新 scene_market 的 icon 和 obs_icon_key
        final_icon = storage.temporary_url(new_key) if hasattr(storage, 'temporary_url') else ""
        final_obs_key = new_key
    else:
        # 非 OBS 模式：重命名本地文件
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
        old_path = os.path.join(static_dir, os.path.basename(old_key))
        new_path = os.path.join(static_dir, f"{market_id}{ext}")
        try:
            if os.path.exists(old_path):
                os.rename(old_path, new_path)
        except Exception as e:
            log.warning(f"Scene icon finalize (local): {e}")
        # 更新 scene_market 的 icon 为正式本地路径
        final_icon = f"/static/uploads/scene-icons/{market_id}{ext}"
        final_obs_key = ""

    commit_uploaded_file(file_id, "scene_market", market_id)

    # 返回正式路径，由调用方设置到 body 让 update_scene_market 统一更新
    return final_icon, final_obs_key

def _delete_scene_icon_file(file_key: str):
    """删除图标物理文件（OBS 或本地）。"""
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
        # 非 OBS 模式
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
        local_path = os.path.join(static_dir, os.path.basename(file_key))
        try:
            if os.path.exists(local_path):
                os.remove(local_path)
        except Exception as e:
            log.warning(f"Scene icon delete (local): {e}")

@router.get("/skill-scope-audit", operation_id="scenes_skill_scope_audit", summary="Audit scene skill scope", description="Read-only audit (Issue #1564/#1721): scans active repo scenes and reports nodes whose skill scope conflicts (user-scope skills referenced by repo-shared scenes). Accepts session token (tk_) restricted to its bound repo, read-only. Returns violations[{scene_id,scene_name,node_id,node_tag,skill,actual_scope,expected_scope,suggested_skills}] plus summary counts; never writes.")
def audit_scene_skill_scope(repo: str = "", limit: int = Query(default=200, ge=1, le=1000),
                            user: dict = Depends(get_current_user_or_api_key)):
    """存量场景技能 scope 只读体检（Issue #1564 R5 / #1721）。

    遍历该仓库 is_active=1 的 devops_pipeline_scene，逐节点校验技能 scope，
    输出冲突清单与汇总计数。只读，不改写任何数据；维护者可按清单逐个修正。
    审计口径（#4041 后）：user 档**按名**引用计冲突（隐式漂移）；节点显式携带有效
    user skill_id 属合法显式绑定（保存/派发放行），仅在审计中列出供人工复核。
    他人应用/派发时必然无法解析。

    Issue #1721：允许会话级 token（tk_）只读体检——限定其绑定 repo_key，
    显式指向其它仓库一律 403；API Key / JWT 维持既有语义。
    """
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
            # 仅对旧库缺 display_name 列做定向兜底；其余 DB 异常照常上抛，避免被吞成空结果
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
            # Issue #6499：告警清单透出根因与修复路径，管理页可直接触发批量修复。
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
    """存量场景技能 scope 批量修复（Issue #6499）。

    与只读体检同源（``_collect_scene_skill_scope_violations``）；默认 ``unbind``
    清空不匹配引用并把原名写入 ``skill_pending``，``copy`` 先尝试把个人技能复制为
    仓库技能再保留引用。环境类冲突（scope_lookup_error 等）不自动改写。

    写端点与 create/update scene 同口径：``require_no_session_token`` 拒绝会话级
    token（tk_/tko_），并要求调用者托管本次操作的仓库——否则任一组织成员可对任意
    仓库场景执行批量 unbind/复制（破坏性跨仓写入）。
    """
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
    # C3 审计（Issue #6499）：dry_run 不落审计；实际写操作须留痕。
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


def _resolve_detect_scene_scope(scene_id: str, repo: str, user: dict) -> str:
    """detect 创建与轮询共用的场景作用域解析（tk_ 会话 / grape_ Key 同口径）。"""
    from src.api.deps import check_repo_access

    repo_key = _resolve_scene_repo_key(repo, user)
    if not repo_key and not is_repo_session(user):
        repo_key = _scene_repo_key_for_scene(scene_id)
        if not repo_key:
            raise _scene_error("scene_not_found", "场景不存在")
    if repo_key:
        check_repo_access(user, repo_key)
    if not _scene_row_exists(scene_id, repo_key):
        if _scene_row_exists_in_other_repo(scene_id, repo_key):
            raise _scene_error("scene_forbidden", "场景不属于当前仓库")
        raise _scene_error("scene_not_found", "场景不存在")
    return repo_key


@router.post("/{scene_id}/custom-env/detect",
             operation_id="scenes_custom_env_detect",
             summary="Detect custom env vars from bound skills",
             description="AI-assisted detection: read each node's SKILL.md, recall candidate variables by rules, "
                         "then let the platform LLM decide which ones a user must fill in scene custom config. "
                         "Returns 202 {job_id, status, ttl_seconds, route:{method, path, query}} where route "
                         "points at the poll endpoint. Read-only; result cached by skill content hash.")
@audited
def detect_scene_custom_env(scene_id: str, repo: str = "",
                            lang: str = Query(default="zh", description="提示语言：zh | en"),
                            user: dict = Depends(get_current_user_or_api_key)):
    """启动「配置项智能识别」任务，立即返回 job_id（A4：不受模型调用阻塞）。"""
    repo_key = _resolve_detect_scene_scope(scene_id, repo, user)
    job_id = _start_detect_job(scene_id, repo_key, user.get("id"), lang,
                               owner_user_id=user.get("id"),
                               principal=principal_key(user))
    from urllib.parse import quote
    _path = (f"/api/scenes/{quote(str(scene_id), safe='')}/custom-env/detect/jobs/"
             f"{quote(str(job_id), safe='')}")
    return JSONResponse(status_code=202, content={
        "job_id": job_id,
        "status": "running",
        "ttl_seconds": int(_DETECT_JOB_TTL_SECONDS) if _DETECT_JOB_TTL_SECONDS is not None else None,  # F8: None=TTL disabled
        "route": {
            "method": "GET",
            "path": _path,
            "query": {"repo": repo_key} if repo_key else {},
        },
    })


@router.get("/{scene_id}/custom-env/detect/jobs/{job_id}",
            operation_id="scenes_custom_env_detect_job",
            summary="Poll a custom-env detection job",
            description="Returns {status: running|done|error|expired, items?, skipped?, count?, trace?, error?}; "
                        "expired carries expired_at and ttl_seconds. Unknown jobs return 404 job_not_found; "
                        "a different credential subject returns 403 job_forbidden. "
                        "Jobs expire after env GRAPE_CUSTOM_ENV_DETECT_JOB_TTL seconds when set; "
                        "env not set = TTL disabled (jobs never expire). "
                        "ownership is re-checked per request.")
def poll_scene_custom_env(scene_id: str, job_id: str, repo: str = "",
                          user: dict = Depends(get_current_user_or_api_key)):
    """轮询识别任务结果。"""
    from src.domains.mgmt.scene_env_detect import (
        JOB_STATE_EXPIRED, JOB_STATE_FORBIDDEN, JOB_STATE_NOT_FOUND, lookup_detect_job,
    )

    _resolve_detect_scene_scope(scene_id, repo, user)
    state, job = lookup_detect_job(job_id, scene_id=scene_id,
                                   principal=principal_key(user))
    if state == JOB_STATE_FORBIDDEN:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "job_forbidden",
            "message": "识别任务不存在或无权访问（仅创建凭据主体可查询）"})
    if state == JOB_STATE_NOT_FOUND or job is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "job_not_found", "message": "识别任务不存在"})
    if state == JOB_STATE_EXPIRED:
        _expired_at = ""
        if job.get("expired_at"):
            from datetime import datetime, timezone
            _expired_at = datetime.fromtimestamp(
                float(job["expired_at"]), timezone.utc).isoformat()
        return {
            "status": "expired",
            "error": "",
            "expired_at": _expired_at,
            "ttl_seconds": int(job.get("ttl_seconds") or _DETECT_JOB_TTL_SECONDS) if (job.get("ttl_seconds") or _DETECT_JOB_TTL_SECONDS) is not None else None,  # F8: None=TTL disabled
        }
    out = {"status": job.get("status"), "error": job.get("error") or ""}
    if job.get("result"):
        out.update(job["result"])
    return out


@router.get("/{scene_id}", operation_id="scenes_detail", summary="Get scene detail", description="Scene detail with nodes + engine info. Dual: user (JWT/API key) and session token (tk_, agent reads its current scene pipeline on demand). Issue #4502: accepts optional `issue_number` (issue context, e.g. `4502` / `#4502`) and resolves the Issue-bound scene (same source as a2a handoff: get_issue_scene -> get_pipeline_config); scene_id=`auto|current|issue` resolves to the Issue's effective scene. Failures are distinguishable (non-bare 404): scene_not_found (404), scene_no_binding (409), scene_forbidden (403), each with an `alternative` hint (use issues detail pipeline.segments / pass --repo). Existing scene_id direct lookup semantics are preserved (direct hit wins). Issue #1721/#1758/#4041: each node additionally exposes resolvable (bool), skill_scope, skill_owner, is_user_skill and scope_check{ok,skill,actual_scope,skill_scope,owner,is_user_skill,expected_scope,reason} under the single judge (scene_skill_scope.evaluate). Issue #4041: a user-scope skill with a valid explicit skill_id is allowed (resolvable=true, is_user_skill=true) because the whole repo shares that personal asset; name-only user-scope skills are still rejected and an invalid/inactive skill_id falls back to name resolution. Issue #3582: `nodes` is the full scene definition (including disabled/unresolvable nodes) for display and diagnosis; the dispatchable set is `available_nodes` / `valid_targets` (same resolver as a2a handoff, so every listed target is accepted without 409). `valid_targets` contains each valid node's dispatchable role names — any name among the node id or display tag that falls in the platform dispatchable agent whitelist (org/legacy scenes: id=org_*/tag=issue yields `issue`), matching exactly what POST /api/a2a accepts.")
def get_scene_detail(scene_id: str, repo: str = "",
                     issue_number: str = Query(default="", description="Issue 上下文（编号，接受 4502 / #4502）；按 Issue 绑定场景解析，需会话 token 或显式 --repo"),
                     user: dict = Depends(get_current_user_or_api_key)):
    """返回场景详情（nodes + engine 信息）。

    Issue #533/#534: 未显式传 repo 时按会话上下文解析场景归属——
    会话级 token（tk_）优先取其绑定 repo_key，其次回落请求中间件的 repo 上下文；
    显式 --repo 优先、行为不变。解析出的 repo_key 仍走 get_pipeline_config
    既有 repo 作用域归属校验，权限不放松。
    Issue #502 读侧修复（weekly-09 侧已在）：
    - 解析不到时返回 404，不再静默回退默认场景并回显请求 id；
    - 命中 pipelines.json default 兜底（cfg.fallback）同样视为未解析到，禁止静默回退；
    - 响应 id 恒为解析到的真实 scene_id（cfg['scene_id']），不回显请求值。

    会话级补充（fix: agent runbook 场景核验 404 断链）：
    - ?repo= 为空且认证为会话 token（tk_）时，用 token 绑定的 repo_key（session_api_tokens
      行自带，格式 "gitcode:owner/repo"）——agent 的 `grape scenes detail` 未传 --repo
      也能解析到本仓库的仓库级场景副本，不再 404；
    - JWT / grape_ Key（用户侧调用）行为不变：仍需显式 ?repo=，解析不到照旧 404。

    Issue #4502（口径统一）：新增可选 ``issue_number`` 上下文，按 Issue 绑定场景
    解析，与 a2a handoff 同一数据源（get_issue_scene → get_pipeline_config →
    scene_targets.resolve_scene_targets），使派发前校验与 409 判定集合一致。
    - ``scene_id`` 直查语义保留：直查命中即返回，不因 Issue 上下文改写；
    - ``scene_id=auto|current|issue``（或与绑定值相同）时取 Issue 生效场景；
    - 直查未命中时回落到 Issue 绑定场景；仍失败则按三类可区分错误返回：
      scene_not_found(404) / scene_no_binding(409) / scene_forbidden(403)，
      并统一带 ``alternative`` 替代途径（issues detail 的 pipeline.segments）；
    - a2a handoff 的 409 行为与报文保持不变（仅 nodes/valid_targets 同源）。
    """
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    repo_key = _resolve_scene_repo_key(repo, user)
    _require_scene_repo_read(user, repo_key)
    _issue_ctx = _resolve_issue_scene_context(repo, repo_key, user, issue_number)
    if scene_id in ("auto", "current", "issue") and _issue_ctx.get("effective_scene_id"):
        # auto/current/issue：直接取 Issue 生效场景（无需预先知道 scene_id）
        scene_id = _issue_ctx["effective_scene_id"]
        repo_key = _issue_ctx.get("repo_key") or repo_key
    cfg = get_pipeline_config(scene_id, repo_key=repo_key) if scene_id else None
    if not repo and user and is_repo_session(user):
        # Issue #568: 未显式传 repo 的会话 token，repo 作用域未命中该 scene_id 的 DB 行
        # （cfg None，或来自 market/pipelines 兜底而非该 scene_id 本身）→ 会话绑定
        # （issue 绑定场景）二级解析，与 a2a handoff 的场景可见性口径对齐；
        # 未命中回落原解析结果（含既有兜底/404 行为），权限不放松
        if cfg is None or not _scene_row_exists(scene_id, repo_key):
            cfg = _resolve_session_bound_scene(scene_id, user) or cfg
    if not cfg and _issue_ctx.get("explicit") and _issue_ctx.get("effective_scene_id"):
        # 显式 Issue 上下文：直查未命中（或传入非绑定 scene_id）→ 以 Issue 绑定
        # 场景为准（与 a2a handoff 同源；绑定场景是权威解析结果）
        _effective = _issue_ctx["effective_scene_id"]
        if _effective != scene_id:
            scene_id = _effective
            repo_key = _issue_ctx.get("repo_key") or repo_key
            cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if cfg and cfg.get("fallback"):
        # 命中 pipelines.json default 兜底（与请求/绑定 scene_id 不一致）→ 视为
        # 未解析到，进入可区分失败分类（不再静默回退默认场景）
        cfg = None
    if not cfg:
        _bound_hint = _issue_ctx.get("effective_scene_id") or ""
        # Issue #6007：失效/不存在 scene_id 返回同 scope/同名候选映射，Agent 可据此
        # 用 `scenes list` 同语义反查后重试，而不是被裸 404 中断。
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
    # Issue #3582: 节点清单与 a2a handoff 目标校验收敛到同一解析函数
    # （scene_targets.resolve_scene_targets，enabled/resolvable 过滤口径一致）：
    # - nodes：全量场景定义（含 disabled/unresolvable，展示/诊断用，不是可用清单）；
    # - available_nodes：可用节点（enabled 且 resolvable）；
    # - valid_targets：可用节点的可投递角色名（id 或 tag 中落在
    #   DISPATCHABLE_AGENTS 白名单的名字，复审 #202444109 + QA 回归
    #   #955/#2118），即 POST /api/a2a 接受集合。
    from src.api.scene_targets import resolve_scene_targets
    _res = resolve_scene_targets(resolved_id, repo_key=repo_key, cfg=cfg,
                                 operator_id=user.get("id") or 0)
    nodes = _res.get("nodes") or cfg.get("nodes") or []
    _ao = cfg.get("advanced_options") or {}
    # 承接 agent 需要读到场景的交办尾句声明；custom_fields 可能含密钥，不回显。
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
            "naming": cfg.get("naming") or {},
            "advanced_options": _declared_options}
@router.get("/skills/{agent_type}", operation_id="scenes_skills_for_agent", summary="List skills for agent type", description="Lists selectable skills for an agent type (search + scope filter + paging). Response contract: each skill item exposes (skill_id, scope, skill_name) which together form the unique selection key for frontend consumers — official/repo/user scoped skills may share the same skill_name, so skill_name alone MUST NOT be used as a selection/cache key.")
def list_skills_for_agent(agent_type: str, user: dict = Depends(get_current_user_or_api_key),
                          q: str = "", scope: str = "", repo: str = "",
                          page: int = Query(1, ge=1, description="页码，从 1 开始"),
                          page_size: int = Query(20, ge=1, le=200, description="每页条数，1-200")):
    """返回该 agent_type 可选的 skill 列表（职责过滤 + 搜索 + scope 过滤 + 分页）。

    职责过滤口径：只返回 agent_type 相同的技能，以及 agent_type 为空的历史通用技能；
    过滤在 owner 域（scene_skill_search）的 SQL 里做——原实现造了 where/params 却从未使用，
    导致任意角色都能选到其它角色的技能（绑定后技能会跑在错误的节点里）。
    """
    from src.kernel.session_manager import db, db_lock
    skills = []

    # skill 可见范围：official + 个人 user skill + 当前仓库的 repo skill
    # 2026-11-30 read-scope：repo 解析统一走会话感知入口（tk_ 跨仓 403 / 缺省回落绑定仓库），
    # 不再依赖恒定返回 None 的 app_current_repo()
    repo_key = _resolve_scene_repo_key(repo or "", user)
    user_id = str(user.get("id", ""))
    total, _skill_rows = _rt_scenes.scene_skill_search(
        user_id, repo_key, q=q or "", scope=scope or "", page=page, page_size=page_size,
        agent_type=(agent_type or "").strip().lower())
    for r in _skill_rows:
        # Issue #978 契约固化：skill 表 UNIQUE(skill_name, scope, owner_id) 允许
        # official/repo/user 三档同名技能共存；本响应中 (skill_id, scope, skill_name)
        # 共同构成前端选择的唯一键（skill_id 优先，缺失时回退 (scope, skill_name)）。
        # 前端（dashboard.js 技能下拉）不得再用裸 skill_name 作选中/缓存 key。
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
    """返回场景节点可配置的插件候选（已安装 / 官方 / 仓库 / 个人四档聚合）。

    选择键契约（对标技能端点 Issue #978）：``(plugin_name, scope)`` 唯一；
    同名插件可能同时存在于 official/repo/user 三档，前端不得只用 plugin_name 作键。
    ``installed`` 表示服务端 C1 插件注册表已登记（复用于保存时引导安装）。
    """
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
    except Exception as _e:  # noqa: BLE001 - 市场读失败降级到注册表清单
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
    except Exception as _e:  # noqa: BLE001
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
    except Exception:  # noqa: BLE001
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


# Issue #5999：场景节点 Soul 注入——skill 或 soul 至少其一即可启动场景。
SOUL_MAX_LEN = 20000


def _node_soul(node) -> str:
    """节点 Soul 正文（trim 后）；非 dict/非字符串/空白一律视为未配置。"""
    if not isinstance(node, dict):
        return ""
    raw = node.get("soul")
    return str(raw).strip() if isinstance(raw, str) else ""


def _node_soul_name(node) -> str:
    """节点 Soul 展示名（trim 后）；缺省回落节点 tag/id。"""
    if not isinstance(node, dict):
        return ""
    raw = node.get("soul_name")
    name = str(raw).strip() if isinstance(raw, str) else ""
    return name or str(node.get("tag") or node.get("id") or "").strip()


class SceneNodeInput(BaseModel):
    id: str
    tag: str = ""
    skill: str = ""
    skill_id: int = 0  # Issue #979：权威技能标识（三档同名派发锁定）；0=仅名字（老场景，派发按名降级）
    # Issue #7085：issue 节点的评测类型声明（A2A 交办尾句模板解析读取本字段）。
    evaluation_type: str = ""
    # Issue #5999：自定义 Soul（人格 + 任务指令 + 输出偏好），≤20000 字符；skill 或 soul 至少其一。
    soul: str = ""
    soul_name: str = ""
    skill_pending: str = ""  # Issue #1844：复制时技能 scope 校验不通过，保留原名待重选
    mode: str = "emit"
    next: str = "done"
    handoff: str = "a2a"
    # 需求下派节点：等组织下派批次所有 target 终态后，聚合节点才推进。
    # 普通场景/普通节点默认 False；用户自建需求下派场景显式置 True。
    wait_for_dispatch: bool = False
    skip: list = []
    enabled: bool = True
    engine_runtime_ids: list = []
    plugins: list = []  # Issue #1089 挂点①：节点级插件多选（软引用，应用场景时协商凭据）
    plugin_pending: list = []  # Issue #5461：未安装/不在市场插件降级标记（对标 skill_pending）
    plugin_user_confirmed: list = []  # Issue #5461：个人档插件显式确认名单（全仓共享）
    # Issue #1208：uid 池（D12 姊妹字段，与 ids 双非空拒绝）+ selector 标签池
    # （三模式同 node 互斥，D7；保存端为权威校验点）
    engine_runtime_uids: list = []
    engine_selector: dict = {}
    # Issue #3564：实例绑定优先级（{str(engine_id): 1..9}，1 最高；空=未配置旧行为）
    engine_priorities: dict = {}
    # Issue #4362：节点 artifacts 声明（分组 schema {enforce, required[], optional[]}）；
    # 空=未声明（不校验）。保存端只做同组重复 key 严格校验，未知键忽略（向前兼容）。
    artifacts: dict = {}
    display_name: str | None = None
    duty: str | None = None

class CreateSceneRequest(BaseModel):
    scene_id: str = ""
    name: str
    description: str = ""
    scope: str = "repo"  # repo
    nodes: list[SceneNodeInput] = []
    icon: str = ""
    scene_type: str = "standard"  # deprecated, 保留向后兼容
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
    strict: bool = False  # Issue #524: true=任一节点 skipped（声明引擎不健康）时整单拒绝；默认部分应用

def _validate_scene_node_roles(nodes: list):
    """Issue #955：场景节点 id（角色名）枚举校验。

    节点 id 必须属于已知 Agent 角色全集（engine_select.KNOWN_AGENT_ROLES，
    含 chat），非法值 → 400（报错含非法值与合法全集），防止非标准角色名落库
    导致派发引擎绑定静默失效（读侧按 id 优先匹配）。tag 保留为展示用阶段名
    （可为中文等任意展示值），不参与角色匹配，存量场景不受影响。

    Spec 注明（Issue #955）：空 id / 非 dict 节点静默放行——为兼容存量
    tag-only 节点与历史数据（此类节点无角色名可校验，读侧走 tag 兜底）。
    """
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
    """Issue #5999：场景节点 Soul 校验（创建/更新/复制共用同一口径）。

    四个不变式：
    1. enabled 节点必须 skill（trim 非空）或 soul（trim 非空）至少其一；
    2. soul 长度 ≤ SOUL_MAX_LEN（20000），超限 400 并给出当前字数与上限；
    3. soul 为空串/全空白视为未配置，不参与判定；
    4. Issue #1844 的 ``skill_pending``（复制时个人技能被剥离、等待目标仓库重选）
       节点豁免第 1 条——skill 为空是该流程的合法中间态，否则复制副本在用户重选
       技能前任何一次保存都会被 400 卡死。

    ``require_configured=False`` 用于复制路径：历史场景在复制清洗（个人技能剥离）
    后可能出现「skill 与 soul 皆空」的节点，复制不应因存量脏数据整体失败；
    长度上限仍按同一口径校验。
    """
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
        # Issue #1844 × #5999：待重选技能的节点（skill_pending 非空）skill 为空是合法
        # 中间态，不得因「未配置技能或 Soul」拒绝保存，否则复制流程被 400 锁死。
        if str(node.get("skill_pending") or "").strip():
            continue
        skill = str(node.get("skill") or "").strip()
        if not skill and not _node_soul(node):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"节点 {tag} 未配置技能或 Soul"})

def _validate_scene_node_artifacts(nodes: list):
    """Issue #4362：artifacts 声明保存端校验——同 required/optional 组内重复 key → 400。

    未知键/未知 source 不拦（运行侧向前兼容，运行时只记 warning）；
    重复 key 会让闸门 missing 判定口径漂移（保留首个），必须在写入口拦下。
    """
    from src.domains.runtime.engine.node_artifacts import strict_check_nodes
    try:
        strict_check_nodes(nodes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})

def _selector_scene_values() -> list:
    """Issue #1208：scene: 维度值域（动态查 scene_market 活跃行，空回退 default）。

    值域动态非白名单（D17）：场景市场新增活跃场景名即时合法；查询失败降级
    ["default"]（引擎侧 scene_tags 空回退同口径）。
    """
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
    """Issue #3508：引擎 ID 归一化为 int；非法值返回 None（写侧/复制侧共用）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _filter_existing_engine_ids(eids) -> list:
    """Issue #3508：过滤引擎 ID——剔除非法值与库中不存在的 runtime_id。

    供保存前清洗与复制清洗共用（单一 int 化 + 存在性查询口径）。
    查询异常时保留原 ID（宁可保留原配置也不误删）。
    """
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
                               org_id: str = "", existing_nodes: list | None = None):
    """校验场景 nodes 的引擎绑定（Issue #1208 扩展：三模式互斥 + selector L1）：
    1. 引擎 ID 必须存在（失效 ID 优雅降级——跳过而非报错，Issue #250）
    2. scope=repo 的引擎 owner_id 必须匹配当前仓库
    3. 引擎必须有对应节点角色的能力标签（engine_capabilities.tag 或 'all' 通配，
       Issue #955 follow-up：恢复 'all' 通配——存量引擎仅登记 'all' 一行，严格匹配
       会误杀其场景引擎配置（实证：用户场景保存 sre 节点全量被拒）；#955 的节点
       id 角色枚举校验保留，仅推翻"堵通配"这一点）
    4. Issue #1208 D7：三模式同 node 互斥——ids/uids 双非空 400；
       selector 与 ids/uids 任一非空双非空 400（保存端双非空拒绝）
5. Issue #1208 D13 L1：selector 标签语法/值域硬阻断 400（未知前缀文案指引 label:；
        engine/scope 固定值域；scene 动态查 scene_market 活跃行）
    6. Issue #5938：非个人组织场景不得绑定其它组织的引擎（org_id 语义）——
       global 引擎（org_id 空）平台共享放行；跨组织绑定 400 明确提示。

    Issue #3396：删除 SRE 禁广播写侧特例（原 sre-repo-worker-relax §1.2——
    SRE 空列表拒绝保存 + 仅个人/仓库级引擎）——SRE 与其他角色同口径：空
    engine_runtime_ids = 广播模式，global 引擎可绑定；越权机器由
    engine_capabilities 角色守卫在派发/认领两侧拦截。

    Issue #5938 org_id 语义：派发按显式 id/uid 的引擎身份执行，org_id 不作为派发
    过滤条件；它只约束「谁可选/可绑」（此处写侧 + 场景复制清洗），避免跨组织静默
    占用资源。因此校验失败必须在绑定入口明确提示，而不是留到派发时才暴露。

    Issue #8521：启动广播关闭（broadcast_enabled=0）的引擎不可加入引擎池——
    新建/新增成员 400 拒绝；存量场景中原本已绑定的历史非法成员 WARN 不阻断保存。

    校验失败抛 HTTPException(400)；失效 runtime_id 跳过（优雅降级）。
    """
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import from_repo_key, repo_key_claim_fold
    from src.domains.runtime.public import (
        node_agent_role, validate_selector_tags, broadcast_member_admissible,
    )
    _repo_norm = repo_key_claim_fold((from_repo_key(repo_key) or "").strip())
    _existing_bound: dict[str, set] = {}
    _pending_uid_roles: dict[str, set] = {}
    for _en in (existing_nodes or []):
        if not isinstance(_en, dict):
            continue
        _etag = node_agent_role(_en)
        if not _etag:
            continue
        _bucket = _existing_bound.setdefault(_etag, set())
        for _x in (_en.get("engine_runtime_ids") or []):
            _ci = _coerce_engine_id(_x)
            if _ci is not None:
                _bucket.add(int(_ci))
                continue
            _ustr = str(_x or "").strip().lower()
            if _ustr:
                _pending_uid_roles.setdefault(_ustr, set()).add(_etag)
        for _u in (_en.get("engine_runtime_uids") or []):
            _ustr = str(_u or "").strip().lower()
            if _ustr:
                _pending_uid_roles.setdefault(_ustr, set()).add(_etag)
    if _pending_uid_roles:
        _all_uids = list(_pending_uid_roles)
        try:
            from src.domains.runtime.public import runtime_ids_by_engine_uids
            _resolved_rids = runtime_ids_by_engine_uids(_all_uids)
        except Exception as _ue:
            log.warning(f"_validate_scene_engine_ids: legacy uid resolve failed: {_ue}")
            _resolved_rids = []
        for _u, _rid in zip(_all_uids, _resolved_rids):
            if not _rid:
                continue
            for _etag in _pending_uid_roles.get(_u, set()):
                _existing_bound.setdefault(_etag, set()).add(int(_rid))
    # Issue #5938：非个人组织场景的引擎绑定范围按 org_id 收紧（与场景复制清洗同尺）；
    # 个人组织 / 未提供 org 上下文不限制（宁放行不误杀）。
    _filter_org = ""
    try:
        from src.domains.mgmt.user.org_db import is_org_personal
        if org_id and not is_org_personal(org_id):
            _filter_org = str(org_id)
    except Exception as _oe:
        log.warning(f"_validate_scene_engine_ids: org scope probe failed: {_oe}")
        _filter_org = ""
    # Issue #5237：绑定集合按凭据缓存——同一凭据可绑定多个引擎，逐个引擎再查一次
    # 等于同一组行反复读；读失败同样落缓存，同一凭据的故障只记一条日志。
    _bound_repos: dict[int, set] = {}
    for node in nodes:
        # Issue #955：节点 id 即角色名（id 优先、tag 兜底——兼容历史仅含 tag 的纯函数调用）
        tag = node_agent_role(node)
        eids = node.get("engine_runtime_ids") or []
        _raw_eids = list(eids)
        uids = [str(u or "").strip() for u in (node.get("engine_runtime_uids") or [])
                if str(u or "").strip()]
        selector = node.get("engine_selector") or {}
        _sel_tags = (selector.get("tags") or []) if isinstance(selector, dict) else []
        if not tag:
            continue
        # Issue #1208 D7：三模式互斥（保存端双非空拒绝，先于一切逐项校验）
        # 迁移遗留双写归一（202611050002 升格保留 ids 整改）：uids 全部可解析且解析出的
        # runtime_id 集合与 ids 一致 → 视为 T11 升格遗留双写，uids 为权威、忽略 ids 继续
        # 校验（不 400）；集合不一致 / uid 不可解析 → 用户显式双轨，维持 400。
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
        # Issue #1208 D13 L1：selector 语法/值域硬阻断（合法值列表随 400 返回）
        if _sel_tags:
            _err = validate_selector_tags(_sel_tags, scene_values=_selector_scene_values())
            if _err:
                raise HTTPException(status_code=400, detail={"code": 400, "message": _err})
            try:
                from src.domains.runtime.public import selector_candidate_engines
                _, _sel_dropped = selector_candidate_engines(
                    {"tags": _sel_tags}, tag, repo_key=repo_key)
                _sel_b_off = [
                    d for d in (_sel_dropped or [])
                    if d.get("reason") == "broadcast_disabled"]
                if _sel_b_off:
                    log.warning(
                        f"_validate_scene_engine_ids: 节点 {tag} 标签池命中关闭广播引擎"
                        f"（保存不阻断，派发侧将隔离）: "
                        f"{[(d.get('runtime_id'), d.get('name')) for d in _sel_b_off]}")
            except Exception as _se:
                log.warning(f"_validate_scene_engine_ids: selector broadcast warn failed: {_se}")
        # Issue #3564：engine_priorities 仅实例绑定模式有效，键必须属于绑定引擎集合，
        # 值必须为 1..9（1 最高）；非法配置保存即拒绝，避免落库后静默失效。
        # 校验逻辑唯一真源 = pipeline_config.normalize_engine_priorities(strict=True)。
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
        # Issue #646：绑定入口支持 uid（字符串）——先解析为 id（服务端校验），
        # 无效 uid fail-fast 400（防手抄拼错静默丢失）；数字 id 维持原语义。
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
        # Issue #1208：显式 uids 逐个校验存在性（fail-fast 同 ids 口径），
        # 解析出的 runtime_id 并入 ids 同款校验循环（scope/能力校验不因 uid 形态绕过，Issue #3396 去 SRE 特例）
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
        # Issue #3508 复审：把 uid→id 解析结果回写节点。清洗阶段（_sanitize_scene_engine_ids）
        # 只认 int，若不回写，engine_runtime_ids 内的合法 36 位 UID 会被判非法丢弃并触发
        # 「全部无效」400（回归 Issue #646 既有 UID 绑定能力）。uids 权威形态不回写 ids。
        if _raw_eids and not uids:
            node["engine_runtime_ids"] = list(_resolved_eids)
        for eid in eids:
            _eid = _coerce_engine_id(eid)
            if _eid is None:
                continue
            with db_lock:
                # 引擎行 + 凭据 scope/owner_id 在运行域一次取回（两表同属 runtime）
                row = _rt_scenes.runtime_with_credential(_eid)
            if not row or len(row) < 3:
                # Issue #250/#3508：失效 runtime_id / 行形状异常（连接层降级/旧档）
                # 优雅降级——跳过而非 400/IndexError。
                log.warning(f"_validate_scene_engine_ids: 节点 {tag} 的引擎 ID {_eid} 不存在或行数据异常（已跳过）")
                continue
            _cred_id, _scope, _owner_id = row[0] or 0, row[1] or "global", row[2] or ""
            _b_broadcast = row[3] if len(row) > 3 else True
            _b_name = row[4] if len(row) > 4 else ""
            _b_ok, _b_reason = broadcast_member_admissible(
                runtime_id=_eid, name=_b_name or "", broadcast_enabled=_b_broadcast)
            if not _b_ok:
                if _eid in _existing_bound.get(tag, set()):
                    log.warning(
                        f"_validate_scene_engine_ids: 节点 {tag} 保留历史关闭广播成员 "
                        f"{_eid}（存量不阻断，请尽快打开广播开关或改选引擎）")
                else:
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"节点 {tag} 的 {_b_reason}"})
            # scope=repo 时校验仓库归属
            if _scope == "repo" and _cred_id > 0:
                # Issue #5237：归属 = 凭据绑定集合 ∪ 主仓库（owner_id）——收口在
                # runtime.public.credential_repo_set_with_primary
                # （union+读故障回退+轮级缓存的唯一实现，与列表/派发侧同口径）。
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
            # Issue #5938：非个人组织场景的引擎归属校验（org_id 语义，写侧阻止 + 提示）。
            # global 引擎（org_id 空）平台共享放行；引擎行查询失败交由存在性/能力校验兜底。
            if _filter_org:
                _engine_org = _rt_scenes.runtime_org_id(_eid)
                if _engine_org and _engine_org != _filter_org:
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"节点 {tag} 的引擎 {_eid} 属于组织 {_engine_org}，"
                                   f"不属于当前组织 {_filter_org}，不可绑定；"
                                   f"请选择本组织引擎或平台共享（global）引擎"})
            # 校验角色能力（Issue #955 follow-up：按节点角色匹配，'all' 通配放行——
            # 存量引擎能力表仅 'all' 行，严格匹配误杀，恢复宽匹配待角色数据面补齐后再收紧）
            # P4：删视图后能力校验走 lib 读（白名单查询 capability_tag_hit）
            _cap_hit = _rt_scenes.runtime_capability_match(_eid, tag)
            if not _cap_hit:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"节点 {tag} 的引擎 {_eid} 没有该角色能力标签（{tag}），请重新选择"})


def _validate_scene_pool_capability(nodes: list, *, is_new: bool):
    """Issue #4443：场景节点声明的角色在池内无任何具备该 tag 的引擎 → 保存期提前暴露。

    背景：`claim_by_tag` 在「标签匹配 ∧ scope 覆盖」候选为空时静默 `return None`，
    声明了 sre 节点却没有 sre 能力引擎的场景，任务入队后永久 `queued`（生产实测
    6 个 sre 任务滞留 1h35m–2h53m、日志面零告警）。这里在**保存期**把缺口暴露：
    - 新建场景（`is_new=True`）→ 400 硬阻断（落库即注定滞留）；
    - 更新存量场景 → WARN 日志，不阻断既有配置的修订保存（灰度分级）。

    只检查「广播模式」节点（无 `engine_runtime_ids`/`engine_runtime_uids`/`engine_selector`）——
    显式绑定/选择器模式的节点由 `_validate_scene_engine_ids` 的存在性/scope/能力校验负责。
    引擎注册表为空（冷启动 / 测试环境）→ 直接跳过，避免空环境阻断场景配置。

    数据面经 `_rt_scenes.pool_capability_snapshot()` 走 **runtime 域**连接（agent_runtimes /
    engine_capabilities 都归 runtime）：禁止用 mgmt 主库直查——三库拓扑下会 1146/空表并被
    except 吞成静默失效（QA 复审 Required 3）。
    """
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
            continue  # 显式绑定 / selector 模式：由 _validate_scene_engine_ids 校验
        _checked.add(role)
        try:
            total, caps_enabled, _cap_hit = _rt_scenes.pool_capability_snapshot(role)
        except Exception as e:  # noqa: BLE001
            log.warning(f"_validate_scene_pool_capability: capability probe failed "
                        f"for role={role}: {e}")
            continue
        if total <= 0:
            return  # 注册表冷启动：无可判定对象，不阻断保存
        if caps_enabled <= 0:
            # 能力数据面未回填（滚动升级/首次注册）：缺行不代表结构性无能力，按瞬态跳过
            # （与 queue_starve.probe_claim_candidates 同口径，QA 复审 Required 4）。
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
    """Issue #1208 D11 保存端透明升格：绑定值一律写 engine_runtime_uids 并清空 ids。

    - selector 节点不动（三模式互斥，selector 为权威）；
    - 全部 id 均可解析 uid → 写 uids + 清 ids（前端回读 uid 形态，单向过渡不回退）；
    - 任一 id 悬空（引擎行不存在/uid 缺失）→ 保留原 ids 不猜不静默（与 T11 脚本
      悬空跳过口径一致，悬空清理由 detach 链负责）。
    纯内存变换（就地改 nodes），调用方在校验通过后、落库前调用。
    """
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        eids = node.get("engine_runtime_ids") or []
        uids = node.get("engine_runtime_uids") or []
        if (node.get("engine_selector") or {}).get("tags"):
            continue
        if uids:
            # T11 升格遗留双写归一：uids 为权威，清空 ids（uids 形态节点保存后落库归一）
            if eids:
                node["engine_runtime_ids"] = []
            continue
        try:
            from src.domains.mgmt.user.db import get_engine_uid_by_runtime_id
            resolved = [get_engine_uid_by_runtime_id(int(x)) for x in eids]
        except (TypeError, ValueError):
            continue
        if not resolved or any(not u for u in resolved):
            # 悬空 id：保留原 ids（不猜不静默；引擎缺失属 detach/清理链职责）
            continue
        node["engine_runtime_uids"] = [str(u).strip().lower() for u in resolved if u]
        node["engine_runtime_ids"] = []


@router.post("", operation_id="scenes_create", summary="Create scene", description="Creates a custom scene (associated only with the repo, no user-level).",
             dependencies=[Depends(require_no_session_token)])
@audited
def create_scene(body: CreateSceneRequest, user: dict = Depends(require_org_member), repo: str = "",
                 request: Request = None):
    """创建自定义场景（方案 B：场景只与仓库关联，无 user 级）。

    Issue #3943 复审：user 由 require_org_member 注入（解析 X-Org-ID 组织上下文），
    使 linked_repos 校验的组织隔离与 advanced-options 同口径；路由级
    dependencies 保留 require_no_session_token，tk_/tko_ 仍 403（契约不变）。
    """
    from src.domains.mgmt.pipeline_config import create_custom_scene
    from src.kernel.repo_key import to_repo_key
    import uuid

    if body.scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "不可创建官方场景"})
    # 方案 B：user scope 已废弃，强制 repo
    if body.scope != "repo":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅支持仓库级场景"})

    if repo:
        repo_key = _resolve_repo_key(repo)
    elif (getattr(body, "repo", "") or "").strip():
        # C4（宿主实测）：repo 是 query 参数，客户端把 repo 放 body 会被忽略并报
        # 「仓库级场景需要先选择仓库」。这里同时接受 body.repo，保持 query 优先。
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
    # Issue #4443：新建场景若声明了池内无引擎具备的角色 → 400（落库即注定永久 queued）
    _validate_scene_pool_capability(nodes_json, is_new=True)
    # Issue #1208 D11：保存端透明升格（绑定值一律写 uids 清 ids，前端回读 uid 形态）
    _upgrade_scene_nodes_uid(nodes_json)

    scene_id = body.scene_id or str(uuid.uuid4())
    # Issue #3943：创建路径同样校验关联仓库权限/上限，避免绕过 advanced-options 的 403。
    # 校验必须在任何审计/落库副作用之前，否则被拒请求仍会留下审计行。
    _linked_repos = _normalize_linked_repos(user, body.linked_repos or [])
    _operator_id = user.get("id") or 0
    # Issue #1758/#5187: 保存即拦截——repo 级场景按名引用 owner 不可用的 user 技能拒绝 →
    # 400；与详情/派发同口径（传 scene_id + 当前操作者），owner 可用的显式绑定放行。
    _validate_scene_skill_scope(nodes_json, repo_key, scene_id=scene_id,
                                operator_id=_operator_id)
    # Issue #5461：插件 scope 判官（user 档需显式确认；未安装降级 plugin_pending）
    _validate_scene_plugin_scope(nodes_json, repo_key, user_id=user.get("id") or "")
    # Issue #3789：解析并固化节点 skill_id（派发以 id 为权威，消除名字降级告警）
    _persist_scene_skill_ids(nodes_json, repo_key, scene_id,
                             operator_id=_operator_id)
    _audit_scene_user_skill_bindings(nodes_json, repo_key, scene_id, user, request)

    # PR 订阅开启时校验：QA 节点必须启用且 configured（skill 或 soul 至少其一）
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
    # MR !3108 架构复审 C-2：linked_repos 写入留痕（成功路径，与 scene_copy 同口径）
    _audit_scene_linked_repos_set("create", scene_id, repo_key, _linked_repos, user, request)
    return {"scene_id": scene_id, "db_id": db_id, "message": "场景创建成功"}

def _scene_copy_source_meta(scene_id: str, repo_key: str):
    """读取复制源场景的 created_by / advanced_options / icon（列缺失时降级为空）。

    created_by 为空（老场景）由调用方按「非创建者」从严处理。
    返回 ``(created_by, advanced_options, icon, parse_error)``；老场景
    ``advanced_options`` 非法 JSON / 非对象时按空配置处理，并以 parse_error=True
    计入复制响应明细（Spec 风险表要求）。
    """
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
    """返回「当前用户在该仓库可选引擎 id（按角色）」查询闭包。

    口径对齐 dashboard agent_engines：全角色 global+user+repo+local 四档
    （Issue #3396：SRE 禁广播特例已删，SRE 与其它角色同口径）；非个人组织按 org_id 隔离。
    """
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
            # Issue #3396：SRE 与其他角色同走四档（global 池可绑定，越权由角色守卫拦截）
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
            # Issue #2265 / org_id 归一：公共引擎（''）平台共享，只隔离其它组织引擎
            if not engine_visible_for_org(e, _filter_org, viewer=username):
                continue
            _ids_out.append(_rid)
        _cache[role] = _ids_out
        return _ids_out

    return _ids

def _scene_copy_repo_accessible(user: dict, repo_key: str) -> bool:
    """当前用户是否有权访问关联仓库（口径对齐 check_repo_access，仅不抛异常）。"""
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
        # D16/S25：候选集统一走 repo_key_candidates（平台卡派生，含 gitee/gitlab
        # 等非主流平台），替代此前的 gitcode/github 双前缀字面量——非主流平台仓
        # 原实现静默查空（视作无权访问，副本丢关联仓）。
        from src.kernel.repo_key import repo_key_candidates
        candidates = set(repo_key_candidates(rk))
        return any((r or {}).get("repo_key") in candidates
                   for r in user_db.get_managed_repos(uid))
    except Exception as e:
        log.warning(f"scene copy: linked repo access check failed: {e}")
        return False

def _scene_copy_name(requested: str, source_name: str, existing_names) -> str:
    """副本命名：缺省 <源名>-copy；冲突追加序号；长度 ≤40。"""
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
    """复制场景（Issue #1844）。

    创建者：全量复制（含 custom_fields 明文值与 secret 明文）。
    非创建者：custom_fields 只复制声明（value=""），技能/引擎/关联仓库按当前用户
    可达性清洗；不中断复制，响应回传各清洗明细。
    """
    from src.domains.mgmt.pipeline_config import (
        create_custom_scene, _query_scene_by_id, _query_scenes_from_db)
    from src.kernel.scene_custom_env import normalize_custom_field
    import uuid

    repo_key = _resolve_repo_key(repo) if repo else ""
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})

    # 复制目标仓库归属校验（对齐 pin / deploy-url / reveal 端点），
    # 防止 JWT 用户在无归属仓库通过 repo 参数创建场景（session_token/api_key
    # 作用域已限定，由 check_repo_access 内部放行）。
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.scene.copy")

    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"场景 '{scene_id}' 不存在"})

    username = user.get("username") or ""
    source_created_by, source_opts, source_icon, source_parse_error = _scene_copy_source_meta(scene_id, repo_key)
    # 老场景 created_by 为空 → 从严按「非创建者」处理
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
        # Issue #3396：SRE 启用但清洗后无引擎不再自动停用——空绑定 = 广播模式，
        # 与其它角色同口径（池内勾了 sre/all 的引擎可认领）。
        # Issue #3564：复制时清洗掉指向被剔除引擎的优先级键（避免孤儿优先级）；
        # 清洗逻辑唯一真源 = pipeline_config.normalize_engine_priorities（非 strict，静默丢弃）。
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

    # Issue #4041：复制即剥离个人技能为 skill_pending（显式 id 也不带走；同仓复制同口径）。
    cleared_skills = _strip_personal_skills(nodes, repo_key, f"copy:{scene_id}")
    cleared_plugins = _strip_personal_plugins(nodes, repo_key, f"copy:{scene_id}",
                                              user.get("id") or "")

    # 技能：复用 arch 侧既有 scope 判官（_collect_scene_skill_scope_violations，repo 场景口径），
    # 冲突节点保留原名到 skill_pending，复制不中断（不再自建第二份判定）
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

    # Issue #5999：复制随 nodes 原样带走 soul/soul_name；长度口径与保存一致，
    # 但不对存量场景强制「skill 或 soul 至少其一」（复制清洗可能剥离个人技能）。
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

    # PR 订阅：QA 节点不满足「启用 + skill/soul 至少其一」→ 降级为 0（否则后续保存/派发不成立）
    pr_sub = int(existing.get("pr_subscription_enabled") or 0)
    pr_disabled = False
    if pr_sub:
        _qa = next((n for n in nodes if isinstance(n, dict)
                    and (n.get("id") == "qa" or n.get("tag") == "qa")), None)
        if not _qa or _qa.get("enabled") is False or not (
                str(_qa.get("skill") or "").strip() or _node_soul(_qa)):
            pr_sub = 0
            pr_disabled = True

    from src.kernel.scene_custom_env import encrypt_custom_fields as _encrypt_custom_fields
    custom_fields = _encrypt_custom_fields(custom_fields)
    preset_fields = _encrypt_custom_fields(preset_fields)

    advanced_options = {
        "work_branch": work_branch,
        "custom_fields": custom_fields,
        "linked_repos": linked_repos,
    }
    if preset_fields:
        advanced_options["preset_custom_fields"] = preset_fields

    # 副本创建时显式报告「哪些高级选项没带过来」（C5 回归：高级选项写库要走加密保存路径）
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
    # Issue #3789：源场景可能来自其它仓库/官方模板，先清掉不可移植/失效 skill_id，
    # 再按目标 repo_key 重新解析固化（副本派发以 id 为权威，不再 name_degraded）。
    _rebase_scene_skill_ids(nodes, repo_key, new_scene_id)
    _persist_scene_skill_ids(nodes, repo_key, new_scene_id)
    try:
        # 只传 create_custom_scene 真实接受的参数。此前多传了 advanced_options，
        # 该函数没有这个入参 → TypeError 被下面 except 捕获 → 400/500「场景复制失败」
        # （宿主实测 C5：复制场景必 500）。高级选项涉及 is_secret 加密与 preset 声明，
        # 不在复制路径里就地写库（会用明文覆盖密钥字段）；这里显式报告未复制项，
        # 由用户在副本上重新配置。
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
    # Issue #1844 复审：创建者复制会带走 secret 明文，必须留痕（与同文件 pin 端点同口径）。
    # detail 只记标识与清洗计数，不落任何变量值。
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
        # 高级选项（工作分支 / 自定义变量）不在复制路径写库（is_secret 需走加密保存），
        # 明确报告未复制项，避免「副本看起来一样、变量其实没带过来」。
        "advanced_options_copied": False,
        "advanced_options_not_copied": _ao_not_copied,
        "advanced_options_note": ("高级选项未随副本复制：请在副本的「高级选项」里重新配置"
                                  if _ao_not_copied else ""),
    }

def _scene_node_field(node, key: str, default=None):
    """Issue #3508：场景节点字段安全访问——节点可能是 dict（DB nodes_json）、
    pydantic 模型（请求体）或历史脏数据（字符串/None）。旧实现
    `getattr(n, 'tag', n.get('tag'))` 对字符串/None 节点抛 AttributeError → 裸 500。
    """
    if isinstance(node, dict):
        return node.get(key, default)
    if node is None or isinstance(node, (str, int, float, bool, list)):
        return default
    return getattr(node, key, default)


def _sanitize_scene_engine_ids(nodes: list) -> list:
    """Issue #3508：绑定修改校验候选范围——落库前清洗 engine_runtime_ids。

    校验阶段（_validate_scene_engine_ids）已对越权/缺能力 400；这里只做候选
    范围清洗：非整数 ID、库里不存在的 runtime_id 一律不落库，保证保存后的
    绑定配置全部真实生效（悬空 ID 不再静默保存 → 刷新后状态一致）。
    DB 读失败时保持原样（宁可保留原配置也不误删）。
    """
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


class CopySceneToPersonalRequest(BaseModel):
    name: str = ""            # 个人 Loop 标识（空=沿用源 Loop）
    display_name: str = ""    # 个人 Loop 名称（空=沿用源名称）
    repo: str = ""            # 源 Loop 所在仓库（缺省取当前上下文仓库）
    copy_skills: bool = True  # 非官方技能是否复制到个人技能仓库


# B2（QA 第 10 轮 / PR #4659）：标识截断上界与确定性候选上界都没有实测或带编号业务要求
# 支撑，因此改成配置项，未配置时不发明数字（台账见
# docs/10-design/grape-context/pending-values.md）：
#   GRAPE_PERSONAL_LOOP_NAME_MAX      未配置 → 不截断（源标识原样保留，唯一性由后缀/唯一索引兜底）
#   GRAPE_PERSONAL_LOOP_NAME_TRY_MAX  未配置 → 不试确定性后缀，直接给随机后缀
# 待测量：<undecided: 需要线上个人 Loop 标识长度分布与同名复制次数分布实测>
PERSONAL_LOOP_NAME_MAX: "int | None" = env_knobs.non_negative_int("GRAPE_PERSONAL_LOOP_NAME_MAX")
PERSONAL_LOOP_NAME_TRY_MAX: "int | None" = env_knobs.non_negative_int(
    "GRAPE_PERSONAL_LOOP_NAME_TRY_MAX")


def _personal_scene_names(user_id: str) -> set[str]:
    """当前用户个人 Loop 仓库里已占用的标识（重名自动加后缀用）。"""
    try:
        with _domain_cursor("mgmt") as c:
            rows = c.execute(
                "SELECT name FROM scene_market WHERE scope='user' AND is_active=1 "
                "AND coalesce(source_user_id,'')=?", (str(user_id or ""),)).fetchall()
        return {str(r[0]) for r in rows if r and r[0]}
    except Exception as e:  # noqa: BLE001 - 重名探测失败按无占用处理，唯一索引兜底
        log.warning(f"copy_scene_to_personal: name probe failed: {e}")
        return set()


def _personal_tags(value) -> str:
    """scene_market.tags 列存 JSON 串；市场行读出来是 [{name,source}] 列表，统一编码回串。"""
    if isinstance(value, (list, tuple)):
        return encode_tags(list(value))
    return str(value or "")


def _free_personal_name(base: str, taken: set[str]) -> str:
    """取一个未被占用的个人 Loop 标识。

    截断上界与确定性候选上界都来自配置（未配置则不截断 / 不试确定性后缀），
    未配置时直接落到随机后缀兜底；唯一索引仍是最终保证。
    """
    base = (base or "").strip()
    if PERSONAL_LOOP_NAME_MAX:
        base = base[:PERSONAL_LOOP_NAME_MAX]
    base = base or "loop"
    if base not in taken:
        return base
    for i in range(2, PERSONAL_LOOP_NAME_TRY_MAX or 0):
        cand = f"{base}-copy{i if i > 2 else ''}"
        if PERSONAL_LOOP_NAME_MAX:
            cand = cand[:PERSONAL_LOOP_NAME_MAX]
        if cand not in taken:
            return cand
    stem = base[:max(0, PERSONAL_LOOP_NAME_MAX - 8)] if PERSONAL_LOOP_NAME_MAX else base
    return f"{stem}-{os.urandom(2).hex()}"


def _require_personal_scene_owner(scene: dict, user: dict, action: str) -> None:
    """个人 Loop（scope=user）只有属主可编辑/删除；仓库场景沿用既有口径。"""
    if str(scene.get("scope") or "") != "user":
        return
    if str(scene.get("source_user_id") or "") != str(user.get("id") or ""):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": f"只有个人 Loop 的属主可以{action}"})


# ---- 复制 Loop 到个人仓库：技能同步 / 模板字段 / 建行 + 引用索引 / 审计 ----
def _loop_source_meta(scene_id: str, repo_key: str) -> "tuple[str, int]":
    """源 Loop 的图标与来源市场 id（展示字段缺失不阻断复制）。"""
    try:
        with _domain_cursor("mgmt") as c:
            row = c.execute(
                "SELECT coalesce(icon,''), coalesce(market_scene_id,0) FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? AND is_active=1 "
                "ORDER BY updated_at DESC, id DESC LIMIT 1", (scene_id, repo_key)).fetchone()
        if row:
            return row[0] or "", int(row[1] or 0)
    except Exception as e:  # noqa: BLE001 - 展示字段缺失不阻断复制
        log.warning(f"copy_scene_to_personal: source meta read failed: {e}")
    return "", 0


def _may_copy_skill(scope: str, owner_id: str, repo_key: str, uid: str,
                    user: dict) -> bool:
    """调用者是否有权把该来源技能**整包复制**进自己的个人技能仓库或目标仓库（A9）。

    技能复制链路共用同一判定（个人 Loop 复制 `_loop_copy_skills` 与市场应用
    `_sync_market_skills`），避免只堵住一条入口。与技能写入口
    `skills._require_skill_write_access` 同一口径：

    - `official`：随平台下发的官方技能，允许落成仓库技能（个人复制链路只保留引用）；
    - `user`：只有本人；
    - `repo`：`owner_id` 必须已知（空属主 / 脏数据 → fail-closed 拒绝）；
      源仓库就是本次来源仓库（调用方已通过 check_repo_access）→ 允许；
      跨仓库引用再校验对那个仓库的读权限，失败即拒绝；
    - 其它 / 未知 scope：拒绝（fail-closed）。
    """
    if scope == "official":
        return True
    if scope == "user":
        return owner_id == uid
    if scope == "repo":
        if not owner_id:
            return False
        if owner_id == repo_key:
            return True
        from src.api.deps import check_repo_access
        try:
            check_repo_access(user, owner_id)
        except Exception:  # noqa: BLE001 - 无权限或校验异常一律拒绝复制
            return False
        return True
    return False


def _sync_market_skills(nodes: list, repo_key: str, uid: str, user: dict) -> list[dict]:
    """市场应用（`sync_skills=true`）把非仓库档技能落成目标仓库技能。

    A9（Gate 2）：与个人 Loop 复制共用 `_may_copy_skill`——他人个人技能、空属主或
    调用者无权读取的仓库技能一律不复制，节点剥离成按名引用并记 `no_access`。
    """
    from src.domains.mgmt import skill_personal
    from src.domains.mgmt.user.db import get_skill_by_id, resolve_skill_id

    out: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        name = str(node.get("skill") or "").strip()
        if not name:
            continue
        sid = int(node.get("skill_id") or 0)
        row = get_skill_by_id(sid) if sid else None
        if not row:
            resolved = resolve_skill_id(name, repo_key=repo_key, user_id=uid, allow_user=True)
            row = get_skill_by_id(resolved) if resolved else None
        # 只处理非仓库档：官方（市场）与个人档都要落成仓库技能；仓库档本身不动
        scope = str((row or {}).get("scope") or "")
        if not row or scope not in ("user", "official"):
            continue
        owner_id = str((row or {}).get("owner_id") or "")
        if not _may_copy_skill(scope, owner_id, repo_key, uid, user):
            node["skill_id"] = 0
            out.append({"skill": name, "from_scope": scope, "skill_id": 0,
                        "copied": False, "reason": "no_access"})
            continue
        res = skill_personal.ensure_repo_skill(int(row.get("id") or 0), repo_key, user)
        if res.get("skill_id"):
            node["skill_id"] = int(res["skill_id"])
            out.append({"skill": name, "from_scope": scope,
                        "skill_id": int(res["skill_id"]),
                        "copied": bool(res.get("copied"))})
    return out


def _loop_copy_skills(nodes: list, repo_key: str, uid: str, user: dict,
                      copy_skills: bool) -> dict:
    """按技能来源把节点技能复制成个人技能，返回分类结果并就地回写 node.skill_id。

    官方市场技能保持引用；已是本人的个人技能跳过；其余（仓库技能）复制同名个人技能。
    """
    from src.domains.mgmt import skill_personal
    from src.domains.mgmt.user.db import get_skill_by_id, resolve_skill_id

    out = {"copied": [], "skipped": [], "official": [], "failed": []}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        name = str(node.get("skill") or "").strip()
        if not name:
            continue
        sid = int(node.get("skill_id") or 0)
        row = get_skill_by_id(sid) if sid else None
        if not row:
            resolved = resolve_skill_id(name, repo_key=repo_key, user_id=uid, allow_user=True)
            row = get_skill_by_id(resolved) if resolved else None
        scope = str((row or {}).get("scope") or "")
        owner_id = str((row or {}).get("owner_id") or "")
        if scope == "official":
            if row:
                node["skill_id"] = int(row.get("id") or 0)
            out["official"].append(name)
            continue
        if scope == "user" and owner_id == uid:
            if row:
                node["skill_id"] = int(row.get("id") or 0)
            out["skipped"].append(name)
            continue
        if row and not _may_copy_skill(scope, owner_id, repo_key, uid, user):
            # A9（Gate 2）：他人的个人技能、或调用者无权读取的仓库技能，不得整包复制进
            # 自己的个人技能仓库。剥离 id 保持按名引用（应用后落 skill_pending），
            # 与 `_require_skill_write_access` 的归属口径一致。
            node["skill_id"] = 0
            out["failed"].append({"skill": name, "reason": "no_access"})
            continue
        if not row or not copy_skills:
            # 内置包 / 未登记技能 / 明确不复制：保持按名引用
            node["skill_id"] = 0
            continue
        res = skill_personal.ensure_personal_skill(int(row.get("id") or 0), user)
        if res.get("skill_id"):
            node["skill_id"] = int(res["skill_id"])
            out["copied" if res.get("copied") else "skipped"].append(name)
        else:
            out["failed"].append({"skill": name, "reason": res.get("reason") or "copy_failed"})
    return out


def _loop_market_template(src_market_id: int) -> dict:
    """沿用来源市场模板的分类/标签/推荐模板/市场简介，避免个人仓库卡片信息缺失。"""
    empty = {"cat": 0, "l1": 0, "l2": 0, "tags": "", "rec": "", "md": "", "icon": ""}
    if not src_market_id:
        return empty
    try:
        from src.domains.mgmt.user.db import get_scene_market_by_id
        _m = get_scene_market_by_id(int(src_market_id)) or {}
        return {"cat": int(_m.get("category_id") or 0),
                "l1": int(_m.get("cat_l1_id") or 0), "l2": int(_m.get("cat_l2_id") or 0),
                "tags": _m.get("tags") or "", "rec": _m.get("recommended_template") or "",
                "md": _m.get("market_description") or "", "icon": _m.get("icon") or ""}
    except Exception as e:  # noqa: BLE001 - 模板字段缺失只影响卡片外观
        log.warning(f"copy_scene_to_personal: market template read failed: {e}")
        return empty


def _insert_personal_loop(*, name: str, display: str, src: dict, nodes: list, uid: str,
                          username: str, icon: str, tpl: dict):
    """写入个人 Loop 行（唯一索引冲突转 409）并重建技能引用索引。"""
    from src.domains.mgmt.user.db import create_scene_market

    try:
        market_id = create_scene_market(
            name=name, display_name=display,
            description=src.get("description") or "", scope="user", repo_key="",
            source_user_id=uid, nodes_json=json.dumps(nodes, ensure_ascii=False),
            icon=icon, category_id=tpl["cat"] or 1, recommended_template=tpl["rec"],
            onboarding=src.get("onboarding") or "repo-onboarding", created_by=username,
            market_description=tpl["md"], cat_l1_id=tpl["l1"], cat_l2_id=tpl["l2"],
            tags=_personal_tags(tpl["tags"]))
    except Exception as e:  # noqa: BLE001 - 唯一索引冲突转 409
        err = str(e).upper()
        if "UNIQUE" in err or "DUPLICATE" in err:
            raise HTTPException(status_code=409, detail={
                "code": 409, "message": f"个人 Loop 仓库里已有同名 Loop '{name}'"})
        raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})
    try:
        from src.domains.runtime.public import _rebuild_scene_skill_ref
        _rebuild_scene_skill_ref(market_id, nodes, name, "")
    except Exception as e:  # noqa: BLE001 - 引用索引失败不阻断（个人 Loop 不参与派发解析）
        log.warning(f"copy_scene_to_personal: rebuild scene_skill_ref failed: {e}")
    return market_id


def _audit_loop_copy(uid: str, repo_key: str, scene_id: str, market_id: int, res: dict) -> None:
    """复制 Loop 的审计（事件类型已在 auth/audit.EVENT_TYPES 登记）。"""
    from src.domains.mgmt.auth import audit as _scene_audit
    try:
        _scene_audit.log_audit("scene_copied_to_personal",
                               user_id=uid, operator_id=uid,
                               detail={"source_repo": repo_key, "source_scene": scene_id,
                                       "target_market_id": market_id,
                                       "copied_skills": res["copied"],
                                       "skipped_skills": res["skipped"],
                                       "failed_skills": res["failed"]})
    except Exception as e:  # noqa: BLE001 - 审计失败不回滚复制结果
        log.warning(f"copy_scene_to_personal: audit failed: {e}")


@router.post("/{scene_id}/copy-to-personal", operation_id="scenes_copy_to_personal",
             summary="Copy a loop into the personal loop repo",
             description=_UI_ONLY_NOTE +
                         "Copies the current repo loop into the caller's personal loop repo "
                         "(scene_market scope=user, source_user_id=caller). Skills coming from the "
                         "official grape skill market stay referenced; repo/user-scope skills are copied "
                         "into the personal skill repo unless a personal skill with the same name already "
                         "exists (idempotent). Name collisions inside the personal repo get a -copy suffix.")
@audited
def copy_scene_to_personal(scene_id: str, body: CopySceneToPersonalRequest | None = None,
                           user: dict = Depends(require_no_session_token), repo: str = ""):
    """把仓库级 Loop 复制到个人 Loop 仓库（scene_market scope=user）。

    需求口径：官方市场技能不复制（保持市场引用）；非官方技能在个人技能仓库补同名技能，
    同名已存在则跳过。源 Loop 不受影响。
    """
    from src.domains.mgmt.pipeline_config import _query_scene_by_id
    from src.api.deps import check_repo_access

    body = body or CopySceneToPersonalRequest()
    repo_key = _resolve_scene_repo_key(body.repo or repo, user)
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})
    check_repo_access(user, repo_key)
    src = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not src:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"Loop '{scene_id}' 不存在"})

    uid = str(user.get("id") or "")
    username = user.get("username") or ""
    src_icon, src_market_id = _loop_source_meta(scene_id, repo_key)
    nodes = json.loads(json.dumps(src.get("nodes") or [], ensure_ascii=False))
    res = _loop_copy_skills(nodes, repo_key, uid, user, bool(body.copy_skills))

    base_name = body.name or src.get("name") or ""
    name = _free_personal_name(base_name, _personal_scene_names(uid))
    # 展示名只存用户可见原文：重名后缀属于「界面语言相关」的修饰，由前端按当前语言
    # 拼装（locale `apply_scene_copy_suffix`），后端不落中文（QA D1）。
    display = (body.display_name or src.get("display_name") or name).strip()
    if PERSONAL_LOOP_NAME_MAX:
        display = display[:PERSONAL_LOOP_NAME_MAX]
    display = display or name
    renamed = name != base_name

    tpl = _loop_market_template(src_market_id)
    market_id = _insert_personal_loop(
        name=name, display=display, src=src, nodes=nodes, uid=uid, username=username,
        icon=src_icon or tpl["icon"], tpl=tpl)
    _audit_loop_copy(uid, repo_key, scene_id, market_id, res)
    return {"market_id": market_id, "name": name, "display_name": display,
            "renamed": renamed, "suffix_key": "apply_scene_copy_suffix" if renamed else "",
            "skills": {"copied": res["copied"], "skipped": res["skipped"],
                       "official": res["official"], "failed": res["failed"]}}


class SceneAiFillRequest(BaseModel):
    name: str = ""
    display_name: str = ""
    description: str = ""
    nodes: list = []
    instruction: str = ""
    # 聚焦目标：all / base / tags / intro / <intro slot key>
    target: str = ""


# AI 聚焦目标 → 中文标签（单节/单段改写时明确告诉模型改写对象）
#: 介绍槽位注册表（单一事实源）：顺序、中文标签、写作口径与 AI 聚焦标签全部由它派生。
#: 生成提示词（`_ai_fill_prompt`）、落库白名单（`update_market_scene`）、结果归一
#: （`_ai_fill_normalize`）、AI 聚焦（`_TARGET_LABEL`）四处共用；前端 `INTRO_SLOTS`
#: 只同步键序，文案走语言包。增删一段只改这里。
INTRO_SLOT_META = {
    "scope": {"label": "适用范围",
              "guide": "2 句内，写清覆盖哪类项目与触发，再用一句说明不做什么"},
    "requirements": {"label": "配置要求",
                     "guide": "**只列用户必须自己准备的外部凭据**，一行一项，例如「华为云 AK/SK」"
                              "「飞书机器人 Webhook」；**不要写平台内置凭据**（GitCode PAT、"
                              "GitHub Token、Gitee Token、仓库读写权限等都由平台托管，一律不写）；"
                              "不写工具安装、环境变量、命令；一项都不需要就写空字符串"},
    "products": {"label": "产出说明",
                 "guide": "**只写最终产物**，一行一项，例如「PR」「部署后的服务地址」「评审报告」；"
                          "不写中间产物、不写过程"},
    "review": {"label": "人工评审点",
               "guide": "最多 2 条，一行一项，写清哪类决策或风险必须由人拍板"},
}
INTRO_SLOTS = tuple(INTRO_SLOT_META)

#: AI 聚焦：除三张卡片外，每段介绍也能单独让 AI 重写
_TARGET_LABEL = {
    "base": "基本信息（display_name 与 description）",
    "tags": "标签（tags）与分类建议",
    "intro": "介绍（intro 全部字段）",
}
_TARGET_LABEL.update({k: f"介绍的「{v['label']}」（intro.{k}）" for k, v in INTRO_SLOT_META.items()})

# AI 填写字段上限（五源登记：① 与既有 skills ai-fill 同口径 ② 前端 .me-cnt 计数一致
# ③ 场景详情卡片的展示宽度 ④ intro 四段在卡片内单行渲染的行数上限 ⑤ 模型输出预算）
_SCENE_AI_DESC_MAX = 400          # 简介（与 skills ai-fill 一致）
_SCENE_AI_TAG_MAX = 6             # 标签个数
_SCENE_AI_NAME_MAX = 40           # 名称（前端 maxlength=40 同源）
_SCENE_AI_INTRO_MAX = 140         # 单段介绍（生成与落库同一口径，避免 140 生成 / 120 截断）
_SCENE_AI_INSTRUCTION_MAX = 500   # 用户补充要求进提示词的字数上限
_SCENE_AI_TAG_ITEM_MAX = 20       # 单个标签字数
_SCENE_AI_TARGET_MAX = 40         # 聚焦目标词的字数上限


def _scene_category_lines() -> "tuple[list, dict]":
    """取一次分类树，返回 (提示词行, {l1: {l2...}})；缺失时为空（不阻断生成）。"""
    lines: list[str] = []
    valid: dict[int, set[int]] = {}
    try:
        from src.domains.mgmt.user.db import list_scene_categories
        for c in list_scene_categories() or []:
            cid = int(c.get("id") or 0)
            kids = c.get("children") or []
            valid[cid] = {int(k.get("id") or 0) for k in kids}
            if kids:
                lines.append(f"- {c.get('id')}={c.get('name')}；"
                             f"子领域 " + "、".join(f"{k.get('id')}={k.get('name')}" for k in kids))
            else:
                lines.append(f"- {c.get('id')}={c.get('name')}")
    except Exception:  # noqa: BLE001 - 分类树缺失不阻断生成
        return [], {}
    return lines, valid


def _ai_fill_skill_lines(body: SceneAiFillRequest) -> list[str]:
    """节点技能 → 提示词行（agent:显示名，去重保序）。"""
    from src.domains.runtime.public import read_one_any

    skills: list[str] = []
    for node in body.nodes or []:
        if not isinstance(node, dict):
            continue
        name = str(node.get("skill") or "").strip()
        if not name or name in skills:
            continue
        agent = str(node.get("id") or node.get("tag") or "").strip()
        row = read_one_any("skill_display_name_official", (name,))
        label = (row or [None])[0] or name
        skills.append(f"{agent or '-'}:{label}")
    return skills


def _ai_fill_prompt(body: SceneAiFillRequest, skills: list[str], cat_lines: list[str]) -> str:
    """构造 AI 填写提示词（字段口径与上限全部来自具名常量）。"""
    target = (body.target or "").strip()
    target_line = ""
    if target not in ("", "all"):
        label = _TARGET_LABEL.get(target, target[:_SCENE_AI_TARGET_MAX])
        target_line = f"本次只重写：{label}，其它字段留空\n"
    instruction_line = ""
    if (body.instruction or "").strip():
        instruction_line = f"补充要求：{body.instruction.strip()[:_SCENE_AI_INSTRUCTION_MAX]}\n"
    return (
        "你是 Loop（流水线场景）详情页的信息编辑。请阅读下面的 Loop 配置，只输出一个 JSON 对象，"
        "不要代码块、不要解释。\n"
        "行文规范：\n"
        "- 主体统一用「该 Loop」，不复述标识名；Agent、Skill、PR、Issue、A2A、CI 等术语保留英文\n"
        "- 不写「业界领先」「高效全面」等不可核查的营销词，能量化就量化\n"
        "- 中文全角标点，禁止「→」或「->」流程箭头\n"
        "- 读者是使用者，不是实现者：只写他要准备什么、做什么、拿到什么，不解释内部机制\n"
        "字段要求：\n"
        f"- display_name: 不超过 {_SCENE_AI_NAME_MAX} 字的中文名称，体现业务结果而非节点名\n"
        f"- description: {_SCENE_AI_DESC_MAX} 字以内的简介，2-4 句\n"
        f"- tags: 最多 {_SCENE_AI_TAG_MAX} 个中文标签\n"
        "- intro: 对象，只输出 " + "/".join(INTRO_SLOTS) + " 这些键，"
        f"各不超过 {_SCENE_AI_INTRO_MAX} 字：\n"
        + "".join(f"  · {k}={v['label']}：{v['guide']}\n" for k, v in INTRO_SLOT_META.items())
        + "- 以上各行都用换行分隔，**禁止使用冒号或顿号的解释式写法**（不要写「名称：说明」），"
          "需要补充用途时用括号写在名称后面\n"
        + "- cat_l1_id / cat_l2_id: 从分类清单里选最贴近的一项，无法判断则填 0\n"
        + "分类清单：\n" + ("\n".join(cat_lines) or "- 无") + "\n"
        + f"当前字段：name={body.name or '-'}；display_name={body.display_name or '-'}；"
          f"description={body.description or '-'}\n"
        + "节点技能：\n" + ("\n".join(f"- {s}" for s in skills) or "- 无") + "\n"
        + instruction_line + target_line
        + "只输出 JSON：{\"display_name\": \"\", \"description\": \"\", \"tags\": [], "
          "\"intro\": {" + ", ".join(f'\"{k}\": \"\"' for k in INTRO_SLOTS) + "}, "
          "\"cat_l1_id\": 0, \"cat_l2_id\": 0}"
    )


def _ai_fill_normalize(data: dict, valid_l2: dict) -> dict:
    """模型输出归一：长度上限、去重、分类落树；空结果由调用方转 502。"""
    display = str(data.get("display_name") or "").strip()[:_SCENE_AI_NAME_MAX]
    desc = str(data.get("description") or "").strip()[:_SCENE_AI_DESC_MAX]
    tags: list[str] = []
    for t in (data.get("tags") if isinstance(data.get("tags"), list) else []):
        t = str(t or "").strip()
        if t and t not in tags:
            tags.append(t[:_SCENE_AI_TAG_ITEM_MAX])
        if len(tags) >= _SCENE_AI_TAG_MAX:
            break
    intro_in = data.get("intro") if isinstance(data.get("intro"), dict) else {}
    intro_out = {}
    for _k in INTRO_SLOTS:
        _v = str(intro_in.get(_k) or "").strip()
        if _v:
            intro_out[_k] = _v[:_SCENE_AI_INTRO_MAX]
    l1, l2 = int(data.get("cat_l1_id") or 0), int(data.get("cat_l2_id") or 0)
    if l1 or l2:
        if l1 not in valid_l2:
            l1, l2 = 0, 0
        elif l2 and l2 not in valid_l2.get(l1, set()):
            l2 = 0
    return {"display_name": display, "description": desc, "tags": tags,
            "intro": intro_out, "cat_l1_id": l1, "cat_l2_id": l2}


def _ai_fill_generate(body: SceneAiFillRequest) -> dict:
    """生成 Loop 元信息（同步核心函数，只被异步作业调用）。

    QA A4（PR #4659）：新增开放接口要求 <200ms 返回，而这里是一次 LLM 往返
    （耗时未测量，见 scene_ai_jobs 的 <undecided> 记录），
    因此对外只暴露「提交作业 + 轮询结果」两个端点，本函数不作为 HTTP 入口。
    """
    from src.kernel.llm import (AI_FILL_MAX_TOKENS, LLMConfigError, LLMRequestError,
                                chat_completion_result)

    skills = _ai_fill_skill_lines(body)
    cat_lines, valid_l2 = _scene_category_lines()
    prompt = _ai_fill_prompt(body, skills, cat_lines)
    try:
        result = chat_completion_result(prompt, max_tokens=AI_FILL_MAX_TOKENS,
                                        caller="scenes.ai_fill")
    except LLMConfigError as e:
        raise HTTPException(status_code=503, detail={"code": 503, "message": str(e)})
    except LLMRequestError as e:
        log.warning(f"scene ai-fill LLM call failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"AI 填写失败: {e}"})

    raw = getattr(result, "text", "") or ""
    try:
        m = re.search(r"\{.*\}", raw, re.S)
        data = json.loads(m.group(0)) if m else {}
    except Exception:  # noqa: BLE001 - 模型输出非严格 JSON 时按空结果处理
        data = {}
    out = _ai_fill_normalize(data, valid_l2)
    if not out["display_name"] and not out["description"] and not out["intro"]:
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "AI 未返回可用内容，请补充配置或稍后重试"})
    out["model"] = getattr(result, "model", "") or ""
    return out


@router.post("/market/ai-fill", operation_id="scenes_market_ai_fill",
             summary="Submit loop AI fill job",
             description=_UI_ONLY_NOTE + "Submits an async job that generates personal-loop metadata "
                         "(display_name/description/tags/intro) from the current node skills and an "
                         "optional instruction. Returns 202 with a job id; poll "
                         "`GET /scenes/market/ai-fill/{job_id}` for the result. Async keeps the new "
                         "endpoint well under the <200ms budget (one LLM round trip; latency is not measured).",
             status_code=202)
@audited
def market_ai_fill(body: SceneAiFillRequest, user: dict = Depends(require_no_session_token)):
    """提交 AI 填写作业（异步）：立即返回 job_id，前端轮询取结果。"""
    from src.domains.mgmt import scene_ai_jobs
    try:
        job_id = scene_ai_jobs.submit(lambda: _ai_fill_generate(body), kind="scene.ai_fill")
    except scene_ai_jobs.Busy as e:  # 并发/排队超限：明确的 429，不让前端无限期等
        raise HTTPException(status_code=429, detail={
            "code": 429, "error_code": "AI_FILL_BUSY", "message": str(e)})
    return {"job_id": job_id, "status": "running"}


@router.get("/market/ai-fill/{job_id}", operation_id="scenes_market_ai_fill_result",
            summary="Poll loop AI fill job",
            description=_UI_ONLY_NOTE + "Returns the async AI-fill job status: running / done (with result) / failed "
                        "(with error). Unknown or expired job ids return 404 and the caller should "
                        "resubmit.")
def market_ai_fill_result(job_id: str, user: dict = Depends(require_no_session_token)):
    """轮询 AI 填写作业：running / done / failed；作业过期或跨进程时 404（前端重提交）。"""
    from src.domains.mgmt import scene_ai_jobs
    payload = scene_ai_jobs.result(job_id)
    if payload is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "AI_FILL_JOB_NOT_FOUND",
            "message": "作业不存在或已过期，请重新发起"})
    return payload


@router.put("/{scene_id}", operation_id="scenes_update", summary="Update scene", description="Updates a scene (repo/user scope directly; official immutable).",
            dependencies=[Depends(require_no_session_token)])
@audited
def update_scene(scene_id: str, body: UpdateSceneRequest, user: dict = Depends(require_org_member),
                 repo: str = "", request: Request = None):
    """更新场景（repo/user scope 直接更新，official 不可修改）。

    Issue #3943 复审：user 由 require_org_member 注入组织上下文（X-Org-ID），
    linked_repos 校验走与 advanced-options 相同的组织隔离；路由级
    dependencies 保留 require_no_session_token（tk_/tko_ 仍 403）。
    """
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

    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})
    _require_scene_repo_read(user, repo_key)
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
                                   user.get("org_id") or "",
                                   existing_nodes=existing.get("nodes") or [])
        # Issue #4443：存量场景只 WARN 不阻断（灰度分级，避免卡住既有配置的日常修订）
        _validate_scene_pool_capability(nodes_json, is_new=False)
    # Issue #3508：候选范围清洗——非法/悬空引擎 ID 不落库，保存后配置真实生效
    _orig_nodes_json = nodes_json
    nodes_json = _sanitize_scene_engine_ids(nodes_json)
    if repo_key and body.nodes:
        # 清洗后绑定为空但提交时非空（原绑定全部悬空/非法）→ 显式 400 让用户重选。
        # 空绑定语义 = 广播（get_scene_pool_engine_ids），静默落空会把任务派发到
        # 用户未选择的引擎，与「保存配置真实生效」相反；对非 SRE 角色同样拦截。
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
    # Issue #1208 D11：保存端透明升格（绑定值一律写 uids 清 ids，前端回读 uid 形态）
    _upgrade_scene_nodes_uid(nodes_json)

    # PR 订阅开启时校验：QA 节点必须启用且有 skill
    _pr_sub_on = body.pr_subscription_enabled
    if _pr_sub_on is None:
        _pr_sub_on = bool(existing.get("pr_subscription_enabled", 0))
    if _pr_sub_on:
        # body.nodes 为空时从数据库已有场景查 QA 节点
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

    # body.nodes 为空时不覆盖已有 nodes（只更新 pr_subscription_enabled 等字段）
    _update_nodes = nodes_json if body.nodes else existing.get("nodes", [])
    # Issue #3943：更新路径同样校验关联仓库权限/上限；None=不更新，[]=清空。
    # 校验前移到审计/技能固化等副作用之前，避免 403 被拒请求仍落审计行。
    _linked_repos = None if body.linked_repos is None else _normalize_linked_repos(user, body.linked_repos)
    _operator_id = str(user.get("id") or "")
    # Issue #1758/#5187: 保存即拦截——repo 级场景按名引用 owner 不可用的 user 技能拒绝 →
    # 400；与详情/派发同口径（传 scene_id + 当前操作者），owner 可用的显式绑定放行。
    if repo_key and body.nodes:
        _validate_scene_skill_scope(_update_nodes, repo_key, scene_id=scene_id,
                                    operator_id=_operator_id)
        # Issue #5461：插件 scope 判官（user 档需显式确认；未安装降级 plugin_pending）
        _validate_scene_plugin_scope(_update_nodes, repo_key, user_id=user.get("id") or "")
        # Issue #3789：保存时解析并固化 skill_id（派发以 id 为权威）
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
    # MR !3108 架构复审 C-2：linked_repos 写入留痕（仅当本次请求携带该字段时记；
    # None=不更新不落审计行，避免噪音放大）
    if _linked_repos is not None:
        _audit_scene_linked_repos_set("update", scene_id, repo_key, _linked_repos, user, request)
    return {"message": "场景更新成功"}

@router.delete("/{scene_id}", operation_id="scenes_delete", summary="Delete scene", description="Deletes a custom scene (soft delete; official undeletable).")
@audited
def delete_scene(scene_id: str, user: dict = Depends(require_no_session_token), repo: str = ""):
    """删除自定义场景（软删除，官方场景不可删除）"""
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

    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})
    _require_scene_repo_read(user, repo_key)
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
    """收集场景节点技能 scope 冲突（Issue #657 / #1564 / #1758 / #6249）。

    Issue #6249：单一来源委托 ``scene_skill_scope.evaluate_scene_consistency``，
    本函数只做 projection（返回 violations[]），不再自建第二份逐节点循环。
    """
    from src.api.scene_skill_scope import evaluate_scene_consistency
    agg = evaluate_scene_consistency(
        nodes, repo_key, expected_scope or "repo",
        scene_id=scene_id, operator_id=user_id, cache=cache)
    return list(agg.get("violations") or [])

_SCENE_SCOPE_VIOLATION_FIELDS = ("node_id", "node_tag", "skill",
                                "actual_scope", "expected_scope")

def _project_scene_scope_violation(v: dict) -> dict:
    """对外 violations[] 的唯一裁剪点（Issue #1564）：去掉内部 owner_id 等字段。

    Issue #6249 的根因与修复路径放在 400 detail 顶层（root_cause / repair_paths），
    不扩展 violations[] 既有字段集，避免破坏前端/测试的字段契约。
    """
    return {k: v[k] for k in _SCENE_SCOPE_VIOLATION_FIELDS}


def _repair_scene_skill_scope_nodes(nodes: list, violations: list, mode: str,
                                    repo_display: str, user: dict):
    """Issue #6499：按体检结果修复单场景节点，返回 (nodes, actions)。

    ``copy``：调用「个人技能复制为仓库技能」接口后保留节点引用（幂等）；复制失败
    （OBS/403/存储不可用）只登记跳过、不改写节点——请求复制的语义不能被静默替换成
    破坏性 unbind。
    ``unbind``：清空不匹配引用，原名写入 ``skill_pending`` 供重新选择。
    ``scope_lookup_error`` 等环境类冲突不做自动改写，只登记跳过原因。
    """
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
            except Exception as e:  # noqa: BLE001 - 复制失败跳过不改写（禁止回落 unbind）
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
    """Issue #5461：插件 scope violations[] 对外裁剪（字段与技能侧同构）。"""
    fields = ("node_id", "node_tag", "plugin", "actual_scope", "expected_scope")
    return {k: v[k] for k in fields}


def _collect_scene_plugin_scope_violations(nodes: list, repo_key: str,
                                           expected_scope: str = "repo",
                                           user_id: str | int = "") -> list:
    """Issue #5461：收集节点插件 scope 冲突，同时同步 plugin_pending 降级标记。

    判定统一走单一判官 ``scene_plugin_scope.evaluate``：
    - repo 场景按名引用 user 档插件 → 冲突（400）；
    - 显式确认标记（node.plugin_user_confirmed / 条目 confirmed）→ 放行；
    - 未安装/不在市场 → 降级 ``plugin_pending``，不阻塞保存。
    """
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
    """Issue #5461：保存/应用前插件 scope 校验；冲突抛 HTTPException(400)。"""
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
    """Issue #4041：复制/市场应用/体验前剥离 user 档个人技能节点。

    显式同仓保存允许 user 档（个人资产由全仓共享），但复制/应用/体验会把
    个人技能带进目标场景——这里统一清 ``skill_id``/``skill``，原名写入
    ``skill_pending``，由目标仓库重新选择。判定仍走单一判官 ``evaluate``：
    读取其 ``actual_scope``（对 enabled=False 的节点强制探测，仍要剥离）。

    fail-closed：判定或 DB 查询异常时无法证明节点不是 user 档，按个人技能处理
    （同样剥离并告警），确保 DB 故障期间不会把他人 ``skill_id`` 带进目标仓。
    返回被剥离节点清单 ``[{node_id, skill, owner}]``（供回执展示）。
    """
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
        except Exception as e:  # noqa: BLE001 - 判定失败按 user 档 fail-closed 剥离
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
    """Issue #5461：复制/应用/体验前剥离 user 档个人插件（对标 _strip_personal_skills）。

    跨仓库搬运场景时个人插件不可移植：从节点 ``plugins`` 移除并写入
    ``plugin_pending``（待目标仓库重新选择/安装），判定走单一判官
    ``scene_plugin_scope.evaluate``。返回被剥离清单供回执展示。
    """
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
    """Issue #3789：应用/复制场景模板前，清掉「当前仓库不可用」的显式 skill_id。

    市场模板是跨仓共享配置：迁移/保存按模板属仓写入的 repo 档 ``skill_id`` 若直接
    按 id 校验，跨仓应用会被判 owner 不一致而 400（scene_skill_scope.evaluate）。
    这里只清掉不可移植（他仓 repo 档）与已失效（技能已删/停用）的 id，保留技能名，
    随后由 ``_persist_scene_skill_ids`` 按目标 repo_key 重新解析固化。
    返回清掉的节点数。
    """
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
            # 非数字脏值同样清掉，避免派发按 id 命中失败
            if "skill_id" in node:
                node.pop("skill_id", None)
            continue
        try:
            row = get_skill_by_id(_sid)
        except Exception as e:  # noqa: BLE001 - 读失败不阻断应用，交由后续按名解析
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
    """QA C3 / Issue #4041：repo 场景写入 user 档显式绑定必须落审计留痕。

    与 ``_persist_scene_skill_ids`` 同一判定口径（skill 行 scope==user 即显式
    绑定）；两入口（create/update）共用本函数，detail 不落明文口令。
    """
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
        except Exception as e:  # noqa: BLE001 - 审计失败不阻断保存（留运行日志）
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
    """Issue #3789：保存/应用前把节点技能名解析为 skill_id 并就地固化。

    统一走单一 scope 判官 ``scene_skill_scope.evaluate``（repo 场景口径）：
    - 解析命中 repo/official 档 → 写回 ``skill_id`` 与规范 ``skill`` 名；
    - 内置包形态（不在 skill 表）→ 保持原样，派发时按名字降级；
    - scope 冲突已在保存校验阶段拦截（不会到这里）；
    返回发生变更的节点数（供应用链路判断是否回写场景）。
    幂等：skill_id 已一致时不再变更。
    """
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
            # 悬空/失效 id（技能已删/停用、名字也不在 skill 表）→ 清掉，避免派发继续
            # 打 skill_id invalid/inactive 降级告警（与迁移同口径，Issue #3789 Low）
            if int(node.get("skill_id") or 0):
                node.pop("skill_id", None)
                changed += 1
            continue
        _canonical = result.get("skill") or _name
        if int(node.get("skill_id") or 0) != _sid or node.get("skill") != _canonical:
            node["skill_id"] = _sid
            node["skill"] = _canonical
            changed += 1
        # Issue #4040：已显式收敛到 repo/official，清掉历史 skill_pending 待重选标记
        if node.pop("skill_pending", None) is not None:
            changed += 1
    return changed


def _scene_scope_save_degrade() -> bool:
    """保存/更新期 scope 冲突是否降级为告警（Issue #6249，默认硬拒绝）。

    ``GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH=warn|allow|degrade`` 时放行并留痕，
    供存量不匹配场景在升级期平滑过渡；未配置时保持硬拒绝（deny）。
    """
    _val = (os.environ.get("GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH") or "").strip().lower()
    return _val in ("warn", "allow", "degrade")


def _validate_scene_skill_scope(nodes: list, repo_key: str,
                                expected_scope: str = "repo",
                                *, scene_id: str = "", operator_id=""):
    """场景节点技能 scope 校验（Issue #657 / #1564 / #1758 / #6249）：冲突时抛 400。

    判定与「根因 + 修复路径」产出统一走共享校验函数
    ``scene_skill_scope.evaluate_scene_consistency``（保存/更新与派发前置同源）。

    Issue #1564：收集式校验，400 detail 一次性返回全部冲突节点
    violations[]（供前端整表单标红），同时保留顶层 skill/actual_scope/expected_scope。
    Issue #6249：400 额外返回 ``root_cause``（scope_mismatch）与 ``repair_paths``
    （至少一条可执行修复路径）；``GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH=warn`` 时降级告警放行。
    """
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
    """为仓库应用指定场景"""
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

    # 场景标识静默回退防护（grape-kit 测试报告 P4）：get_pipeline_config 在 scene_id
    # 未命中时回落到 pipelines.json 的 default，并把 fallback=True 标在结果里。
    # 写路径（apply）绝不能接受这个回落：传 market 数字 id / 拼错的名字，会以 200
    # 「场景 '通用开发' 已应用」把 default 的节点技能与引擎绑定写进仓库——用户以为
    # 切了 A 场景，实际被改成 default，且响应体没有任何提示。这里直接 404，并把
    # 本仓库可用的 scene_id 一并返回，让调用方一次拿到正确标识。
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

    # Issue #657/#5187: 节点技能 scope 校验（repo 级场景不可按名引用 owner 不可用的
    # user 级技能；显式有效 skill_id 放行见 Issue #4041），Pass 1 只读阶段拦截
    _validate_scene_skill_scope(nodes, repo_key, scene_id=body.scene_id,
                                operator_id=user.get("id") or 0)
    # Issue #5461：应用前插件 scope 判官（未安装降级 plugin_pending，不阻塞应用）
    _validate_scene_plugin_scope(nodes, repo_key, user_id=user.get("id") or "")
    # Issue #3789：应用时同样解析并固化 skill_id；有变更则回写场景配置
    if _persist_scene_skill_ids(nodes, repo_key, body.scene_id,
                                operator_id=user.get("id") or 0):
        try:
            from src.domains.mgmt.pipeline_config import update_custom_scene
            update_custom_scene(body.scene_id, repo_key, nodes=nodes)
        except Exception as _pe:
            log.warning(f"apply_scene: persist skill_id failed (scene={body.scene_id}): {_pe}")

    # R25.9 回声治理：应用场景不触碰 token（原 get_repo_token_with_refresh 把 bot/用户级
    # token 回填 session，第 1 级命中 bot token → 自循环检测放行 bot 评论 → 回声）。
    # upsert 传 None = 保留既有 session token。
    updated = 0
    node_receipts = []
    skipped_receipts = []
    with db_lock:
        c = db.cursor()
        # Issue #524: Pass 1——先逐节点解析引擎选择（只读，不落库），产出结构化回执
        _pending = []  # (node_receipt, agent_type, skill, runtime_id, node_skill_id)
        for node in nodes:
            # Issue #955：节点 id 即角色名（id 优先、tag 兜底）——tag 为中文阶段名
            # 的节点在 apply 路径也按 id 角色解析引擎绑定，不再取展示 tag
            agent_type = node_agent_role(node)
            skill = node.get("skill", "")
            if not agent_type or not skill:
                continue
            # 跳过场景中 enabled=false 的 agent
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
                # 优先使用场景 node 配置 engine_runtime_ids：选第一个 online 且 healthy 的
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
                    # Issue #524: 声明引擎存在但全部不健康/离线 → skipped（不再静默回退旧绑定）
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
                    # 场景未声明引擎 → 旧回退链：session 旧绑定 → 默认引擎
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

        # Issue #524: strict 模式——任一声明引擎不健康的节点 skipped → 整单拒绝（Pass 1 未落库）
        if body.strict and skipped_receipts:
            _skip_desc = "; ".join(
                f"{r['agent_type']}: {r['reason']}" for r in skipped_receipts)
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": (f"场景 '{cfg.get('name', body.scene_id)}' 应用被拒绝（strict 模式，"
                            f"{len(skipped_receipts)} 个节点声明引擎不健康）：{_skip_desc}"),
                "nodes": node_receipts,
            })

        # Pass 2——对 applied 节点落库（strict 已在落库前拒绝）
        # Issue #3789：节点 skill_id 权威（repo/official 档），无 id 时按
        # repo→official 名字降级；不再用 user 档名字解析，避免同名误绑。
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

    # Issue #1089 挂点①：节点插件凭据协商（应用场景时弹凭据配置；软引用不阻塞）
    try:
        credential_required = _collect_plugin_credential_requirements(
            nodes, user.get("id", 0), repo_key=repo_key)
    except Exception as _e:
        log.warning(f"apply_scene: collect plugin credential requirements failed: {_e}")
        credential_required = []
    # Issue #5515：节点声明但未安装的插件清单（采集异常兜底 []，不阻塞 apply）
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
    """获取当前选中仓库（从前端 header 上下文，这里用 placeholder）"""
    # FastAPI 无 session 级仓库选择；前端通过 query param 或 header 传
    # 这里返回 None，调用方会用 user 信息或其他方式获取 repo
    return None

def _merge_preset_custom_fields(scene_id: str, repo_key: str, preset_json: str = "[]") -> None:
    """将场景预置自定义参数声明合并到 devops_pipeline_scene.advanced_options（Issue #246）。

    - preset 声明来自 scene_market.preset_custom_fields（scene.json custom_fields 数组）
    - 仅在 custom_fields 中不存在同名项时追加（不覆盖用户已有配置）
    - preset 项标注 preset=true，preyset 声明持久化为 advanced_options.preset_custom_fields
    """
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
    from src.kernel.scene_custom_env import encrypt_custom_fields as _encrypt_custom_fields
    # 声明持久化，供 preset 变更/重启用
    opts["preset_custom_fields"] = _encrypt_custom_fields(preset_decls)
    opts["custom_fields"] = _encrypt_custom_fields(opts.get("custom_fields", []) or [])

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE devops_pipeline_scene SET advanced_options=?, updated_at=? "
            "WHERE scene_id=? AND repo_key=? AND is_active=1",
            (_j.dumps(opts, ensure_ascii=False), now, scene_id, repo_key))
        db.commit()
    # 写路径立即失效场景缓存（含该仓库的 PR 订阅批量键），避免派发在 TTL 窗口内读旧值。
    try:
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        invalidate_scene_cache(scene_id, repo_key)
    except Exception as _e:
        log.warning(f"merge_preset_custom_fields: invalidate_scene_cache failed: {_e}")
    if appended:
        log.info(f"merge_preset_custom_fields: scene={scene_id} repo={repo_key} appended={appended}")

class SceneNodeSkillBody(BaseModel):
    """节点级换技能：只改一个节点的 skill_id/skill，其余节点与字段原样保留。"""
    skill_id: int
    skill: str = ""       # 可选：技能名（缺省按 skill_id 反查，避免客户端自己拼错）
    strict: bool = False  # true=同步校验引擎可用性（与 scenes/apply 的 strict 同义）


@router.patch("/{scene_id}/nodes/{node_id}/skill", operation_id="scenes_node_skill_set",
              summary="Set one scene node's skill",
              description=("Replaces the skill bound to a single node and leaves every other node untouched. "
                           "Validates the skill exists/is active, that a repo-scoped scene does not reference a "
                           "user-scoped skill, then reads the scene back and returns the node. Use this instead of "
                           "re-submitting the whole scene for a one-skill change."))
@audited
def set_scene_node_skill(scene_id: str, node_id: str, body: SceneNodeSkillBody,
                         user: dict = Depends(require_no_session_token), repo: str = ""):
    """节点级换技能（宿主实测 D5 缺口：此前只能整场景 PUT 才能换一个节点的技能）。

    语义三条：
    1. 只动目标节点：nodes 里其它节点逐字段保留（含 engine_runtime_ids/enabled/tag）。
    2. 校验与保存同源：节点角色枚举、引擎归属、技能 scope 三条规则一个不减
       （复用 create/update 的 _validate_* 与 _rt_scenes.skills_by_ids）。
    3. 写后回读：返回改后的节点与全量 nodes，调用方不必再 GET 一次。
    """
    from src.domains.mgmt.pipeline_config import (
        update_custom_scene, _query_scene_by_id, invalidate_scene_cache, _query_scenes_from_db,
    )

    repo_arg = (repo or "").strip()
    if not repo_arg:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库（repo=owner/name）"})
    repo_key = _resolve_repo_key(repo_arg)
    # QA round-7 F1（A9）：仓库级写端点必须做仓库访问鉴权——节点技能绑定可改变
    # 后续执行的能力面，任意登录用户不得改他人仓库的场景副本。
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

    # 与保存同源的三条校验（角色枚举 / 引擎归属 / repo 场景不得引用 user 技能）
    _validate_scene_node_roles(nodes)
    _validate_scene_nodes(nodes)  # Issue #5999：skill 或 soul 至少其一
    try:
        _validate_scene_engine_ids(nodes, repo_key, user.get("username") or "",
                                   user.get("org_id") or "",
                                   existing_nodes=existing.get("nodes") or [])
    except HTTPException:
        raise
    _validate_scene_skill_scope(nodes, repo_key, scene_id=scene_id,
                                operator_id=user.get("id") or 0)

    update_custom_scene(scene_id=scene_id, repo_key=repo_key, nodes=nodes)
    try:
        invalidate_scene_cache()
    except Exception as _e:  # 缓存失效失败不阻断写入结果
        log.warning(f"set_scene_node_skill: invalidate_scene_cache failed: {_e}")

    after = _query_scene_by_id(scene_id, repo_key=repo_key) or {}
    after_nodes = [n for n in (after.get("nodes") or []) if isinstance(n, dict)]
    node_after = next((n for n in after_nodes
                       if target in (str(n.get("id") or ""), str(n.get("tag") or ""))), None)
    log.info(f"scene node skill set: scene={scene_id} repo={repo_key} node={target} "
             f"{before.get('skill_id')}->{body.skill_id} by={user.get('username')}")
    # QA F3（Gate 2）：节点级换技能是能力面写操作——补审计（谁在何时把某节点技能换成哪个 id）。
    # 审计失败只告警不回滚（与 issue_review_decided 同口径）。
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
    """节点级插件改绑：只改一个节点的插件清单，其余节点与字段原样保留。"""
    plugins: list = []           # 插件名列表（可为空 = 解绑全部）
    confirmed: list = []         # 个人档插件显式确认名单（repo 场景共享个人资产）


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
    """节点级插件改绑（对标 skills 单点改绑：只动目标节点 + 写后回读 + 审计）。"""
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
    # PATCH 是整体替换该节点插件清单：被移出新清单的旧 plugin_pending 已失去
    # 绑定关系，必须一并剔除，否则写后回读/响应仍会带出残留 pending（QA 复审）。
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
    except Exception as _e:  # noqa: BLE001
        log.warning(f"set_scene_node_plugins: invalidate_scene_cache failed: {_e}")

    after = _query_scene_by_id(scene_id, repo_key=repo_key) or {}
    after_nodes = [n for n in (after.get("nodes") or []) if isinstance(n, dict)]
    node_after = next((n for n in after_nodes
                       if target in (str(n.get("id") or ""),
                                     str(n.get("tag") or ""))), None)
    pending = list((node_after or {}).get("plugin_pending") or [])
    # Issue #6913：声明不等于装载——保存后显式标出目标 runtime 不会装载的插件，
    # 避免「保存成功、无 pending、无错误」的静默失效（派发时会 reconcile 进期望插件）。
    # 解析失败保持 None 并附错误位：空列表是「全部已装载」，不能与「无法判定」同形。
    declared_not_loaded = None
    declared_not_loaded_error = ""
    try:
        from src.domains.runtime.engine.plugin_state import declared_not_loaded_plugins
        # 角色 = 派发阶段的 tag（engine_capabilities 标签匹配的角色），节点 id 只是
        # 场景内唯一键，标准场景 id≠tag（如 id=org_dispatch/tag=coding），用 id 会把
        # 已绑定引擎误判为角色无候选，声明被无条件报为不会装载。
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
    except Exception as _ae:  # noqa: BLE001 - 审计失败不回滚写操作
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
    custom_fields: list = []   # [{name: str, value: str, is_secret: bool?, scope?: list}]
    linked_repos: list = []    # [{repo_key: str, branch: str}] — Issue #242
    # Issue #7085：交办尾句模板声明。None=保留库内既有声明（旧客户端全量保存不会抹掉），
    # ""=清除声明并回退默认模板。
    a2a_tail_template: str | None = None
    evaluation_type: str | None = None


def _normalize_handoff_declaration(name: str, value, allowed: frozenset[str],
                                   keep: str = "") -> str:
    """归一交办尾句声明；None 保留既有值，非法取值 400。"""
    if value is None:
        return keep
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized and normalized not in allowed:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"{name} 非法，可选值: {'/'.join(sorted(allowed))}（留空表示未声明）"})
    return normalized


def _validate_linked_repo_access(user: dict, linked_repos: list) -> None:
    """校验关联仓库均在当前用户可操作集合内（Issue #3943）。

    未托管仓库同样允许，但必须属于用户可操作的仓库；无权限直接 403，
    防止选择面扩大后引入越权关联。internal / 直调（无 user id）跳过校验。

    跨平台越权防护：带平台前缀的 repo_key 精确匹配，只有历史裸键（无前缀）
    才退回跨平台候选集，避免 ``github:org/x`` 被 ``gitcode:org/x`` 的授权命中。
    """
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
    """MR !3108 架构复审 C-2：linked_repos 是跨仓协同的授权面写操作，三条成功
    写入路径（create / update / advanced-options PUT）统一留痕，与同文件
    scene_pin / scene_copy / scene_node_skill_set 同口径；审计失败只告警不回滚。
    detail 只记 scene_id/repo_key/action、linked 数量与 repo_key 摘要，不落分支细节。
    """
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
    """规范化并校验关联仓库（Issue #3943 三条写入路径统一收口）。

    create_scene / update_scene / advanced-options 均落库 linked_repos，
    任何一条都能绕过权限校验或上限，因此统一在此：
    - 结构归一为 ``[{repo_key, branch}]``，branch 缺省 ``main``；
    - 上限 5 个；
    - 按当前用户可操作仓库集合强校验（未托管仓库同样适用），无权限 403。
    """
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
    """读取场景高级选项（工作分支 + 自定义 key:value）"""
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    import json as _json

    repo_key = ""
    if repo:
        repo_key = _resolve_repo_key(repo)
    if not repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "需要选择仓库"})

    _require_scene_repo_read(user, repo_key)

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
            # Issue #885: is_secret 字段不再明文返回——占位（value:"" + has_value 标记），
            # 按需取回明文走 POST /{scene_id}/advanced-options/reveal（对齐 #474 模式）；
            # 非 secret 字段保持明文返回（原行为）。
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
    # linked_repos 也可能存在独立列中（create_scene 直接写入）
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

# ===== Issue #885: 场景自定义变量密钥字段按需取回明文（对齐 #474 reveal 模式）=====
# GET advanced-options 已收敛为占位（is_secret → value:"" + has_value）；
# 需要查看明文时走本接口：密码二次确认 + 审计日志（不落明文）+ 当次返回
# （Cache-Control: no-store）+ 高频取回限流（复用 #474 的 reveal 日志表，429）。
class SceneAdvancedOptionsRevealBody(BaseModel):
    name: str = ""       # custom_field 变量名（大写）
    password: str = ""   # 二次确认：当前 Grape 密码

@router.post("/{scene_id}/advanced-options/reveal", operation_id="scenes_advanced_options_reveal", summary="Reveal a scene custom-field secret once", description="Returns the plaintext value of one is_secret custom field once, after the user re-enters their Grape password. The response carries Cache-Control: no-store and a successful reveal is written to the audit log (scene/repo/field only, never the secret). Repeated reveals within a short window are rate-limited (429).")
@audited
def reveal_advanced_options_secret(scene_id: str, body: SceneAdvancedOptionsRevealBody,
                                   user: dict = Depends(require_no_session_token),
                                   repo: str = "", request: Request = None, response: Response = None):
    """按需取回场景自定义变量密钥明文（一次性，Issue #885）。

    - 前置：repo 归属校验（check_repo_access）+ 场景存在 + 字段存在且 is_secret
    - 二次确认：重新输入当前 Grape 密码（未设密码 → 400 + need_set_password）
    - 审计：scene_secret_reveal，detail 仅含 scene_id/repo_key/name，不落明文值
    - 明文仅当次返回：Cache-Control: no-store
    - 高频告警：窗口内取回次数达到阈值 → 429（复用 #474 reveal 日志表计数）
    """
    from src.kernel.session_manager import db, db_lock
    from src.kernel.scene_custom_env import normalize_custom_field, decrypt_secret_value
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

    # 二次确认：重新输入当前密码（与 #474 reveal 一致，密码校验前置于字段枚举之前，
    # 防止无正确密码探测密钥字段存在性/配置状态）
    from src.domains.mgmt.auth.password import verify_password
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
    account = get_grape_account_by_id(user["id"]) or {}
    password_hash = account.get("password_hash") or ""
    if not password_hash:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "请先设置 Grape 密码后再取回明文", "need_set_password": True})
    if not verify_password(body.password or "", password_hash):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "当前密码错误"})

    # 读取场景存储的 custom_fields（明文在库内，接口层不下发）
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
    value = decrypt_secret_value(target.get("value") or "")
    if not value:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "该配置项未配置值"})

    # 高频取回告警：窗口内已达阈值 → 拒绝并提示（复用 #474 计数表）
    if _count_reveals_in_window(user["id"]) >= _REVEAL_MAX_PER_WINDOW:
        ip = request.client.host if request and request.client else ""
        log.warning(f"scene secret reveal high-frequency: user={user['id']} scene={scene_id} "
                    f"repo={repo_key} field={name} ip={ip}")
        raise HTTPException(status_code=429, detail={
            "code": 429, "message": "明文取回过于频繁，请稍后再试"})

    # 审计：谁/何时/取了哪个场景的哪个字段（detail 不含明文）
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
    """保存场景高级选项（工作分支 + 自定义 key:value）。

    Issue #3943 复审：本端点契约与同资源 GET 均为 user_only——
    require_org_member 只负责解析组织上下文（不做 USER_SCOPE 校验），
    故用路由级 dependencies 保留 require_no_session_token：tk_/tko_ → 403，
    API Key / JWT / internal 放行，不改变权限模型（Spec Out of Scope）。
    """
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
    _require_scene_repo_read(user, repo_key)
    _require_scene_repo_write(user, repo_key, "repo.scene.update")

    # 校验 work_branch 非空（强制字段）
    if not body.work_branch or not body.work_branch.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "工作分支不能为空"})

    # 校验场景存在
    existing = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not existing:
        # 评审定案（C3）：这不是 bug 而是作用域语义——高级选项只挂在「仓库级场景副本」上，
        # 内建 default / 市场数字 id 本来就不是仓库场景，写不进来是设计如此。
        # 老文案「场景不存在」把人引向「是不是删了」，改成给出可执行路径。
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

    # 校验 custom_fields name 非空/大写/保留冲突且不重复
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
        # scope 校验：数组内每项必须为合法枚举；全部非法 → 400（部分非法在 normalize 时剔除）
        _raw_scope = f.get("scope") if isinstance(f, dict) else None
        if _raw_scope:
            from src.kernel.scene_custom_env import _SCOPE_SET
            _items = _raw_scope if isinstance(_raw_scope, (list, tuple, set)) else [_raw_scope]
            _valid_items = {(str(x) or "").strip().lower() for x in _items if x not in (None, "")}
            if _valid_items and not (_valid_items & _SCOPE_SET):
                raise HTTPException(
                    status_code=400,
                    detail={"code": 400, "message": f"配置项 '{_n}' 的 scope 非法，可选值: all/vod/issue/coding/qa/sre"})

    # Issue #3943：格式归一 + 5 个上限 + 用户可操作集合强校验（create/update/本路径统一收口）
    _linked_repos = _normalize_linked_repos(user, getattr(body, 'linked_repos', None) or [])

    _custom_fields = [normalize_custom_field(f) for f in (body.custom_fields or []) if isinstance(f, dict)]
    _custom_fields = [f for f in _custom_fields if f.get("name")]
    # 读库内现有 advanced_options（preset 声明 + 既有值），预置参数保护
    from src.kernel.scene_custom_env import normalize_scope as _normalize_scope
    _old_ao = {}
    _old_cf_map = {}      # name -> 完整旧项
    _preset_decl_map = {} # name -> preset 声明（preset_custom_fields 来源）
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
        # preset 声明：优先库内 preset_custom_fields，其次 custom_fields 里的 preset:true 项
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

    # 前端掩码回显（value=********）→ keep_value 标记：value 视为未修改，保留旧值（不受 is_secret 限制）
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

    # ── preset 保护：合并声明、锁定字段、禁止丢失 ──
    # 1) 库内 preset 声明全部保留（前端未提交也不能删）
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
    # 2) preset 项字段锁定：name/scope/is_secret/preset 以声明为准，仅 value 取前端提交（或旧值）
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
    # 3) 非 preset 项显式标注 preset=false
    for _f in _custom_fields:
        if _f.get("name") not in _preset_decl_map:
            _f["preset"] = False

    from src.kernel.scene_custom_env import encrypt_custom_fields as _encrypt_custom_fields
    _custom_fields = _encrypt_custom_fields(_custom_fields)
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
            # Issue #242: 同步写入独立 linked_repos 列（便于查询时直接读取）
            try:
                c.execute(
                    "UPDATE devops_pipeline_scene SET linked_repos=? WHERE scene_id=? AND repo_key=? AND is_active=1",
                    (_json.dumps(_linked_repos, ensure_ascii=False), scene_id, repo_key))
            except Exception:
                pass  # 列不存在时忽略（兼容旧库）
            db.commit()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    # 交办尾句模板经 advanced_options 下发，读侧 get_pipeline_config 有进程缓存；
    # 不失效会让模板切换滞后一个 TTL。
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache(scene_id, repo_key)
    log.info(f"Advanced options saved: scene={scene_id} repo={repo_key} work_branch={body.work_branch} linked_repos={len(_linked_repos)}")
    # 写路径立即失效场景缓存（含该仓库的 PR 订阅批量键），避免派发在 TTL 窗口内按旧 work_branch 匹配。
    try:
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        invalidate_scene_cache(scene_id, repo_key)
    except Exception as _e:
        log.warning(f"save_advanced_options: invalidate_scene_cache failed: {_e}")
    # MR !3108 架构复审 C-2：linked_repos 写入留痕（成功路径，PUT 全量覆盖语义）
    _audit_scene_linked_repos_set("advanced_options", scene_id, repo_key, _linked_repos, user)
    return {"message": "高级选项已保存"}

class SceneDeployUrlBody(BaseModel):
    deploy_url: str = ""

def _scene_deploy_url_guard(scene_id: str, repo: str, user: dict, write_capability: str = "") -> str:
    """场景级 deploy-url 端点公共前置：repo 解析 + 归属校验，返回 repo_key。

    ``write_capability`` 非空 = PUT 落库端点在读可见之外还要写权威（Issue #6981）。
    """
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
    """获取场景级访问地址（每场景独立一条；不影响需求中心仓库级 deploy_url）"""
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
    """登记/编辑场景级访问地址（校验与需求中心一致：http(s) 前缀 + ≤512；空串清除）"""
    from src.kernel.session_manager import db, db_lock
    # 复用 #446 的 XSS 防护校验（与 src/domains/mgmt/routes/repos.py set_deploy_url 同一规则）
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

# ── Issue #501：单场景引擎在线状态（按需探测，从 with-pipeline 抽出） ──────────
# 由 weekly-10 迁入（原实现 src/api/routes/scenes.py）。


add_subgroup_routes(router)
