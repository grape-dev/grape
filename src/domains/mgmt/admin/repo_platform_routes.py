from __future__ import annotations
from src.kernel.audit.decorators import audited

import json

from fastapi import APIRouter
from fastapi import HTTPException
from pydantic import BaseModel

from src.domains.mgmt.admin.api_common import Depends, load_field_docs, EnabledBody, not_found, require_admin, uow_write
from src.kernel.config import log

router = APIRouter(prefix="/repo-platforms", tags=["admin"])


def _item(r, bots=None, health=None) -> dict:
    from src.domains.platform.public import platform_capabilities
    from src.domains.platform.public import is_platform_visible

    cap = platform_capabilities(r.provider)
    return {
        "provider": r.provider, "name": r.name, "dialect": r.dialect,
        "host": r.host, "api_base": r.api_base, "api_auth": r.api_auth,
        "webhook_path": r.webhook_path, "event_header": r.event_header,
        "webhook_verify": r.webhook_verify, "webhook_dialect": r.webhook_dialect,
        "clone_auth": r.clone_auth, "issue_write_form": r.issue_write_form,
        "branch_create_form": r.branch_create_form, "pr_head_filter": r.pr_head_filter,
        "issue_search": r.issue_search, "git_tree_family": r.git_tree_family,
        "pr_comment_endpoint": r.pr_comment_endpoint,
        "pr_labels_via_issues": bool(r.pr_labels_via_issues),
        "workflows_write": getattr(r, "workflows_write", ""),
        "brand_color": r.brand_color,
        "enabled": bool(r.enabled), "source": r.source, "config_hash": r.config_hash,
        "pat_create_url": getattr(r, "pat_create_url", ""),
        "bot_username": getattr(r, "bot_username", ""),
        "disabled": (not is_platform_visible(r.provider)),
        "bot_accounts": ([{
            "username": (getattr(r, "bot_username", "") or ""),
            "is_default": True,
            "status": ("active" if (getattr(r, "bot_token_enc", "") or "") else "disabled"),
            "last_used_at": (getattr(r, "bot_checked_at", "") or ""),
        }] if ((getattr(r, "bot_username", "") or "") or
               (getattr(r, "bot_token_enc", "") or "")) else []),
        "bot_token_health": health or {},
        "capability": {"login": cap["login"], "configured": cap["configured"],
                        "enabled": cap["enabled"], "hosting": cap["hosting"]},
    }


def _health(provider: str) -> dict:
    try:
        from src.domains.mgmt.user.db import get_meta_value

        raw = get_meta_value("bot_token_health")
        if raw:
            return (json.loads(raw) or {}).get("platforms", {}).get(provider, {})
    except Exception as e:
        log.debug(f"repo_platform_routes._health({provider}): meta read failed: {e}")
    return {}


@router.get("", summary="代码托管平台集合（定义字段 + enabled + 凭据能力 + bot 摘要）")
def list_platforms(admin: dict = Depends(require_admin)):
    try:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_engine()) as s:
            rows = list(RepoPlatformRepo.list_all(s))
            if rows:
                return {"platforms": [_item(p, None, _health(p.provider)) for p in rows],
                        "source": "table", "docs": {}}
    except Exception as e:
        from src.kernel.config import log

        log.warning("repo-platforms: table read failed, fallback: %s", e)

    from src.domains.runtime.public import get_platform_card, list_vcs_platforms
    from src.domains.platform.public import platform_capabilities

    out = []
    for provider in list_vcs_platforms():
        card = get_platform_card(provider)
        if card is None:
            continue
        out.append({
            "provider": provider, "name": card.name, "dialect": card.dialect,
            "host": card.host, "api_base": card.api_base, "api_auth": card.api_auth,
            "webhook_path": card.webhook_path, "event_header": card.event_header,
            "webhook_verify": card.webhook_verify, "webhook_dialect": card.webhook_dialect,
            "clone_auth": card.clone_auth, "issue_write_form": card.issue_write_form,
            "branch_create_form": card.branch_create_form, "pr_head_filter": card.pr_head_filter,
            "issue_search": card.issue_search, "git_tree_family": card.git_tree_family,
            "pr_comment_endpoint": card.pr_comment_endpoint,
            "pr_labels_via_issues": bool(card.pr_labels_via_issues),
            "workflows_write": getattr(card, "workflows_write", ""),
            "brand_color": card.brand_color,
            "enabled": True, "source": "config", "config_hash": "",
            "pat_create_url": getattr(card, "pat_create_url", ""),
            "bot_username": getattr(card, "bot_username", ""),
            "bot_accounts": [], "bot_token_health": _health(provider),
            "capability": (lambda cp: {"login": cp["login"], "configured": cp["configured"],
                                       "enabled": cp["enabled"], "hosting": cp["hosting"]})(
                platform_capabilities(provider)),
        })
    return {"platforms": out, "source": "fallback", "docs": {}}


