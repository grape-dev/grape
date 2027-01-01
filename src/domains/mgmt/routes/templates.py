from src.kernel.audit.decorators import audited

import json, os, re, asyncio, base64

from fastapi import APIRouter, HTTPException, Depends

from pydantic import BaseModel

from src.api.deps import require_no_session_token, require_org_member

from src.kernel.config import log, CONFIG_DIR, EXAMPLE_DIR

from src.domains.mgmt.user.repo_manager import (
    create_repo,
    get_user_gitcode_login,
    precheck_template_source,
    push_template_to_repo,
    TemplateSourceUnavailable,
)


router = APIRouter(prefix="/api/project-templates", tags=["project-templates"])

_CONFIG_PATH = os.path.join(CONFIG_DIR, "project-templates.json")

_REPO_NAME_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")

def _load_templates() -> dict:
    if not os.path.exists(_CONFIG_PATH):
        log.warning("project-templates.json not found")
        return {"categories": []}
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"categories": []}
    except Exception as e:
        log.warning(f"Failed to load project-templates.json: {e}")
        return {"categories": []}

def _find_template(template_id: str) -> dict | None:
    for cat in _load_templates().get("categories", []):
        for t in cat.get("templates", []):
            if t.get("id") == template_id:
                ctx = dict(cat)
                ctx["template"] = t
                return ctx
    return None

def _load_global_bot_config(provider: str = "gitcode") -> tuple[str, str]:
    from src.domains.mgmt.user.db import get_global_bot_token_for
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    return get_global_bot_token_for(provider), resolve_bot_username(provider)


@router.get("", operation_id="project_templates_list", summary="List template categories", description="Lists configured template categories and templates.")
def list_templates(user: dict = Depends(require_no_session_token)):
    data = _load_templates()
    return {"categories": data.get("categories", [])}

@router.get("/{template_id}/readme", operation_id="project_template_readme", summary="Get template README", description="Gets template README (local preferred; git sources fetched from GitCode/GitHub).")
def get_template_readme(template_id: str, user: dict = Depends(require_no_session_token)):
    ctx = _find_template(template_id)
    if not ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{template_id}' 不存在"})
    tpl = ctx["template"]

    if tpl.get("source") == "local":
        readme_path = os.path.join(EXAMPLE_DIR, template_id, "README.md")
        if os.path.exists(readme_path):
            try:
                with open(readme_path, "r", encoding="utf-8") as f:
                    return {"content": f.read(), "source": "local"}
            except Exception as e:
                log.warning(f"read local readme failed: {e}")
        return {"content": "", "source": "local"}

    source_repo = tpl.get("source_repo", "")
    source_platform = tpl.get("source_platform", "gitcode")
    if not source_repo:
        return {"content": "", "source": "git"}

    try:
        from src.domains.runtime.public import VcsApiClient
        from src.domains.runtime.public import get_platform_card
        _card = get_platform_card(source_platform)
        _token = os.environ.get(_card.user_token_env_name(), "") if _card else ""
        _owner, _name = source_repo.split("/", 1) if "/" in source_repo else ("", "")
        if not _owner or not _name:
            return {"content": "", "source": "git"}
        data = VcsApiClient(source_platform, _token, _owner, _name).get_readme()
        if data.get("content"):
            return {"content": data["content"], "source": source_platform}
    except Exception as e:
        log.warning(f"fetch readme for {template_id} failed: {e}")

    return {"content": "", "source": "git"}

@router.get("/{template_id}/preview", operation_id="project_template_preview", summary="Get template preview HTML", description="Gets template preview HTML (local template reads examples/{id}/preview.html).")
def get_template_preview(template_id: str, user: dict = Depends(require_no_session_token)):
    ctx = _find_template(template_id)
    if not ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{template_id}' 不存在"})
    tpl = ctx["template"]

    if tpl.get("source") == "local":
        preview_path = os.path.join(EXAMPLE_DIR, template_id, "preview.html")
        if os.path.exists(preview_path):
            try:
                with open(preview_path, "r", encoding="utf-8") as f:
                    return {"content": f.read(), "source": "local"}
            except Exception as e:
                log.warning(f"read local preview failed: {e}")

    return {"content": "", "source": "none"}

