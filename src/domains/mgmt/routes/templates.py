"""Project Templates 路由：模板列表获取与一键创建"""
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

# D3/S5：token 取用统一走 get_user_token_for（卡派生 provider），不再导入
# K1 分叉包装器族（github 专用预刷新包装器等）——本文件 0 调用点，防符号回潮。

router = APIRouter(prefix="/api/project-templates", tags=["project-templates"])

_CONFIG_PATH = os.path.join(CONFIG_DIR, "project-templates.json")

_REPO_NAME_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")

def _load_templates() -> dict:
    """读取 configs/project-templates.json，非法/缺失返回空结构"""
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
    """在配置中按 template_id 查找模板（含其分类 scene_id 上下文）"""
    for cat in _load_templates().get("categories", []):
        for t in cat.get("templates", []):
            if t.get("id") == template_id:
                ctx = dict(cat)
                ctx["template"] = t
                return ctx
    return None

def _load_global_bot_config(provider: str = "gitcode") -> tuple[str, str]:
    """Read global bot config, return (bot_token, bot_username). Token and username
    are both selected by provider.

    Issue #345: Use unified DB entry (DB-first with file fallback).
    D44/S66：统一走来源链（get_global_bot_token_for / resolve_bot_username，
    meta key + 卡 bot_identity 派生），无平台名分支。
    """
    from src.domains.mgmt.user.db import get_global_bot_token_for
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    return get_global_bot_token_for(provider), resolve_bot_username(provider)


@router.get("", operation_id="project_templates_list", summary="List template categories", description="Lists configured template categories and templates.")
def list_templates(user: dict = Depends(require_no_session_token)):
    """返回配置化的模板分类与模板列表"""
    data = _load_templates()
    return {"categories": data.get("categories", [])}

@router.get("/{template_id}/readme", operation_id="project_template_readme", summary="Get template README", description="Gets template README (local preferred; git sources fetched from GitCode/GitHub).")
def get_template_readme(template_id: str, user: dict = Depends(require_no_session_token)):
    """获取模板 README 内容（本地优先，git 来源从 GitCode/GitHub API 拉取）"""
    ctx = _find_template(template_id)
    if not ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{template_id}' 不存在"})
    tpl = ctx["template"]

    # 1. 本地模板：直接读 examples/{id}/README.md
    if tpl.get("source") == "local":
        readme_path = os.path.join(EXAMPLE_DIR, template_id, "README.md")
        if os.path.exists(readme_path):
            try:
                with open(readme_path, "r", encoding="utf-8") as f:
                    return {"content": f.read(), "source": "local"}
            except Exception as e:
                log.warning(f"read local readme failed: {e}")
        return {"content": "", "source": "local"}

    # 2. git 来源：统一命令层拉取（D44/S66：方言模板按卡，无平台名分支）
    source_repo = tpl.get("source_repo", "")
    source_platform = tpl.get("source_platform", "gitcode")
    if not source_repo:
        return {"content": "", "source": "git"}

    try:
        from src.domains.runtime.public import VcsApiClient
        from src.domains.runtime.public import get_platform_card
        _card = get_platform_card(source_platform)
        # token 走平台卡用户级 env（空=匿名拉取，公开仓库仍可用）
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
    """获取模板预览图 HTML（本地模板读取 examples/{id}/preview.html）"""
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
    provider: str = ""  # 平台卡 provider（gitcode/gitee/gitlab/…），空时按卡目录 ∩ 已绑定平台自动选
    owner: str = ""     # 所属空间（个人空间留空；组/子组填 path），与 /repos/create 的 owner 同语义
    private: bool = False  # 可见性：false=公开 true=私有（与 /repos/create 的 visibility 同语义）