@router.get("/{provider}", summary="单个代码托管平台")
def get_platform(provider: str, admin: dict = Depends(require_admin)):
    from sqlalchemy.orm import Session

    from src.kernel.persistence.engine import get_engine
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    with Session(get_engine()) as s:
        row = RepoPlatformRepo.get(s, provider)
        if row is None:
            raise not_found("repo-platforms", provider)
        return _item(row, None, _health(provider))


def _provider_impact(provider: str) -> dict:
    prefix = f"{provider}:"
    out = {"provider": provider, "repos": 0, "users": 0, "managed_repos": 0, "pat_users": 0}
    try:
        from src.kernel.session_manager import db
        c = db.cursor()
        n = len(prefix)
        row = c.execute(
            "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM user_repos WHERE substr(repo_key,1,?)=?",
            (n, prefix)).fetchone()
        out["repos"], out["users"] = int(row[0] or 0), int(row[1] or 0)
        row = c.execute(
            "SELECT COUNT(*) FROM managed_repos WHERE substr(repo_key,1,?)=?", (n, prefix)).fetchone()
        out["managed_repos"] = int(row[0] or 0)
        row = c.execute(
            "SELECT COUNT(DISTINCT user_id) FROM user_credentials WHERE provider=? AND kind='pat'",
            (provider,)).fetchone()
        out["pat_users"] = int(row[0] or 0)
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


@router.put("/{provider}/enabled",
            summary="平台开关（DB 权威，配置文件不覆盖）：关=用户面不提供该平台")
@audited
def set_enabled(provider: str, body: EnabledBody, confirm: int = 0,
                admin: dict = Depends(require_admin)):
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo
    from fastapi import HTTPException

    impact = _provider_impact(provider) if not body.enabled else {}
    if not body.enabled and not confirm:
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "PLATFORM_DISABLE_NEEDS_CONFIRM",
            "message": ("关闭后该平台在用户面完全不可见（仓库列表不再返回、显式请求 403）；"
                        "确认影响面后带 ?confirm=1 重试"),
            "impact": impact})

    hit = {}

    def _do(s):
        hit["ok"] = RepoPlatformRepo.set_enabled(s, provider, body.enabled)

    uow_write(_do)
    if not hit.get("ok"):
        raise not_found("repo-platforms", provider)
    return {"ok": True, "provider": provider, "enabled": body.enabled,
            "impact": impact if impact else None}


class BotBody(BaseModel):

    username: str = ""
    token: str = ""
    status: str = ""


def username_mismatch_blocks_save(provider: str) -> bool:
    try:
        from src.domains.runtime import public as _runtime_public

        return _runtime_public.clone_auth(provider) == "basic_password"
    except Exception:
        return False