class CreateTemplateRequest(BaseModel):
    template_id: str
    repo_name: str = ""
    provider: str = ""
    owner: str = ""
    private: bool = False


def _create_auto_init_kwargs(adapter) -> dict:
    try:
        import inspect
        if "auto_init" in inspect.signature(adapter.create_repo).parameters:
            return {"auto_init": False, "default_branch": "main"}
    except (TypeError, ValueError) as e:
        log.debug(f"create_repo signature probe skipped: {e}")
    return {}


def _create_repo_with_visibility_retry(adapter, token: str, repo_name: str, tpl: dict,
                                       owner_space: str, private: bool = False) -> None:
    kwargs = _create_auto_init_kwargs(adapter)
    desc = tpl.get("description", "")

    def _create(private_flag: bool):
        res = adapter.create_repo(token, repo_name, description=desc, owner=owner_space,
                                  private=private_flag, **kwargs)
        if isinstance(res, dict) and res.get("error"):
            raise RuntimeError(str(res["error"]))
        return res

    try:
        _create(private)
        return
    except Exception as exc:
        msg = str(exc)
        if not owner_space or not any(
                k in msg for k in ("private group", "public project", "私有组")):
            raise
        log.info(f"create_from_template: 目标空间为私有组，改以私有仓库重试 ({owner_space})")
    _create(True)


def _pick_platform_token(user: dict) -> tuple[str, str]:
    from src.api.deps import get_user_token_for
    from src.domains.mgmt.auth.grape_account_db import list_platform_links
    from src.domains.runtime.public import list_vcs_platforms as _lvp
    _uid = str(user.get("id") or "")
    _uname = user.get("username") or ""
    try:
        _catalog = list(_lvp())
    except Exception:
        _catalog = []
    try:
        _bound = {i.get("provider") for i in (list_platform_links(_uid) or []) if i.get("provider")}
    except Exception:
        _bound = set()
    _login = (user.get("login_provider") or "").strip()
    _ordered = [p for p in _catalog if p in _bound]
    _ordered.sort(key=lambda p: 0 if p == _login else 1)
    for _p in _ordered:
        try:
            _tok = get_user_token_for(_uname, user_id=_uid, provider=_p)
        except Exception:
            _tok = ""
        if _tok:
            return _p, _tok
    # 身份行/PAT 绑定行缺失时回落到既有自动选平台入口（登录来源 → 默认优先序）。
    # 这里原先 import 的是 `get_user_provider_and_token`，而 `repos.py` 里只有带下划线
    # 的 `_get_user_provider_and_token`（`org_provision.py` 用的也是这个名字）。于是
    # ImportError 被下面的 except 吞掉，回落分支**每次都直接返回 ("","")**：模板选择
    # 平台时永远拿不到 token，只能靠上层报「没有可用平台」，看不出真正原因。
    try:
        from src.domains.mgmt.routes.repos import _get_user_provider_and_token
        return _get_user_provider_and_token(_uname, _login, _uid)
    except Exception as _e:  # noqa: BLE001 - 目录/凭据读取失败按无可用平台返回
        log.warning(f"pick_platform_token fallback failed: {type(_e).__name__}: {_e}")
        return "", ""

def _template_persisted_host_step(full_name: str, provider: str) -> str:
    import sqlite3
    try:
        from src.kernel.repo_key import to_repo_key as _tk_rk
        from src.domains.mgmt.user.db import get_host_detail as _gd
        from src.domains.mgmt.user.db import get_host_failure as _ghf
        _rk = _tk_rk(full_name, provider=provider) if provider else ""
        if not _rk:
            return ""
        _step = str((_gd(_rk) or {}).get("step") or "").strip()
        if not _step:
            _step = str((_ghf(_rk) or {}).get("step") or "").strip()
        return _step
    except (ImportError, AttributeError, TypeError, ValueError, sqlite3.Error) as _e:
        log.debug(f"template persisted host step unavailable ({full_name}): {_e}")
        return ""


_TEMPLATE_HOST_ERROR_CODE_MAP = {
    400: "HOST_REQUEST_INVALID",
    401: "AUTH_REQUIRED",
    403: "PERMISSION_DENIED",
    404: "REPO_NOT_FOUND",
    409: "WEBHOOK_MISMATCH",
    429: "RATE_LIMITED",
    502: "UPSTREAM_UNAVAILABLE",
    503: "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
    504: "UPSTREAM_TIMEOUT",
}


