"""组织上下文解析——从 HTTP 请求中解析当前组织上下文。

优先级：
1. X-Org-ID header
2. X-Org-Slug header → 查 organization 表
3. ?org_id query
4. ?org_slug query → 查 organization 表
5. 未指定 → 返回用户的个人组织 ID（兼容现有行为）

校验：用户必须是该组织的成员（org_member 表），否则 403。

D105 第三批：org_id 全链路 str，哨兵 0 → ''（''=全局/未归属；MySQL TEXT 列与 0
数值比较会把非数字串强转 0 误匹配，哨兵必须用空串）。
"""
from __future__ import annotations

from fastapi import Request, HTTPException

# 组织上下文原语走 owner 域 public（原 import mgmt.user.org_db 内部模块）
from src.domains.mgmt import public as _mgmt_org
from src.kernel.config import log

get_org = _mgmt_org.org_by_id
get_org_by_slug = _mgmt_org.org_by_slug
get_member_role = _mgmt_org.member_role
get_personal_org_id = _mgmt_org.personal_org_id
is_org_member = _mgmt_org.org_member


def resolve_org_context(request: Request, user_id: str, *,
                        is_platform_admin: bool = False) -> str:
    """解析当前请求的组织上下文，返回 org_id（str；未归属为 ''）。

    未指定时回退到用户的个人组织（兼容现有 API 行为）。
    指定时校验成员关系，非成员 → 403。

    `is_platform_admin`（Issue #4917）：平台管理员身份在 admin_accounts，与
    grape_accounts 的 org_member 无关——不校验成员关系，未指定组织时也不回退
    个人组织（保持 '' = 全局口径），避免管理员请求因组织校验直接 403。
    """
    org_id = ""

    # 1. X-Org-ID header（不透明 id 透传，不 int() 强转——uuid 形态 org_id 合法）
    org_id = (request.headers.get("X-Org-ID", "") or "").strip()

    # 2. X-Org-Slug header
    if not org_id:
        slug = request.headers.get("X-Org-Slug", "")
        if slug:
            org = get_org_by_slug(slug)
            if org:
                org_id = str(org["id"])

    # 3. ?org_id query
    if not org_id:
        org_id = (request.query_params.get("org_id", "") or "").strip()

    # 4. ?org_slug query
    if not org_id:
        slug = request.query_params.get("org_slug", "")
        if slug:
            org = get_org_by_slug(slug)
            if org:
                org_id = str(org["id"])

    # 5. 未指定 → 回退到个人组织（平台管理员无 grape 个人组织，保持 '' = 全局）
    if not org_id:
        org_id = "" if is_platform_admin else get_personal_org_id(user_id)
    elif get_org(org_id) is None:
        # 客户端 localStorage 里可能残留已删除组织的 id（刚删组织 / 别的标签页删掉）：
        # 视作未指定并回落个人组织，否则整站请求都会 403「不是该组织的成员」。
        log.warning(f"org context: org {org_id} 不存在，回落个人组织 user={user_id}")
        org_id = "" if is_platform_admin else get_personal_org_id(user_id)
    else:
        # 校验成员关系（平台管理员在 admin_accounts，不参与 grape org_member 校验）
        if not is_platform_admin and not is_org_member(user_id, org_id):
            raise HTTPException(status_code=403, detail={"code": 403, "error_code": "ORG_NOT_MEMBER", "message": "不是该组织的成员"})

    return org_id


def _org_scene_metadata(scene_id: str, repo_key: str) -> dict:
    """读取仓库场景的组织元数据；普通场景返回空组织标识。"""
    if not scene_id or not repo_key:
        return {"scene_type": "", "org_id": ""}
    try:
        from src.domains.mgmt import public as _mgmt_public

        return _mgmt_public.get_scene_org_metadata(scene_id, repo_key)
    except Exception as exc:
        log.warning(
            "_org_scene_metadata lookup failed: scene_id=%s repo_key=%s error=%s",
            scene_id,
            repo_key,
            exc,
        )
        raise HTTPException(status_code=503, detail={
            "code": 503,
            "error_code": "ORG_SCENE_LOOKUP_FAILED",
            "message": "组织场景元数据读取失败，请稍后重试",
        })