def _create_auto_init_kwargs(adapter) -> dict:
    """一键创建建仓参数（B 方案）：不生成初始 commit。

    空仓库首次 push 是快进（非 force），受保护默认分支也允许维护者普通 push，
    从而模板代码能直接落在 main，与「新建项目」路径口径一致。
    仅当适配器签名接受 auto_init 时传参（GitLab 方言接受；其它平台走各自默认，
    行为不变）。
    """
    try:
        import inspect
        if "auto_init" in inspect.signature(adapter.create_repo).parameters:
            return {"auto_init": False, "default_branch": "main"}
    except (TypeError, ValueError) as e:  # 自带签名不可探测：按"不传该选项"处理
        log.debug(f"create_repo signature probe skipped: {e}")
    return {}


def _create_repo_with_visibility_retry(adapter, token: str, repo_name: str, tpl: dict,
                                       owner_space: str, private: bool = False) -> None:
    """建仓 + 「私有组不许建公开项目」重试（2026-11-22）。

    选到私有组织/组时，平台拒绝把仓库建成公开（实测 GitCode：
    `Cannot create public project under private group`）。此时以 private=True
    重试一次——失败即未建仓，重试无副作用；其它错误照旧抛出。
    """
    kwargs = _create_auto_init_kwargs(adapter)
    desc = tpl.get("description", "")

    def _create(private_flag: bool):
        # 适配器约定：上游拒绝（重名/无权限/所属空间不存在）时**返回 {"error":...}**
        # 而不抛异常（gitlab.py:165,172）。不判这一支会把「没建成」当成功：
        # 后续 push 才失败 → 502 文案错、且 repo_created=True 会触发
        # cleanup_stale_repo_data 清掉同名现有仓库的运行态（见 templates.py:396）。
        res = adapter.create_repo(token, repo_name, description=desc, owner=owner_space,
                                  private=private_flag, **kwargs)
        if isinstance(res, dict) and res.get("error"):
            raise RuntimeError(str(res["error"]))
        return res

    try:
        _create(private)
        return
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if not owner_space or not any(
                k in msg for k in ("private group", "public project", "私有组")):
            raise
        log.info(f"create_from_template: 目标空间为私有组，改以私有仓库重试 ({owner_space})")
    _create(True)


def _pick_platform_token(user: dict) -> tuple[str, str]:
    """卡目录 ∩ 用户已绑定平台 → (provider, token)；无可用返回 ("", "")。

    - 平台集合唯一权威 = 仓库平台卡目录（list_vcs_platforms）；
    - 候选 = 用户 external_identities 已绑定平台（PAT-only 绑定同样在册）；
    - 优先 login_provider 命中的平台，其余按卡目录顺序；
    - token 统一走 get_user_token_for（provider 传参，PAT > OAuth）。
    """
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
        # A 批：模板按"可操作平台"过滤 = 身份行 ∪ PAT 凭据域（只配 PAT 也能选该平台模板）
        _bound = {i.get("provider") for i in (list_platform_links(_uid) or []) if i.get("provider")}
    except Exception:
        _bound = set()
    _login = (user.get("login_provider") or "").strip()
    _ordered = [p for p in _catalog if p in _bound]
    _ordered.sort(key=lambda p: 0 if p == _login else 1)  # 稳定排序：login_provider 优先
    for _p in _ordered:
        try:
            _tok = get_user_token_for(_uname, user_id=_uid, provider=_p)
        except Exception:
            _tok = ""
        if _tok:
            return _p, _tok
    return "", ""