def _template_host_error_code(status_code: int, detail) -> str:
    _status = status_code
    if isinstance(detail, dict):
        try:
            _status = int(detail.get("code") or status_code)
        except (TypeError, ValueError):
            _status = status_code
    return _TEMPLATE_HOST_ERROR_CODE_MAP.get(_status, "HOST_FAILED")


@router.post("/create", operation_id="project_template_create", summary="Create project from template", description="One-shot create: create repo -> write template code -> auto-host -> apply dev scene.")
@audited
async def create_from_template(body: CreateTemplateRequest,
                               user: dict = Depends(require_org_member)):
    ctx = _find_template(body.template_id)
    if not ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{body.template_id}' 不存在"})
    tpl = ctx["template"]

    from src.domains.runtime.public import get_platform_card as _gate_card
    if body.provider and _gate_card(body.provider) is not None:
        provider = body.provider
        api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=provider)
        if not api_token:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "TOKEN_NOT_BOUND",
                "message": f"{provider} API Token 未配置，请先绑定 {provider} 平台",
                "missing": ["token"], "step": "resolve_token"})
    else:
        provider, api_token = _pick_platform_token(user)
        if not provider:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": "当前账号没有可用的仓库平台：请先在「设置 → 凭据」绑定平台（GitCode/GitHub/Gitee/GitLab 等）并配置访问令牌",
            })
    if not api_token:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_NOT_BOUND",
            "message": "API Token 未配置，请先通过 OAuth 登录或配置个人 Token",
            "missing": ["token"], "step": "resolve_token"})

    repo_name = (body.repo_name or tpl.get("default_repo_name", tpl.get("id", ""))).strip()
    if not _REPO_NAME_RE.match(repo_name):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库名只能包含字母、数字、下划线和短横线"})

    owner_space = (body.owner or "").strip()
    if owner_space:
        from src.domains.mgmt.routes.repos import _valid_space_path, _assert_owner_visible
        if not _valid_space_path(owner_space):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": "所属空间格式非法（可填组/子组路径如 group/sub，段只能含字母数字下划线连字符点，禁 .. 与首尾斜杠）"})
        _assert_owner_visible(provider, api_token, owner_space, user)

    try:
        await asyncio.to_thread(precheck_template_source, tpl, provider)
    except TemplateSourceUnavailable as _src_unavail:
        log.warning(
            f"create_from_template: template source unavailable "
            f"(template={body.template_id}, provider={provider}): {_src_unavail}")
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TEMPLATE_SOURCE_UNAVAILABLE",
            "message": f"平台/模板门禁：{_src_unavail}"})
    from src.api.oauth_token import with_oauth_token, sanitize_upstream_error
    repo_created = False
    owner_login = ""
    _used_token = {"v": api_token}
    try:
        from src.domains.mgmt.vcs import create_provider
        _prov_adapter = create_provider(provider)
        def _verify_login(t, _adapter=_prov_adapter):
            _used_token["v"] = t
            info = _adapter.verify_token(t)
            if not isinstance(info, dict):
                return ""
            return str(info.get("login") or info.get("username") or "")
        owner_login = with_oauth_token(user, provider, _verify_login)
        if not owner_login:
            raise HTTPException(status_code=502, detail={"code": 502, "message": f"无法获取当前 {provider} 用户身份"})
        _create_repo_with_visibility_retry(
            _prov_adapter, _used_token["v"], repo_name, tpl, owner_space, body.private)
        repo_created = True
    except HTTPException:
        raise
    except Exception as e:
        msg = str(e)
        if _is_duplicate_repo_error(msg):
            repo_created = False
            if not owner_login:
                try:
                    from src.domains.mgmt.vcs import create_provider as _cp_dup
                    _info = _cp_dup(provider).verify_token(_used_token["v"]) or {}
                    owner_login = str(_info.get("login") or _info.get("username") or "")
                except Exception:
                    owner_login = ""
        else:
            log.warning(f"create_from_template: create repo failed (provider={provider}, user={user.get('id', '')}): {e}")
            raise HTTPException(status_code=502, detail={"code": 502, "message": f"创建仓库失败: {sanitize_upstream_error(e)}"})

    full_name = f"{owner_space or owner_login or user.get('username', '')}/{repo_name}"

    try:
        from src.domains.mgmt.user import db as _user_db
        _user_db.invalidate_user_repos(user.get("id", 0))
    except Exception as _inv_e:
        log.warning(f"create_from_template: invalidate user_repos failed: {_inv_e}")

    try:
        bot_token, _ = _load_global_bot_config(provider=provider)
        import functools
        loop = asyncio.get_running_loop()
        _push_result = await loop.run_in_executor(None,
            functools.partial(push_template_to_repo, tpl, owner_space or owner_login, repo_name,
                              _used_token["v"], bot_token=bot_token, provider=provider,
                              user_id=user.get("id", "") or ""))
    except TemplateSourceUnavailable as e:
        log.warning(f"template push: source unavailable: {e}")
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "TEMPLATE_SOURCE_UNAVAILABLE",
            "message": (f"{e}" if not repo_created else f"仓库已创建但模板源仓不可用: {e}。请换用其他模板")})
    except Exception as e:
        log.warning(f"template push failed: {e}")
        if not repo_created:
            raise HTTPException(status_code=409, detail={"code": 409, "message": f"同名仓库 {owner_login}/{repo_name} 已存在且模板代码写入失败（可能是该仓库已有内容）。请更换仓库名，或在仓库管理页对该仓库手动操作。"})
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"仓库已创建但模板代码写入失败: {sanitize_upstream_error(e)}"})

    pushed_to = str((_push_result or {}).get("pushed_to") or "main") if isinstance(_push_result, dict) else "main"

    webhook_id = 0
    host_warning = ""
    host_error_code = ""
    host_step = ""
    bot_username = ""
    try:
        from src.domains.mgmt.routes.repos import RepoAction, host_repo
        host_result = await asyncio.to_thread(host_repo, RepoAction(full_name=full_name), user, provider=provider)
        webhook_id = host_result.get("webhook_id", 0) or 0
    except HTTPException as e:
        _detail_raw = getattr(e, "detail", None)
        if isinstance(_detail_raw, dict):
            host_error_code = str(_detail_raw.get("error_code") or "").strip()
            host_step = str(_detail_raw.get("step") or "").strip()
            detail = str(_detail_raw.get("message") or _detail_raw.get("error") or "").strip()
        else:
            detail = str(_detail_raw or "").strip()
        if not host_error_code:
            host_error_code = _template_host_error_code(e.status_code, _detail_raw)
        if not host_step:
            host_step = _template_persisted_host_step(full_name, provider) or "host_repo"
        log.warning(f"template host failed (non-fatal): {detail or host_error_code}")
        host_warning = detail
    except Exception as e:
        log.warning(f"template host failed (non-fatal): {e}")
        host_error_code = "HOST_FAILED"
        host_step = _template_persisted_host_step(full_name, provider) or "host_repo"
        host_warning = str(e)

    if webhook_id and host_warning:
        log.info(f"template host: webhook_id={webhook_id} exists, suppressing host_warning: {host_warning}")
        host_warning = ""

    _, bot_username = _load_global_bot_config(provider=provider)
    if not bot_username:
        bot_username = "grape_bot"

    if webhook_id:
        if host_warning:
            log.info(f"template host: webhook_id={webhook_id} exists, suppressing host_warning: {host_warning}")
        host_warning = ""
        host_error_code = ""
        host_step = ""
        msg = f"项目 {full_name} 创建并托管成功"
    else:
        host_error_code = host_error_code or "HOST_FAILED"
        host_step = host_step or "host_repo"
        msg = f"项目 {full_name} 创建成功"
        if host_warning:
            host_warning = f"托管配置失败：{host_warning}"
        else:
            host_warning = "托管配置失败"
        msg += f"。⚠️ 重要提醒：请到仓库设置 → 成员管理，将机器人账号（{bot_username}）添加为维护者，然后手动托管仓库以完成自动化配置。"

    if pushed_to != "main":
        _branch_note = (f"模板代码已推送到分支 {pushed_to}（默认分支受保护，无法直接写入），"
                        f"请人工或流水线把该分支合入默认分支后，仓库才有模板内容。")
        msg = f"{msg}。⚠️ {_branch_note}"
        host_warning = (host_warning + "；" + _branch_note) if host_warning else _branch_note
        log.warning(f"template push landed on '{pushed_to}' instead of main: {full_name}")

    _onb_result: dict = {}
    try:
        from src.kernel.repo_key import to_repo_key
        from src.domains.runtime.onboarding import trigger_onboarding, cleanup_stale_repo_data
        repo_key = to_repo_key(full_name, provider=provider)
        owner = owner_space or owner_login or user.get("username", "")
        if repo_created:
            cleanup_stale_repo_data(repo_key)

        tpl_scene_id = tpl.get("scene_id") or ctx.get("scene_id") or ""
        if tpl_scene_id and tpl_scene_id != "default":
            try:
                _tpl_real = _apply_template_scene(repo_key, tpl_scene_id, str(user.get("id") or ""))
                if _tpl_real:
                    from src.domains.mgmt.pipeline_config import scene_pool_binding_warning
                    _pool_hint = scene_pool_binding_warning(_tpl_real, repo_key) or ""
                    if _pool_hint:
                        log.warning(f"template build: {_pool_hint}")
                        host_warning = (f"{host_warning}；{_pool_hint}"
                                        if host_warning else _pool_hint)
            except Exception as e:
                log.warning(f"template scene override failed for '{tpl_scene_id}': {e}")

        _onb_result = trigger_onboarding(repo_key, owner, template_id=body.template_id) or {}
    except Exception as e:
        log.warning(f"template onboarding trigger failed: {e}")
        _onb_result = {"ok": False, "reason": "onboarding_trigger_failed"}

    if _onb_result.get("reason") == "SHA256_OBJECT_FORMAT_UNSUPPORTED":
        _onb_hint = _onb_result.get("message") or "暂不支持 SHA-256 对象格式仓库纳管"
        _migration = _onb_result.get("migration") or ""
        if _migration:
            _onb_hint = f"{_onb_hint}：{_migration}"
        host_warning = (f"{host_warning}；{_onb_hint}" if host_warning else _onb_hint)
        msg = f"{msg}。⚠️ {_onb_hint}"

    from src.kernel.repo_key import to_repo_key as _to_rk
    return {"full_name": full_name, "webhook_id": webhook_id,
            "hosted": bool(webhook_id),
            "error_code": host_error_code,
            "step": host_step,
            "host_warning": host_warning,
            "onboarding": _onb_result,
            "pushed_to": pushed_to,
            "message": msg,
            "provider": provider,
            "scene_id": tpl.get("scene_id") or ctx.get("scene_id") or "",
            "repo_key": _to_rk(full_name, provider=provider) if provider else ""}