def validate_org_scene_entry(repo_key: str, scene_id: str, context_org_id: str) -> dict:
    """校验组织需求的仓库/场景配对（Issue #2118，2026-12-05 修订）。

    规则：
    - 组织场景必须落在组织仓库上（普通仓库引用组织模板会建出跑不起来的死单，
      继续 400）；组织场景还要求仓库/场景同组织，且调用方上下文与之一致；
    - **组织仓库允许使用普通场景**：组织级与普通仓库一样具备「通用开发」等常规
      Grape 能力（组织仓库的 main 分支本就留给组织自己开发），不再要求组织仓库
      建单必须走组织场景；
    - 两边都不带组织属性 → 普通入口，原样放行。
    """
    from src.domains.mgmt.user.org_db import get_managed_repo_binding, get_org
    from src.kernel.repo_key import to_repo_key

    normalized_repo = to_repo_key(repo_key or "")
    if not normalized_repo:
        return {"is_org": False}

    binding = get_managed_repo_binding(normalized_repo) or {}
    repo_org_id = str(binding.get("org_id") or "")
    is_org_repo = bool(binding.get("is_org_repo"))
    scene_meta = _org_scene_metadata(scene_id, normalized_repo)
    scene_org_id = str(scene_meta.get("org_id") or "")
    if scene_org_id in ("0", "0.0"):
        # D105-15 哨兵：'0' 表示无组织，不能当成组织场景（bool('0') 为 True）
        scene_org_id = ""
    scene_type = str(scene_meta.get("scene_type") or "").strip()
    # Issue #5485：场景类型只认显式类型来源（scene_type='org' 及下方模板标识），
    # 与 pipeline_config.scene_is_org_scoped 口径一致：大小写/首尾空白不敏感。
    # 场景行上的 org_id 是 backfill_org_id_by_repo 写入的归属标记，不参与类型判定。
    is_org_scene = scene_type.lower() == "org"
    scene_source = "scene_type" if is_org_scene else ""
    if scene_org_id and not is_org_scene:
        # 场景行上的 org_id 只是「归属组织」标记，不等于场景类型：仓库加入组织后，
        # 其下所有场景（含用户自建的 scene_type='standard' 通用开发场景）都会被
        # backfill_org_id_by_repo 回填 org_id。若仅凭 org_id 判成组织场景，
        # 组织仓库 + 普通通用场景（以及普通关联仓库 + 普通场景）都会被组织入口
        # 规则误伤。这里只把「该组织配置的入口场景」当作组织场景兜底
        # （兼容 scene_type 尚未迁移成 'org' 的存量入口场景）；其余一律按标准场景处理。
        scene_org = get_org(scene_org_id) or {}
        if (not scene_org.get("is_personal")
                and str(scene_org.get("org_scene_id") or "") == str(scene_id)):
            is_org_scene = True
    # Issue #2118 复审：普通仓库引用组织模板（官方 market scope='org' / file
    # scene_type='org' / 其它仓库的 org 场景行）时，本仓库场景表查不到 org 属性，
    # 只看 devops_pipeline_scene 会把错配当成普通场景放行。这里补一层「模板来源」
    # 判定，纳入组织场景归属，交由下方「仓库/场景必须同属组织」规则拒绝。
    if not is_org_scene:
        try:
            from src.domains.mgmt.pipeline_config import scene_is_org_scoped
            if scene_is_org_scoped(scene_id):
                is_org_scene = True
                scene_source = "template"
        except Exception as exc:
            log.warning(
                "validate_org_scene_entry: org-scope probe failed scene_id=%s repo=%s error=%s",
                scene_id, normalized_repo, exc,
            )

    if not is_org_repo and not is_org_scene:
        return {"is_org": False}

    # 2026-12-05 修订：只有「组织场景 + 非组织仓库」是不成对组合（普通仓库引用
    # 组织模板必须拒绝）。「组织仓库 + 普通场景」放行——组织级同样支持通用开发，
    # 不能因为仓库是组织仓库就把普通场景建单一律 400。
    if is_org_scene and not is_org_repo:
        # Issue #5485：报错给出仓库/场景类型当前值、有效判定来源与可执行指引，
        # 避免「普通仓库 + 组织模板」场景被误导去「换用组织场景」（方向相反）。
        # 仅输出布尔/类型值与来源标签，不泄露内部组织 id。
        source_desc = "（模板来源）" if scene_source == "template" else ""
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_ORG_CONTEXT",
            "message": (
                "仓库/场景类型不匹配：is_org_repo={}，scene_type={}，"
                "is_org_scene={}{}。当前场景是组织场景但仓库不是组织仓库；"
                "请改用组织仓库，或换用普通（非组织）场景后重试。"
            ).format(
                int(is_org_repo),
                scene_type or "未设置",
                int(is_org_scene),
                source_desc,
            ),
        })
    if not is_org_scene:
        return {"is_org": False}

    if not repo_org_id or repo_org_id != scene_org_id:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_ORG_CONTEXT",
            "message": "组织仓库与组织场景不属于同一组织",
        })

    org = get_org(repo_org_id) or {}
    if (
        (org.get("org_repo_key") or "") != normalized_repo
        or (org.get("org_scene_id") or "") != scene_id
    ):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_ORG_CONTEXT",
            "message": "仓库或场景不是当前组织的组织需求入口",
        })

    if str(context_org_id or "") != repo_org_id:
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "PERMISSION_DENIED",
            "message": "请切换到组织上下文后创建组织需求",
        })

    return {
        "is_org": True,
        "org_id": repo_org_id,
        "repo_key": normalized_repo,
        "scene_id": scene_id,
    }
