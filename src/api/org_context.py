from __future__ import annotations

from fastapi import Request, HTTPException

from src.domains.mgmt import public as _mgmt_org
from src.kernel.config import log

get_org = _mgmt_org.org_by_id
get_org_by_slug = _mgmt_org.org_by_slug
get_member_role = _mgmt_org.member_role
get_personal_org_id = _mgmt_org.personal_org_id
is_org_member = _mgmt_org.org_member


def resolve_org_context(request: Request, user_id: str, *,
                        is_platform_admin: bool = False) -> str:
    org_id = ""

    org_id = (request.headers.get("X-Org-ID", "") or "").strip()

    if not org_id:
        slug = request.headers.get("X-Org-Slug", "")
        if slug:
            org = get_org_by_slug(slug)
            if org:
                org_id = str(org["id"])

    if not org_id:
        org_id = (request.query_params.get("org_id", "") or "").strip()

    if not org_id:
        slug = request.query_params.get("org_slug", "")
        if slug:
            org = get_org_by_slug(slug)
            if org:
                org_id = str(org["id"])

    if not org_id:
        org_id = "" if is_platform_admin else get_personal_org_id(user_id)
    elif get_org(org_id) is None:
        log.warning(f"org context: org {org_id} 不存在，回落个人组织 user={user_id}")
        org_id = "" if is_platform_admin else get_personal_org_id(user_id)
    else:
        if not is_platform_admin and not is_org_member(user_id, org_id):
            raise HTTPException(status_code=403, detail={"code": 403, "error_code": "ORG_NOT_MEMBER", "message": "不是该组织的成员"})

    return org_id


def _org_scene_metadata(scene_id: str, repo_key: str) -> dict:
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
        scene_org_id = ""
    scene_type = str(scene_meta.get("scene_type") or "").strip()
    is_org_scene = scene_type.lower() == "org"
    scene_source = "scene_type" if is_org_scene else ""
    if scene_org_id and not is_org_scene:
        scene_org = get_org(scene_org_id) or {}
        if (not scene_org.get("is_personal")
                and str(scene_org.get("org_scene_id") or "") == str(scene_id)):
            is_org_scene = True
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

    if is_org_scene and not is_org_repo:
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