import json, os, re, asyncio

from src.domains.mgmt.user.repo_manager import push_template_to_repo

from src.api.deps import get_user_token_for

def _is_duplicate_repo_error(msg: str) -> bool:
    import re as _re

    text = (msg or "").lower()
    if _re.search(r"(?<!\d)(409|422)(?!\d)", text):
        return True
    return any(k in text for k in (
        "already exists", "already been taken", "has already been taken",
        "same name", "path already", "已存在", "已经存在", "重名",
    ))


def _apply_template_scene(repo_key: str, tpl_scene_id: str, user_id: str = "") -> str:
    from src.domains.mgmt.pipeline_config import apply_market_scene_by_name
    real_scene_id = apply_market_scene_by_name(repo_key, tpl_scene_id, user_id) or ""
    if not real_scene_id:
        log.warning(f"template scene override: apply '{tpl_scene_id}' to {repo_key} failed, "
                    f"keep default scene")
        return ""
    # 写入 managed_repos.dev_scene，供 onboarding 读取并绑定到 Issue
    from src.domains.mgmt.user.db import set_repo_scene_verified
    _drs = set_repo_scene_verified(repo_key, real_scene_id)
    if not _drs.get("ok"):
        log.warning(f"template scene override: write dev_scene failed "
                    f"repo={repo_key} scene={real_scene_id} err={_drs.get('error')}")
        return ""
    log.info(f"template scene override: applied '{tpl_scene_id}' to {repo_key} "
             f"(dev_scene={real_scene_id})")
    return real_scene_id