@router.put("/{provider}/bot", summary="平台 bot（一平台一个）：写账号名/轮换 token（加密入库）")
@audited
def set_platform_bot(provider: str, body: BotBody, admin: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.credential_crypto import encrypt
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    from src.domains.mgmt.admin.config_store import platform_bot_old_token, trigger_platform_bot_swap

    old_plain = platform_bot_old_token(provider) if body.token else ""
    token_enc = encrypt(body.token) if body.token else None
    username = body.username if body.username != "" else None
    verified_login = ""
    scope_warnings: list[str] = []
    if token_enc is not None:
        try:
            from src.domains.mgmt.admin.config_store import verify_token_with_scopes as _verify_scopes

            _verified, _bot_scopes = _verify_scopes(provider, body.token)
            verified_login = str((_verified or {}).get("login") or "").strip()
        except Exception as e:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "TOKEN_INVALID",
                "message": f"{provider} 令牌校验失败（无法确认所属账号）: {e}",
            }) from e
        from src.domains.mgmt.user.repo_manager import workflows_probe_supported as _wf_probe_ok
        if _wf_probe_ok(provider):
            _wf_cap = None if _bot_scopes is None else ("workflow" in _bot_scopes)
            if _wf_cap is False:
                scope_warnings.append(
                    f"{provider} Bot 令牌缺少 workflow 权限：涉及 .github/workflows 的推送会被"
                    "拒绝。请换成含 workflow 权限的令牌（经典 PAT 勾 workflow；细粒度 PAT 把 "
                    "Workflows 设为 Read and write）。")
            elif _wf_cap is None:
                scope_warnings.append(
                    f"{provider} Bot 令牌未能确认 workflow 权限（通常为细粒度 PAT）：请确认 "
                    "Workflows 为 Read and write，否则涉及 .github/workflows 的推送会被拒绝。")
            if _wf_cap is not None:
                try:
                    from src.domains.mgmt.user.db import set_meta_value as _set_meta
                    _set_meta(f"global_bot_{provider}_workflows_write",
                              "true" if _wf_cap else "false")
                except Exception as _mfe:
                    log.warning(f"set_platform_bot: persist workflows_write failed: {_mfe}")
        if not username and verified_login:
            username = verified_login
        elif username and verified_login and username != verified_login:
            if username_mismatch_blocks_save(provider):
                from src.kernel.credential_errors import credential_error_detail

                _detail = credential_error_detail("CREDENTIAL_USERNAME_MISMATCH", provider)
                _detail["message"] += (
                    f"（当前 bot_username={username!r}，令牌所属账号={verified_login!r}）")
                raise HTTPException(status_code=_detail["code"], detail=_detail)
            log.warning(f"set_platform_bot: {provider} bot_username={username!r} 与令牌所属账号 "
                        f"{verified_login!r} 不一致（该平台用常量克隆用户名，此值仅机器人身份，保留）")
    if token_enc is None and username is None:
        return {"ok": True, "provider": provider, "changed": False,
                "scope_warnings": scope_warnings}
    hit = {}

    def _do(s):
        hit["ok"] = RepoPlatformRepo.set_bot(s, provider, username=username, token_enc=token_enc)

    uow_write(_do)
    if not hit.get("ok"):
        raise not_found("repo-platforms", provider)
    if verified_login:
        try:
            from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

            uow_write(lambda s: RepoPlatformRepo.mark_bot_status(s, provider, "ok"))
        except Exception as e:
            log.debug(f"repo_platform_routes: mark bot status failed: {e}")
        try:
            from src.domains.runtime import public as _runtime_public

            _runtime_public.invalidate_clone_identity(provider, body.token)
            if old_plain:
                _runtime_public.invalidate_clone_identity(provider, old_plain)
        except Exception as e:
            log.debug(f"repo_platform_routes: clone_identity invalidate failed: {e}")
    if token_enc is not None:
        try:
            from src.domains.mgmt.user.db import _invalidate_global_bot_cache

            _invalidate_global_bot_cache()
        except Exception as e:
            log.debug(f"repo_platform_routes: invalidate bot cache failed: {e}")
        trigger_platform_bot_swap(provider, old_plain, body.token)
    try:
        from src.domains.mgmt.auth.audit import log_audit

        log_audit("admin_repo_platform_bot_bind",
                  user_id=str((admin or {}).get("id") or ""),
                  operator_id=str((admin or {}).get("id") or ""),
                  detail={"provider": provider, "token_rotated": token_enc is not None,
                          "username_set": bool(username),
                          "scope_warnings": len(scope_warnings)})
    except Exception as e:
        log.warning(f"repo_platform_routes: audit platform bot bind failed: {e}")

    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo as _R

    return {"ok": True, "provider": provider, "changed": True,
            "bot": _R.get_bot(provider), "scope_warnings": scope_warnings}


@router.delete("/{provider}/bot", summary="清除平台 bot token（账号名保留）")
@audited
def clear_platform_bot(provider: str, admin: dict = Depends(require_admin)):
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    hit = {}

    def _do(s):
        hit["ok"] = RepoPlatformRepo.set_bot(s, provider, token_enc="")

    uow_write(_do)
    if not hit.get("ok"):
        raise not_found("repo-platforms", provider)
    try:
        from src.domains.mgmt.user.db import set_meta_value as _set_meta
        _set_meta(f"global_bot_{provider}_workflows_write", "")
    except Exception as e:
        log.warning(f"clear_platform_bot: clear workflows_write failed: {e}")
    return {"ok": True, "provider": provider, "token_present": False}