@router.post("/create", operation_id="project_template_create", summary="Create project from template", description="One-shot create: create repo -> write template code -> auto-host -> apply dev scene.")
@audited
async def create_from_template(body: CreateTemplateRequest,
                               user: dict = Depends(require_org_member)):
    """一键创建：建仓库 → 写模板代码 → 自动托管 → 应用开发场景"""
    ctx = _find_template(body.template_id)
    if not ctx:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"模板 '{body.template_id}' 不存在"})
    tpl = ctx["template"]

    # 按 provider 分流：前端显式传 provider 时用指定平台，否则自动选择
    # D88/S115：卡在册即走显式平台（消基线白名单二元分叉 in ("gitcode","github")——
    # D71 登记收口项）。下游全链路已卡驱动：建仓/身份（create_provider 卡工厂）、
    # 模板 push（S90 卡派生 host）、bot 配置（卡派生 meta key）、host_repo 托管。
    from src.domains.runtime.public import get_platform_card as _gate_card
    if body.provider and _gate_card(body.provider) is not None:
        # D44/S66：显式平台 token 统一走 D3 入口（provider 传参，无平台名分支）
        provider = body.provider
        api_token = get_user_token_for(user["username"], user_id=str(user.get("id") or ""), provider=provider)
        if not api_token:
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"{provider} API Token 未配置，请先绑定 {provider} 平台"})
    else:
        # 卡目录 ∩ 用户已绑定平台（尊重 login_provider）——平台卡在册即可选，
        # 不再用存量双平台分支函数（gitee/gitlab 单绑定用户此前恒 400）
        provider, api_token = _pick_platform_token(user)
        if not provider:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": "当前账号没有可用的仓库平台：请先在「设置 → 凭据」绑定平台（GitCode/GitHub/Gitee/GitLab 等）并配置访问令牌",
            })
    if not api_token:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "API Token 未配置，请先通过 OAuth 登录或配置个人 Token"})

    repo_name = (body.repo_name or tpl.get("default_repo_name", tpl.get("id", ""))).strip()
    if not _REPO_NAME_RE.match(repo_name):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库名只能包含字母、数字、下划线和短横线"})

    # 2026-11-22 能力补齐：一键创建支持「所属空间」选择。
    # 口径与 /repos/create 完全一致：空 = 个人空间；非空 = 组/子组 path（GitLab），
    # 服务端清单校验（不把越权判断押给上游语义）。
    owner_space = (body.owner or "").strip()
    if owner_space:
        from src.domains.mgmt.routes.repos import _valid_space_path, _assert_owner_visible
        if not _valid_space_path(owner_space):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": "所属空间格式非法（可填组/子组路径如 group/sub，段只能含字母数字下划线连字符点，禁 .. 与首尾斜杠）"})
        _assert_owner_visible(provider, api_token, owner_space, user)

    # 1. 创建空仓库（用户个人名下）。同名已存在时不视为致命错误：
    #    继续走 push + 托管流程（空仓库可复用；非空仓库 push 冲突时再报错）
    # 2026-11-27 预检：先确认模板源仓可用，再建仓。否则源仓已下线时用户会先得到
    # 一个空仓库、再收到「模板代码写入失败」的 502，既白建仓又看不懂原因。
    # PR #2502 审查 A4：预检里是同步上游调用（git ls-remote / urllib 探针，缺
    # source_platform 时还要顺序探两个平台，最坏叠 3 次超时），必须出线程池——
    # 同文件 host_repo 已按同一约定走 asyncio.to_thread。内联在 async 路由里会让
    # 整个 worker 的端点（含本次要救的 /api/health、/issues）一起排队等它。
    try:
        await asyncio.to_thread(precheck_template_source, tpl, provider)
    except TemplateSourceUnavailable as _src_unavail:
        log.warning(
            f"create_from_template: template source unavailable "
            f"(template={body.template_id}, provider={provider}): {_src_unavail}")
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TEMPLATE_SOURCE_UNAVAILABLE",
            "message": f"{_src_unavail}"})
    from src.api.oauth_token import with_oauth_token, sanitize_upstream_error
    repo_created = False
    owner_login = ""   # 2026-11-22：提前初始化——同名复用分支可能未经过 try 内赋值
    _used_token = {"v": api_token}   # 提前初始化：异常分支也要用刷新后的 token
    try:
        # D44/S66：建仓+取 login 统一走适配器端口（存量平台子类委托原实现，
        # config-only 平台卡驱动自动正确，无平台名分支）
        # Issue #3563：身份获取改经 with_oauth_token——过期 token（上游 401）刷新重试，
        # 仍失败统一 401 reauth_required（detail 带 provider，Spec v2）；get_user_login
        # 实现吞 401 返空（→502 无信息文案），故用 verify_token 让 401 穿透到刷新链。
        # 捕获实际使用的 token：刷新成功后外层 api_token 已过期，建仓必须用新 token。
        from src.domains.mgmt.vcs import create_provider
        _prov_adapter = create_provider(provider)
        def _verify_login(t, _adapter=_prov_adapter):
            _used_token["v"] = t
            info = _adapter.verify_token(t)
            if not isinstance(info, dict):
                return ""
            # GitLab /user 没有 login 字段（登录名在 username），只认 login 会让
            # 一键创建在 GitLab 上恒 502「无法获取当前用户身份」。与 repos.py
            # create-targets 的查重取身份口径保持一致。
            return str(info.get("login") or info.get("username") or "")
        owner_login = with_oauth_token(user, provider, _verify_login)
        if not owner_login:
            # verify_token 已成功但响应无 login：确实取不到身份（保留原文案）
            raise HTTPException(status_code=502, detail={"code": 502, "message": f"无法获取当前 {provider} 用户身份"})
        _create_repo_with_visibility_retry(
            _prov_adapter, _used_token["v"], repo_name, tpl, owner_space, body.private)
        repo_created = True
    except HTTPException:
        raise
    except Exception as e:
        msg = str(e)
        if _is_duplicate_repo_error(msg):
            repo_created = False  # 仓库已存在，尝试复用
            # 复用同名仓：try 内可能未走到 owner_login 赋值 → 单独取一次身份，
            # 否则下面的 full_name 会退化成 "/<name>"（历史潜在 500）。
            if not owner_login:
                try:
                    from src.domains.mgmt.vcs import create_provider as _cp_dup
                    _info = _cp_dup(provider).verify_token(_used_token["v"]) or {}
                    owner_login = str(_info.get("login") or _info.get("username") or "")
                except Exception:
                    owner_login = ""
        else:
            # Issue #3563：上游异常短消息化——剥离内部 API URL（原文仅落日志）
            log.warning(f"create_from_template: create repo failed (provider={provider}, user={user.get('id', '')}): {e}")
            raise HTTPException(status_code=502, detail={"code": 502, "message": f"创建仓库失败: {sanitize_upstream_error(e)}"})

    full_name = f"{owner_space or owner_login or user.get('username', '')}/{repo_name}"

    # 建仓/复用成功后、push 模板代码与 host 之前立刻失效 user_repos 缓存：
    # 新仓库需马上进入「未托管」栏（即便后续 push/host 失败，仓库已真实存在，
    # 也保证可见、可手动处理）。
    try:
        from src.domains.mgmt.user import db as _user_db
        _user_db.invalidate_user_repos(user.get("id", 0))
    except Exception as _inv_e:
        log.warning(f"create_from_template: invalidate user_repos failed: {_inv_e}")

    # 2. 写入模板代码（放到 executor 避免阻塞 event loop）
    # Issue #3563：用 with_oauth_token 实际生效的 token（刷新成功后外层 api_token 已过期）
    try:
        bot_token, _ = _load_global_bot_config(provider=provider)
        # 注意：asyncio 必须用模块级 import——在函数体内 `import asyncio` 会把该名字
        # 变成整个函数体的局部绑定，前面 `await asyncio.to_thread(...)`（预检）就抛
        # UnboundLocalError。functools 只在本地用，单独 import。
        import functools
        loop = asyncio.get_running_loop()
        _push_result = await loop.run_in_executor(None,
            functools.partial(push_template_to_repo, tpl, owner_space or owner_login, repo_name,
                              _used_token["v"], bot_token=bot_token, provider=provider,
                              user_id=user.get("id", "") or ""))
    except TemplateSourceUnavailable as e:
        # 预检放行但真实下载仍失败（源仓刚下线/凭据失效）：给可读错误而非裸 502
        log.warning(f"template push: source unavailable: {e}")
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "TEMPLATE_SOURCE_UNAVAILABLE",
            "message": (f"{e}" if not repo_created else f"仓库已创建但模板源仓不可用: {e}。请换用其他模板")})
    except Exception as e:
        log.warning(f"template push failed: {e}")
        if not repo_created:
            raise HTTPException(status_code=409, detail={"code": 409, "message": f"同名仓库 {owner_login}/{repo_name} 已存在且模板代码写入失败（可能是该仓库已有内容）。请更换仓库名，或在仓库管理页对该仓库手动操作。"})
        # Issue #3563：上游/git 异常短消息化——剥离内部 URL（原文仅落日志）
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"仓库已创建但模板代码写入失败: {sanitize_upstream_error(e)}"})

    # 模板落点：pushed_to != "main" 表示默认分支受保护、代码被推到一次性分支，
    # 默认分支仍然是空的——不告知用户就等于假报"创建并托管成功"。
    pushed_to = str((_push_result or {}).get("pushed_to") or "main") if isinstance(_push_result, dict) else "main"

    # 3. 自动加入托管（复用 /api/repos/host 全链路）
    #    host_repo 是同步函数（含 GitCode HTTP 调用），用 to_thread 避免阻塞 event loop
    webhook_id = 0
    host_warning = ""
    bot_username = ""
    try:
        from src.domains.mgmt.routes.repos import RepoAction, host_repo
        host_result = await asyncio.to_thread(host_repo, RepoAction(full_name=full_name), user, provider=provider)
        webhook_id = host_result.get("webhook_id", 0) or 0
    except HTTPException as e:
        # 托管失败（如 bot 未成为维护者）— 不中断流程，记录警告
        detail = e.detail if isinstance(e.detail, str) else (e.detail.get("message", "") if isinstance(e.detail, dict) else str(e.detail))
        log.warning(f"template host failed (non-fatal): {detail}")
        host_warning = detail or "托管配置失败"
    except Exception as e:
        log.warning(f"template host failed (non-fatal): {e}")
        host_warning = str(e)

    # 只有 webhook 真没建成功时才显示提醒；webhook_id 有值说明托管已成功
    if webhook_id and host_warning:
        log.info(f"template host: webhook_id={webhook_id} exists, suppressing host_warning: {host_warning}")
        host_warning = ""

    # Read actual bot username (from DB meta table), for reminder text
    _, bot_username = _load_global_bot_config(provider=provider)
    if not bot_username:
        bot_username = "grape_bot"

    # 只有 webhook 真没建成功时才显示提醒；webhook_id 有值说明托管已成功
    if webhook_id:
        if host_warning:
            log.info(f"template host: webhook_id={webhook_id} exists, suppressing host_warning: {host_warning}")
        host_warning = ""
        msg = f"项目 {full_name} 创建并托管成功"
    else:
        # 托管失败：构造用户友好的提醒文案（bot 名从各自环境配置读取）
        msg = f"项目 {full_name} 创建成功"
        if host_warning:
            host_warning = f"托管配置失败：{host_warning}"
        else:
            host_warning = "托管配置失败"
        msg += f"。⚠️ 重要提醒：请到仓库设置 → 成员管理，将机器人账号（{bot_username}）添加为维护者，然后手动托管仓库以完成自动化配置。"

    if pushed_to != "main":
        # 模板代码只落到了特性分支：默认分支为空，必须显式告知
        _branch_note = (f"模板代码已推送到分支 {pushed_to}（默认分支受保护，无法直接写入），"
                        f"请人工或流水线把该分支合入默认分支后，仓库才有模板内容。")
        msg = f"{msg}。⚠️ {_branch_note}"
        host_warning = (host_warning + "；" + _branch_note) if host_warning else _branch_note
        log.warning(f"template push landed on '{pushed_to}' instead of main: {full_name}")

    # 4. 异步首次托管引导（仅模板创建触发）
    #    仓库托管时 apply_default_scene_to_repo 已应用默认「通用开发」场景。
    #    如果模板自带 scene_id（如 hello-world），覆盖为模板对应的场景。
    _onb_result: dict = {}
    try:
        from src.kernel.repo_key import to_repo_key
        from src.domains.runtime.onboarding import trigger_onboarding, cleanup_stale_repo_data
        repo_key = to_repo_key(full_name, provider=provider)
        # FR-26.1: 优先用 VCS 平台 login（owner_login），注册名做降级
        # owner_login 来自 get_user_gitcode_login/get_user_github_login（VCS /user 接口）
        # 下游 create_standard_task 用 assignee=owner 调 VCS API 指派 Issue，需要平台 login
        # 下游 _get_user_id_by_gitcode(owner, repo_key) 查 um 平台列，也需要平台 login
        owner = owner_space or owner_login or user.get("username", "")
        # 仓库是全新创建时，清理同名旧仓库可能残留的 DB 数据
        # （旧仓库若被用户在 GitCode 网页直接删除、未走解除托管，
        #   events/issue_state/agent_tasks/sessions 等残留，导致新仓库前端界面混乱）
        if repo_created:
            cleanup_stale_repo_data(repo_key)

        # 模板 scene_id 覆盖默认场景
        tpl_scene_id = tpl.get("scene_id") or ctx.get("scene_id") or ""
        if tpl_scene_id and tpl_scene_id != "default":
            try:
                _tpl_real = _apply_template_scene(repo_key, tpl_scene_id, str(user.get("id") or ""))
                # Issue #3790：应用后仍不在仓内 scene pool → 建仓回执明确提示（不阻断建仓）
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

    # Issue #5440：SHA-256 前置拦截的可读原因/迁移指引必须回传到纳管创建结果（API/UI 可见）
    if _onb_result.get("reason") == "SHA256_OBJECT_FORMAT_UNSUPPORTED":
        _onb_hint = _onb_result.get("message") or "暂不支持 SHA-256 对象格式仓库纳管"
        _migration = _onb_result.get("migration") or ""
        if _migration:
            _onb_hint = f"{_onb_hint}：{_migration}"
        host_warning = (f"{host_warning}；{_onb_hint}" if host_warning else _onb_hint)
        msg = f"{msg}。⚠️ {_onb_hint}"

    from src.kernel.repo_key import to_repo_key as _to_rk
    return {"full_name": full_name, "webhook_id": webhook_id,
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
    """同名仓库冲突判定（按平台真实报错文案）。

    GitLab 对重名返回 400 + "has already been taken"，此前只认 409/422 与
    "already exists"，于是 GitLab 的重名被当成上游故障 → 用户看到 502 而不是
    "仓库已存在，正在复用"。
    """
    import re as _re

    text = (msg or "").lower()
    # 状态码必须成词：裸子串会把端口号/commit 前缀/id 里的 409、422 误判成重名
    # （上游错误体常含 "1409" 之类），边界用 (?!\d) + (?<!\d)。
    if _re.search(r"(?<!\d)(409|422)(?!\d)", text):
        return True
    return any(k in text for k in (
        "already exists", "already been taken", "has already been taken",
        "same name", "path already", "已存在", "已经存在", "重名",
    ))


def _apply_template_scene(repo_key: str, tpl_scene_id: str, user_id: str = "") -> str:
    """把模板自带场景应用到仓库并写 managed_repos.dev_scene，返回仓内副本真实 scene_id。

    Issue #541：dev_scene 必须写 apply_market_scene_by_name 回传的真实 ID
    （custom-{uuid}），不能再写模板场景名——否则 onboarding Issue 绑定到
    仓内不存在的场景，派发侧回退全局模板行（无引擎）→ SRE 派发失败。
    应用失败（模板名查不到/应用被拒）返回空串并保留托管时已应用的默认场景。
    """
    from src.domains.mgmt.pipeline_config import apply_market_scene_by_name
    real_scene_id = apply_market_scene_by_name(repo_key, tpl_scene_id, user_id) or ""
    if not real_scene_id:
        log.warning(f"template scene override: apply '{tpl_scene_id}' to {repo_key} failed, "
                    f"keep default scene")
        return ""
    # 写入 managed_repos.dev_scene，供 onboarding 读取并绑定到 Issue
    from src.domains.mgmt.user.db import set_repo_scene
    set_repo_scene(repo_key, real_scene_id)
    log.info(f"template scene override: applied '{tpl_scene_id}' to {repo_key} "
             f"(dev_scene={real_scene_id})")
    return real_scene_id
