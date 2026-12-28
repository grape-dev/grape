from __future__ import annotations

import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException

from src.domains.mgmt.pipeline_config import create_org_scene
from src.domains.mgmt.auth.audit import log_audit
from src.domains.mgmt.org_dispatch import DISPATCH_IN_FLIGHT
from src.domains.mgmt.routes.repos import (
    CreateRepoBody,
    RepoAction,
    _get_user_provider_and_token,
    check_repo_name,
    create_new_repo,
    host_repo,
)
from src.domains.mgmt.user.org_db import (
    bind_managed_repo_to_org,
    bind_repo_as_org_repo,
    clear_managed_repo_org_binding,
    clear_org_repo_flag,
    db as org_db,
    db_lock as org_db_lock,
    fail_org_provision_attempt,
    get_managed_repo_binding,
    get_org,
    has_running_org_dispatch,
    is_org_personal,
    org_exists,
    update_org_provision_fields,
)
from src.kernel.config import log
from src.kernel.lock import acquire_lock, release_lock, renew_lock
from src.kernel.repo_key import from_repo_key, to_repo_key

def _inventory_sync_delay_seconds() -> float:
    raw = str(os.environ.get("ORG_PROVISION_INVENTORY_SYNC_DELAY_SECONDS", "") or "").strip()
    if not raw:
        return 2.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 2.0
    if not math.isfinite(value):
        return 2.0
    return max(0.0, min(value, 60.0))


_ORG_LOCKS: dict[str, threading.RLock] = {}
_ORG_LOCKS_GUARD = threading.Lock()
_ORG_LEASE_TTL = 600


class _LeaseLost(RuntimeError):
    pass


def _org_lock(org_id: str) -> threading.RLock:
    with _ORG_LOCKS_GUARD:
        lock = _ORG_LOCKS.get(org_id)
        if lock is None:
            lock = threading.RLock()
            _ORG_LOCKS[org_id] = lock
        return lock


def _org_lease_key(org_id: str) -> str:
    return f"org-provision:{org_id}"


def _renew_org_lease(org_id: str) -> None:
    if not renew_lock(_org_lease_key(org_id), ttl=_ORG_LEASE_TTL):
        raise _LeaseLost("ORG_PROVISION_LEASE_LOST")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error_text(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("error_code") or detail)
        return str(detail)
    return str(exc)


def _error(status: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": status, "error_code": error_code, "message": message},
    )


def _safe_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


_ORG_PARALLEL_WORKERS = 2


def org_hub_capabilities(org: dict | None, *, fresh: bool = True,
                         binding: dict | None = None) -> dict:
    org = org or {}
    personal = bool(org.get("is_personal"))
    org_id = str(org.get("id") or "")
    repo_key = str(org.get("org_repo_key") or "")
    scene_id = str(org.get("org_scene_id") or "")
    probe_errors: list[str] = []
    if repo_key and binding is None:
        try:
            binding = get_managed_repo_binding(repo_key)
        except Exception as exc:
            log.warning(f"org_hub_capabilities binding read failed org={org_id}: {exc}")
            probe_errors.append("binding_unavailable")
    repo_ready = bool(
        binding
        and str(binding.get("org_id") or "") == org_id
        and _safe_int(binding.get("is_org_repo")) == 1
        and _binding_hook_ready(binding)
    )
    scene_ready = False
    if repo_key and scene_id:
        try:
            from src.domains.mgmt.pipeline_config import get_pipeline_config

            cfg = get_pipeline_config(scene_id, repo_key=repo_key, use_cache=not fresh) or {}
            scene_ready = str(cfg.get("scene_id") or "") == scene_id
        except Exception as exc:
            log.warning(f"org_hub_capabilities scene read failed org={org_id}: {exc}")
            probe_errors.append("scene_unavailable")
    status_ready = str(org.get("provision_status") or "") == "ready"
    full = bool(not personal and status_ready and repo_ready and scene_ready)
    if personal:
        mode = "personal"
    elif full:
        mode = "full"
    else:
        mode = "legacy"
    return {
        "org_mode": mode,
        "capabilities": {
            "org_repo": repo_ready,
            "org_scene": scene_ready,
            "org_pipeline": full,
            "repo_map_analysis": full,
        },
        "upgrade_required": bool(not personal and not full),
        "capability_probe_errors": probe_errors,
    }


def org_hub_capabilities_many(orgs: list[dict] | None) -> dict[str, dict]:
    rows = list(orgs or [])
    keys = [str((o or {}).get("org_repo_key") or "") for o in rows]
    keys = [k for k in dict.fromkeys(keys) if k]
    bindings: dict[str, dict] = {}
    if keys:
        try:
            from src.domains.mgmt.user.org_db import get_managed_repo_bindings

            bindings = get_managed_repo_bindings(keys)
        except Exception as exc:
            log.warning(f"org_hub_capabilities_many batch binding read failed: {exc}")
    out: dict[str, dict] = {}
    for o in rows:
        oid = str((o or {}).get("id") or "")
        if not oid:
            continue
        key = str((o or {}).get("org_repo_key") or "")
        out[oid] = org_hub_capabilities(
            o, fresh=False, binding=(bindings.get(key, {}) if key else None))
    return out


def _serialize_org(org: dict | None, *, skipped: bool = False) -> dict:
    org = org or {}
    status = org.get("provision_status") or "none"
    error = org.get("provision_error") or ""
    return {
        "org_id": org.get("id", 0),
        "org_repo_key": org.get("org_repo_key") or "",
        "org_scene_id": org.get("org_scene_id") or "",
        "provision_status": status,
        "provision_error": error,
        "error": error,
        "provisioned_at": org.get("provisioned_at") or "",
        "skipped": skipped,
        **org_hub_capabilities(org),
    }


def _set_provision_fields(org_id: str, **fields) -> None:
    update_org_provision_fields(org_id, **fields)


def _owner_user(org: dict) -> dict:
    owner_id = str(org.get("owner_id") or "").strip()
    username = f"user-{owner_id}" if owner_id else ""
    login_provider = ""
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id

        account = get_grape_account_by_id(owner_id) or {}
        username = account.get("username") or username
        login_provider = account.get("login_provider") or ""
    except Exception as exc:
        log.warning(f"org_provision: load owner account failed org={org.get('id')}: {exc}")
    return {
        "id": owner_id,
        "user_id": owner_id,
        "username": username,
        "login_provider": login_provider,
        "auth_type": "jwt",
    }


def _repo_name(org: dict) -> str:
    raw = str(org.get("slug") or org.get("name") or f"repo-{org.get('id') or 0}").strip().lower()
    slug = re.sub(r"[^a-z0-9_.-]+", "-", raw).strip("-.") or f"repo-{org.get('id') or 0}"
    name = slug
    if len(name) > 80:
        name = f"{name[:64].rstrip('-')}-{org.get('id') or 0}"
    return name


def _repo_description(org: dict) -> str:
    return f"Managed repository for organization {org.get('name') or org.get('id')}"


def _repo_create_options(org: dict) -> dict:
    provider = str(org.get("org_repo_provider") or "").strip().lower()
    owner = str(org.get("org_repo_owner") or "").strip()
    path = str(org.get("org_repo_path") or "").strip()
    name = str(org.get("org_repo_name") or "").strip() or _repo_name(org)
    try:
        private = bool(int(org.get("org_repo_private")
                           if org.get("org_repo_private") is not None else 1))
    except (TypeError, ValueError):
        private = True
    return {
        "provider": provider,
        "owner": owner,
        "name": name,
        "path": path,
        "private": private,
    }


def _resolve_repo_provider(org: dict, owner_user: dict) -> tuple[str, str]:
    provider = str(org.get("org_repo_provider") or "").strip().lower()
    if not provider:
        return _get_user_provider_and_token(
            owner_user.get("username", ""),
            owner_user.get("login_provider", ""),
            owner_user.get("id", 0),
        )
    from src.api.deps import get_user_token_for

    token = get_user_token_for(
        owner_user.get("username", ""),
        user_id=str(owner_user.get("id") or ""),
        provider=provider,
    )
    return provider, token or ""


def _claim_existing_org_repo(org: dict, name: str) -> str:
    try:
        owner_user = _owner_user(org)
        provider, token = _resolve_repo_provider(org, owner_user)
        if not token:
            return ""
        expected_description = _repo_description(org)
        configured_owner = str(org.get("org_repo_owner") or "").strip()
        if not configured_owner:
            existing = check_repo_name(name, owner_user) or {}
            full_name = str(existing.get("full_name") or "").strip()
            if not existing.get("exists") or not full_name:
                return ""
            claimed_description = str(existing.get("description") or "").strip()
            if not existing.get("private") or claimed_description != expected_description:
                log.warning(
                    f"org_provision claim skipped ownership evidence mismatch "
                    f"org={org.get('id')} repo={full_name} private={existing.get('private')} "
                    f"description={claimed_description!r}"
                )
                return ""
            repo_key = to_repo_key(full_name, provider=provider)
            log.info(f"org_provision claimed existing repo org={org.get('id')} repo={repo_key}")
            return repo_key

        from src.domains.runtime import public as runtime_public
        VcsApiClient = runtime_public.VcsApiClient

        existing = VcsApiClient(provider, token, configured_owner, name).get_repo_info() or {}
        if not isinstance(existing, dict) or existing.get("error"):
            return ""
        full_name = str(existing.get("full_name") or "").strip() or f"{configured_owner}/{name}"
        claimed_description = str(existing.get("description") or "").strip()
        is_private = bool(existing.get("private")) or \
            str(existing.get("visibility") or "").strip().lower() == "private"
        if not is_private or claimed_description != expected_description:
            log.warning(
                f"org_provision claim skipped ownership evidence mismatch "
                f"org={org.get('id')} repo={full_name} private={is_private} "
                f"description={claimed_description!r}"
            )
            return ""
        repo_key = to_repo_key(full_name, provider=provider)
        log.info(f"org_provision claimed existing repo org={org.get('id')} repo={repo_key}")
        return repo_key
    except Exception as exc:
        log.warning(
            f"org_provision claim existing repo failed org={org.get('id')} name={name}: {exc}"
        )
        return ""


def _create_org_repo(org: dict) -> str:
    _renew_org_lease(org["id"])
    owner_user = _owner_user(org)
    options = _repo_create_options(org)
    name = options["name"]
    private = bool(options["private"])
    try:
        result = create_new_repo(
            CreateRepoBody(
                name=name,
                description=_repo_description(org),
                private=private,
                visibility="private" if private else "public",
                auto_init=True,
                default_branch="main",
                host_after_create=False,
                provider=options["provider"],
                owner=options["owner"],
                path=options["path"],
            ),
            owner_user,
        )
    except Exception:
        existing_key = _claim_existing_org_repo(org, name)
        if existing_key:
            _set_provision_fields(org["id"], org_repo_key=existing_key)
            _renew_org_lease(org["id"])
            return existing_key
        raise
    _renew_org_lease(org["id"])
    result = result or {}
    full_name = str(result.get("full_name") or "").strip()
    if not full_name:
        repo = result.get("repo") or {}
        full_name = str(repo.get("full_name") or "").strip()
    if not full_name:
        raise RuntimeError("VCS repository creation returned no full_name")
    provider = str(result.get("provider") or options["provider"] or "").strip().lower()
    if not provider:
        provider, _token = _get_user_provider_and_token(
            owner_user.get("username", ""),
            owner_user.get("login_provider", ""),
            owner_user.get("id", 0),
        )
        provider = provider or "gitcode"
    repo_key = to_repo_key(full_name, provider=provider)
    _set_provision_fields(org["id"], org_repo_key=repo_key)
    return repo_key


def _bind_org_repo(org: dict, repo_key: str) -> None:
    result = bind_managed_repo_to_org(
        repo_key,
        str(org["id"] or ""),
        str(org.get("owner_id") or ""),
        is_org_repo=1,
        max_repos=int(org.get("max_repos") or 0),
    )
    if result in ("bound", "already_bound"):
        if result == "bound":
            log_audit(
                "org_repo_bind",
                user_id=str(org.get("owner_id") or ""),
                operator_id=str(org.get("owner_id") or ""),
                detail={
                    "org_id": str(org["id"] or ""),
                    "repo_key": repo_key,
                    "is_org_repo": True,
                    "via": "org_provision",
                },
            )
        try:
            from src.domains.mgmt import org_analysis

            org_analysis.ensure_analysis_automation(str(org["id"] or ""),
                                                     actor_id=str(org.get("owner_id") or ""))
        except Exception as _ae:
            log.warning(f"org_provision analysis automation failed org={org.get('id')}: {_ae}")
        return
    code = {
        "protected": "ORG_REPO_PROTECTED",
        "quota": "ORG_REPO_QUOTA_EXCEEDED",
        "busy": "ORG_REPO_BUSY",
        "conflict": "REPO_ALREADY_BOUND",
        "not_hosted": "REPO_NOT_HOSTED",
    }.get(result, "ORG_REPO_BIND_FAILED")
    raise RuntimeError(code)


def _binding_hook_ready(binding: dict | None) -> bool:
    if not binding:
        return False
    if _safe_int(binding.get("webhook_id")) <= 0:
        return False
    return str(binding.get("host_status") or "") != "webhook_pending"


def _org_repo_binding(org: dict, repo_key: str) -> dict | None:
    binding = get_managed_repo_binding(repo_key)
    if not binding:
        return None
    org_id = str(org.get("id") or "")
    bound_org_id = str(binding.get("org_id") or "")
    if bound_org_id in ("", org_id):
        return binding
    owner = get_org(bound_org_id)
    if owner and not owner.get("is_personal"):
        owner_label = str(owner.get("name") or bound_org_id)
        raise RuntimeError(f"REPO_ALREADY_BOUND:owner={owner_label}")
    clear_managed_repo_org_binding(repo_key, bound_org_id)
    previous_webhook_id = _safe_int(binding.get("webhook_id"))
    log_audit(
        "org_repo_bind_reclaim",
        user_id=str(org.get("owner_id") or ""),
        operator_id=str(org.get("owner_id") or ""),
        detail={
            "org_id": org_id,
            "repo_key": repo_key,
            "previous_org": bound_org_id,
            "previous_org_exists": bool(owner),
            "previous_webhook_id": previous_webhook_id,
        },
    )
    log.info(
        f"org_provision reclaimed org repo residue org={org_id} repo={repo_key} "
        f"previous_org={bound_org_id} previous_org_exists={bool(owner)} "
        f"previous_webhook_id={previous_webhook_id}"
    )
    binding = get_managed_repo_binding(repo_key)
    if binding and str(binding.get("org_id") or "") in ("", org_id):
        return binding
    return None


def _org_host_fast_context(org: dict, repo_key: str, bound_org_id: str) -> dict | None:
    from src.domains.mgmt.user.db import (
        _rebuild_webhook_url_for_provider,
        get_webhook_url,
    )
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
    from src.domains.runtime.public import get_platform_card
    from src.kernel.repo_key import parse_repo_key

    owner_user = _owner_user(org)
    provider, owner_token = _resolve_repo_provider(org, owner_user)
    if not owner_token:
        return None
    _prov, owner, name = parse_repo_key(repo_key)
    provider = provider or _prov
    if getattr(get_platform_card(provider), "webhook_dialect", "") != "gitee_v5":
        return None
    hcfg = get_hosting_provider_config(provider)
    bot_token = str(hcfg.get("bot_token") or "")
    bot_user = str(hcfg.get("bot_username") or "")
    webhook_url = get_webhook_url()
    if webhook_url:
        webhook_url = _rebuild_webhook_url_for_provider(webhook_url, provider)
    if not (bot_token and bot_user and webhook_url):
        return None
    return {
        "owner_user": owner_user,
        "provider": provider,
        "owner": owner,
        "name": name,
        "owner_token": owner_token,
        "hcfg": hcfg,
        "bot_token": bot_token,
        "bot_user": bot_user,
        "webhook_url": webhook_url,
        "host_user": {**owner_user, "org_id": bound_org_id},
        "bound_org_id": bound_org_id,
    }


def _org_host_fast_parallel_remote(ctx: dict, org: dict, repo_key: str) -> tuple:
    from concurrent.futures import ThreadPoolExecutor

    from src.domains.mgmt.routes.repos import _v5_host_precheck
    from src.domains.mgmt.user.repo_manager import add_collaborator

    _v5_host_precheck(ctx["provider"], ctx["owner"], ctx["name"], ctx["owner_token"],
                      ctx["host_user"], lambda *a, **k: None)
    with ThreadPoolExecutor(max_workers=_ORG_PARALLEL_WORKERS,
                                    thread_name_prefix="org-host") as pool:
        f_hook = pool.submit(ctx["hcfg"]["find_webhook"], ctx["bot_token"],
                             ctx["owner"], ctx["name"], ctx["webhook_url"])
        f_invite = pool.submit(add_collaborator, ctx["owner_token"], ctx["owner"],
                               ctx["name"], ctx["bot_user"], "maintainer")
        existing_id = f_hook.result()
        try:
            invite_ok = bool((f_invite.result() or (False, ""))[0])
        except Exception as exc:
            log.warning(f"org host parallel: bot invite failed org={org.get('id')} "
                        f"repo={repo_key}: {exc}")
            invite_ok = False
    return existing_id, invite_ok


def _org_host_fast_bot_state(ctx: dict, org: dict, repo_key: str,
                             invite_ok: bool) -> tuple:
    import secrets

    from src.domains.mgmt.user.repo_manager import (
        _RateLimitedError,
        accept_invite_for_repo,
        get_member_permission,
    )

    bot_token, bot_user = ctx["bot_token"], ctx["bot_user"]
    bot_usable = False
    use_path_b = False
    if invite_ok:
        bot_usable = True
        try:
            accept_invite_for_repo(bot_token, ctx["owner"], ctx["name"])
        except Exception as exc:
            log.warning(f"org host parallel: accept invite failed org={org.get('id')} "
                        f"repo={repo_key} bot={bot_user}: {exc}")
        try:
            _perm = get_member_permission(bot_token, ctx["owner"], ctx["name"], bot_user) or {}
            if int(_perm.get("access_level") or 0) < 40:
                use_path_b = True
                log.warning(f"org host parallel: bot access<40 org={org.get('id')} "
                            f"repo={repo_key}, fallback path B")
        except _RateLimitedError as exc:
            log.warning(f"org host parallel: bot permission rate-limited org={org.get('id')} "
                        f"repo={repo_key}: {exc}")
        except Exception as exc:
            log.warning(f"org host parallel: bot permission probe failed org={org.get('id')} "
                        f"repo={repo_key}, fallback path B: {exc}")
            use_path_b = True
    else:
        try:
            _perm = get_member_permission(bot_token, ctx["owner"], ctx["name"], bot_user) or {}
            bot_usable = int(_perm.get("access_level") or 0) >= 40
        except Exception as exc:
            log.warning(f"org host parallel: bot permission fallback probe failed "
                        f"org={org.get('id')} repo={repo_key}: {exc}")
            bot_usable = False
        use_path_b = not bot_usable
    if use_path_b:
        bot_usable = False
        return bot_usable, True, secrets.token_urlsafe(32), ctx["owner_token"]
    return bot_usable, False, secrets.token_urlsafe(32), bot_token


def _org_host_fast_write(ctx: dict, org: dict, repo_key: str,
                         bot_usable: bool, use_path_b: bool,
                         webhook_secret: str, webhook_token: str) -> None:
    from src.domains.mgmt.user.db import (
        add_managed_repo,
        invalidate_user_repos,
        mark_user_repo_join,
    )

    hcfg = ctx["hcfg"]
    hook_id = hcfg["setup_webhook"](
        webhook_token, ctx["owner"], ctx["name"], ctx["webhook_url"],
        **hcfg["setup_webhook_kwargs"](webhook_secret, webhook_token, use_path_b))
    from src.domains.runtime.onboarding import cleanup_stale_repo_data

    cleanup_stale_repo_data(repo_key)
    bot_tok_db, bot_name_db = (
        (ctx["bot_token"], ctx["bot_user"]) if bot_usable else ("", ""))
    add_managed_repo(
        repo_key, ctx["owner"], ctx["name"], webhook_id=hook_id,
        **{hcfg["db_token_field"]: "" if (use_path_b or webhook_secret) else webhook_token,
           hcfg["db_bot_token_field"]: bot_tok_db},
        bot_username=bot_name_db, org_id=ctx["bound_org_id"],
        host_user_id=(str(ctx["host_user"].get("id") or "") if use_path_b else 0),
        webhook_secret=webhook_secret, webhook_url=ctx["webhook_url"])
    _bind_org_repo(org, repo_key)
    try:
        from src.domains.mgmt.user.db import set_host_status as _shs
        _shs(repo_key, "")
    except Exception as exc:
        log.warning(f"org host parallel finalize status clear failed {repo_key}: {exc}")
    try:
        from src.api.session_store import ensure_default_agent_sessions

        _uid = str(ctx["host_user"].get("id") or "")
        mark_user_repo_join(_uid, repo_key, is_join=True, is_admin=True)
        ensure_default_agent_sessions(repo_key)
        invalidate_user_repos(_uid)
    except Exception as exc:
        log.warning(f"org host parallel finalize partial org={org['id']}: {exc}")


def _host_org_repo_parallel(org: dict, repo_key: str) -> None:
    _renew_org_lease(org["id"])
    binding = _org_repo_binding(org, repo_key)
    bound_org_id = str((binding or {}).get("org_id") or "")
    if binding:
        if _binding_hook_ready(binding):
            _bind_org_repo(org, repo_key)
            _renew_org_lease(org["id"])
            return

    fallback = False
    try:
        ctx = _org_host_fast_context(org, repo_key, bound_org_id)
        if not ctx:
            fallback = True
        else:
            existing_id, invite_ok = _org_host_fast_parallel_remote(ctx, org, repo_key)
            if existing_id:
                fallback = True
            else:
                bot_usable, use_path_b, webhook_secret, webhook_token = (
                    _org_host_fast_bot_state(ctx, org, repo_key, invite_ok))
                _org_host_fast_write(ctx, org, repo_key, bot_usable, use_path_b,
                                     webhook_secret, webhook_token)
                _renew_org_lease(org["id"])
    except Exception as exc:
        log.warning(f"org host parallel fallback to host_repo org={org.get('id')}: {exc}")
        fallback = True
    if fallback:
        return _host_org_repo(org, repo_key)


def _host_org_repo(org: dict, repo_key: str) -> None:
    _renew_org_lease(org["id"])
    binding = _org_repo_binding(org, repo_key)
    bound_org_id = str((binding or {}).get("org_id") or "")
    if binding:
        if _binding_hook_ready(binding):
            _bind_org_repo(org, repo_key)
            _renew_org_lease(org["id"])
            return

    owner_user = _owner_user(org)
    host_user = {**owner_user, "org_id": bound_org_id}
    result = host_repo(
        RepoAction(full_name=from_repo_key(repo_key)),
        host_user,
        request=None,
        provider=repo_key.split(":", 1)[0],
    )
    if isinstance(result, dict) and result.get("hosted") is False:
        raise RuntimeError(result.get("message") or "repository hosting failed")
    _bind_org_repo(org, repo_key)
    _renew_org_lease(org["id"])


def _ensure_org_scene(org: dict, repo_key: str, *,
                      fallback_branch: str = "main") -> str:
    _renew_org_lease(org["id"])
    scene_id = org.get("org_scene_id") or ""
    if not scene_id:
        scene_id = f"custom-org-{uuid.uuid4()}"
        _set_provision_fields(org["id"], org_scene_id=scene_id)
    owner_user = _owner_user(org)
    from src.domains.mgmt.org_repo_branch import resolve_org_repo_default_branch
    from src.domains.mgmt.org_context_repo import ORG_REPO_DEFAULT_BRANCH

    work_branch = resolve_org_repo_default_branch(
        org, repo_key, fallback=fallback_branch or ORG_REPO_DEFAULT_BRANCH)
    create_org_scene(
        scene_id=scene_id,
        org_name=org.get("name") or "",
        repo_key=repo_key,
        created_by=owner_user.get("username") or "",
        org_id=str(org["id"] or ""),
        work_branch=work_branch,
    )
    # 组织仓库默认场景 = 组织场景：保证直接在组织仓库开 Issue 时 issue_opened 按
    # 组织场景首节点（org_vod / org_intake）启动，而不是回落到普通模板。
    from src.domains.mgmt.user.db import set_repo_scene_verified
    _drs = set_repo_scene_verified(repo_key, scene_id)
    if not _drs.get("ok"):
        log.warning(f"org_provision set default scene failed org={org['id']}: "
                    f"{_drs.get('error')}")
    # 任务可能先于场景创建（_bind_org_repo 早于 _ensure_org_scene）：场景落库后
    # 再 ensure 一次，让每日分析任务拿到场景上的真实 work_branch。
    try:
        from src.domains.mgmt import org_analysis

        org_analysis.ensure_analysis_automation(
            str(org["id"]), actor_id=owner_user.get("id") or "")
    except Exception as exc:
        log.warning(f"org_provision ensure analysis branch failed org={org['id']}: {exc}")
    _renew_org_lease(org["id"])
    return scene_id


def _ensure_org_repo_branches(org: dict, repo_key: str, *,
                              enforce_default: bool = True,
                              created: bool = False) -> None:
    from src.domains.mgmt.org_context_repo import (
        ORG_REPO_COMBINED_BRANCH,
        ORG_REPO_DEFAULT_BRANCH,
        ensure_org_repo_branches_bare,
    )
    from src.domains.mgmt.user.repo_manager import set_default_branch
    from src.domains.runtime import public as runtime_public
    from src.kernel.repo_key import parse_repo_key

    org_id = str(org.get("id") or "")
    if not org_id or not repo_key:
        raise RuntimeError("org repo missing")

    owner_user = _owner_user(org)
    provider, token = _resolve_repo_provider(org, owner_user)
    if not token:
        raise RuntimeError("VCS token missing after hosting")
    _prov, owner, name = parse_repo_key(repo_key)
    provider = provider or _prov
    client = runtime_public.VcsApiClient(provider, token, owner, name)

    def _branch_names() -> set[str]:
        return {str(b.get("name") or "") for b in (client.list_branches() or [])}

    names = _branch_names()
    if ORG_REPO_DEFAULT_BRANCH not in names:
        if not ensure_org_repo_branches_bare(org_id):
            raise RuntimeError(
                f"default branch {ORG_REPO_DEFAULT_BRANCH} missing (branches={sorted(names)})")
        names = _branch_names()
        if enforce_default and ORG_REPO_DEFAULT_BRANCH not in names:
            raise RuntimeError(
                f"default branch {ORG_REPO_DEFAULT_BRANCH} missing after bootstrap")
    if ORG_REPO_COMBINED_BRANCH not in names:
        created_branch = client.create_branch(
            ORG_REPO_COMBINED_BRANCH, refs=ORG_REPO_DEFAULT_BRANCH) or {}
        if created_branch.get("error"):
            raise RuntimeError(
                f"create branch {ORG_REPO_COMBINED_BRANCH} failed: "
                f"{str(created_branch.get('error'))[:200]}")
        names = _branch_names()
        if ORG_REPO_COMBINED_BRANCH not in names:
            raise RuntimeError(
                f"branch {ORG_REPO_COMBINED_BRANCH} missing after create "
                f"(branches={sorted(names)})")

    if created:
        return
    info = client.get_repo_info() or {}
    if info.get("error"):
        raise RuntimeError(f"repo info failed: {str(info.get('error'))[:200]}")
    current_default = str(info.get("default_branch") or "")
    expected_default = ORG_REPO_DEFAULT_BRANCH if enforce_default else (
        current_default or ORG_REPO_DEFAULT_BRANCH)
    if expected_default in names and current_default != expected_default:
        if not set_default_branch(token, owner, name, expected_default, provider=provider):
            raise RuntimeError(
                f"set default branch failed: {current_default} -> {expected_default}")
    elif enforce_default and current_default != ORG_REPO_DEFAULT_BRANCH:
        raise RuntimeError(
            f"unexpected default branch {current_default!r}, expected {ORG_REPO_DEFAULT_BRANCH}")


def _normalize_repo_key(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise _error(400, "INVALID_REPO", "repo_key 不能为空")
    provider = "gitcode"
    if ":" in text:
        provider, text = text.split(":", 1)
        provider = provider.strip().lower()
        from src.domains.runtime.public import get_platform_card

        if get_platform_card(provider) is None:
            raise _error(400, "INVALID_REPO",
                         f"repo_key provider 未登记平台卡: {provider}")
        text = text.strip()
    parts = text.split("/")
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise _error(400, "INVALID_REPO", "repo_key 必须为 provider:owner/repo 或 owner/repo")
    return to_repo_key(text, provider=provider)


def _delete_vcs_repo(repo_key: str, token: str) -> None:
    from src.domains.mgmt.user import repo_manager
    from src.kernel.repo_key import parse_repo_key

    provider, owner, name = parse_repo_key(repo_key or "")
    repo_manager.delete_repo_for_provider(provider, token, owner, name)


def delete_org_with_cleanup(org_id: str, *, delete_remote_repo: bool = True,
                            operator_id: str = "system") -> dict:
    from src.domains.mgmt.user.org_db import (
        delete_org, delete_org_repo_records, delete_org_scenes,
        get_org, list_org_repos, unbind_org_repo_local,
    )

    org = get_org(org_id)
    if not org:
        raise _error(404, "ORG_NOT_FOUND", "组织不存在")
    if org.get("is_personal"):
        raise _error(400, "PERSONAL_ORG_NOT_DELETABLE", "个人组织不可删除")

    result = {"deleted_remote": [], "removed_local": [], "unbound": [], "errors": []}
    repos = list_org_repos(org_id)
    default_token = ""
    owner = {}
    if delete_remote_repo:
        try:
            from src.api.deps import get_user_token_with_refresh

            owner = _owner_user(org)
            default_token = get_user_token_with_refresh(
                owner.get("username") or "", owner.get("id") or "")
        except Exception as exc:
            log.warning(f"org delete: load owner token failed org={org_id}: {exc}")

    _provider_tokens: dict[str, str] = {}

    def _token_for_repo(repo_key: str, provider: str) -> str:
        try:
            from src.domains.mgmt.user import db as _udb

            _t = _udb.get_repo_token_for(repo_key) or ""
            if _t:
                return _t
        except Exception as exc:
            log.debug(f"org delete: repo token lookup skipped repo={repo_key}: {exc}")
        return _token_for_provider(provider)

    def _token_for_provider(provider: str) -> str:
        if provider in _provider_tokens:
            return _provider_tokens[provider]
        token = ""
        if provider and owner:
            try:
                from src.api.deps import get_user_token_for

                token = get_user_token_for(
                    owner.get("username") or "",
                    user_id=str(owner.get("id") or ""),
                    provider=provider,
                )
            except Exception as exc:
                log.warning(
                    f"org delete: load {provider} token failed org={org_id}: {exc}")
        token = token or default_token
        _provider_tokens[provider] = token
        return token

    for row in repos:
        repo_key = (row or {}).get("repo_key") or ""
        if not repo_key or not row.get("is_org_repo") or not delete_remote_repo:
            continue
        from src.kernel.repo_key import parse_repo_key

        provider = parse_repo_key(repo_key)[0]
        token = _token_for_repo(repo_key, provider)
        if token:
            try:
                _delete_vcs_repo(repo_key, token)
                result["deleted_remote"].append(repo_key)
            except Exception as exc:
                log.warning(f"org delete: remote repo delete failed repo={repo_key}: {exc}")
                result["errors"].append(f"{repo_key}: {str(exc)[:160]}")
        else:
            result["errors"].append(f"{repo_key}: 无可用 token，未删除远端仓库")

    try:
        from src.domains.mgmt import org_analysis

        org_analysis.disable_analysis_automation(org_id)
    except Exception as exc:
        log.warning(f"org delete: analysis automation cleanup failed org={org_id}: {exc}")

    with org_db_lock:
        for row in repos:
            repo_key = (row or {}).get("repo_key") or ""
            if not repo_key:
                continue
            if row.get("is_org_repo"):
                delete_org_repo_records(repo_key)
                result["removed_local"].append(repo_key)
            elif unbind_org_repo_local(repo_key, org_id):
                result["unbound"].append(repo_key)

        try:
            delete_org_scenes(org_id)
        except Exception as exc:
            log.warning(f"org delete: scene cleanup failed org={org_id}: {exc}")

        delete_org(org_id, operator_id=operator_id)

        for row in list_org_repos(org_id):
            repo_key = (row or {}).get("repo_key") or ""
            if not repo_key:
                continue
            if row.get("is_org_repo"):
                delete_org_repo_records(repo_key)
                if repo_key not in result["removed_local"]:
                    result["removed_local"].append(repo_key)
            elif unbind_org_repo_local(repo_key, org_id):
                if repo_key not in result["unbound"]:
                    result["unbound"].append(repo_key)

    log.info(
        f"org delete: org={org_id} remote={len(result['deleted_remote'])} "
        f"local={len(result['removed_local'])} unbound={len(result['unbound'])} "
        f"errors={len(result['errors'])}"
    )
    return result


def manual_bind_org_repo(org_id: str, repo_key: str, *, actor_id: str = "",
                         confirm: bool = False) -> dict:
    key = _normalize_repo_key(repo_key)
    lock = _org_lock(str(org_id))
    with lock:
        org = get_org(str(org_id))
        if not org:
            raise _error(404, "ORG_NOT_FOUND", "组织不存在")
        if is_org_personal(str(org_id)):
            raise _error(400, "INVALID_ORG_CONTEXT", "个人组织不支持手动绑定组织仓库")

        binding = get_managed_repo_binding(key)
        if not binding:
            raise _error(404, "REPO_NOT_HOSTED", "仓库尚未托管")
        bound_org_id = str(binding.get("org_id") or "")
        if bound_org_id not in ("", str(org_id)) and org_exists(bound_org_id):
            raise _error(409, "REPO_ALREADY_BOUND", "仓库已归属其它组织")

        previous_key = org.get("org_repo_key") or ""
        replaced = bool(previous_key and previous_key != key)
        if replaced:
            if not confirm:
                raise _error(409, "CONFIRM_REQUIRED", "组织已绑定其它仓库，替换需 confirm=true")
            if has_running_org_dispatch(str(org_id), previous_key,
                                        statuses=DISPATCH_IN_FLIGHT):
                raise _error(409, "ORG_REPO_EXISTS", "旧组织仓库仍被运行中的下派引用，暂不可替换")

        scene_id = org.get("org_scene_id") or ""
        if not scene_id:
            _lease_key = _org_lease_key(str(org_id))
            if not acquire_lock(_lease_key, ttl=_ORG_LEASE_TTL):
                raise _error(409, "ORG_PROVISION_BUSY", "组织 provisioning 进行中，请稍后重试")
            try:
                scene_id = _ensure_org_scene(org, key)
            except Exception as exc:
                _set_provision_fields(org_id, org_scene_id="")
                log.warning(f"org_provision manual bind scene failed org={org_id}: {exc}")
                raise _error(500, "SCENE_CREATE_FAILED", "组织场景创建失败") from exc
            finally:
                release_lock(_lease_key)

        if not bind_repo_as_org_repo(key, str(org_id), str(actor_id or "")):
            latest = get_managed_repo_binding(key)
            if not latest or str(latest.get("org_id") or "") != str(org_id):
                raise _error(409, "REPO_ALREADY_BOUND", "仓库归属已变化，请刷新后重试")
        if replaced:
            clear_org_repo_flag(previous_key, str(org_id))

        _set_provision_fields(
            org_id,
            org_repo_key=key,
            provision_status="ready",
            provision_error="",
            provisioned_at=_utc_now(),
        )
        log_audit(
            "org_provision_manual_bind",
            user_id=str(actor_id or ""),
            operator_id=str(actor_id or ""),
            detail={
                "org_id": str(org_id),
                "repo_key": key,
                "previous_repo_key": previous_key,
                "replaced": replaced,
                "scene_id": scene_id,
            },
        )

        try:
            from src.domains.mgmt import org_analysis

            org_analysis.ensure_analysis_automation(org_id, actor_id=actor_id)
        except Exception as _ae:
            log.warning(f"org_provision manual bind analysis automation failed org={org_id}: {_ae}")

        return _serialize_org(get_org(org_id))


def _provision_complete(org: dict | None, caps: dict | None) -> bool:
    return ((org or {}).get("provision_status") or "none") == "ready" \
        and not (caps or {}).get("upgrade_required")


def _provision_org_impl(org_id: str) -> dict:
    def _org_not_found() -> dict:
        return {
            "org_id": org_id,
            "org_repo_key": "",
            "org_scene_id": "",
            "provision_status": "failed",
            "provision_error": "ORG_NOT_FOUND",
            "error": "ORG_NOT_FOUND",
            "provisioned_at": "",
            "skipped": False,
        }

    pre_org = get_org(org_id)
    if not pre_org:
        return _org_not_found()
    if is_org_personal(org_id):
        return _serialize_org(pre_org, skipped=True)
    pre_caps = org_hub_capabilities(pre_org)
    if _provision_complete(pre_org, pre_caps):
        return _serialize_org(pre_org)

    lock = _org_lock(str(org_id))
    with lock:
        org = get_org(org_id)
        if not org:
            return _org_not_found()
        if is_org_personal(org_id):
            return _serialize_org(org, skipped=True)
        if org == pre_org and _provision_complete(org, pre_caps):
            return _serialize_org(org)
        if org != pre_org and _provision_complete(org, org_hub_capabilities(org)):
            return _serialize_org(org)
        org_at_lock = org

        lease_key = _org_lease_key(org_id)
        if not acquire_lock(lease_key, ttl=_ORG_LEASE_TTL):
            return _serialize_org(org)
        attempt = uuid.uuid4().hex
        try:
            org = get_org(org_id) or org
            if is_org_personal(org_id):
                return _serialize_org(org, skipped=True)
            if org == org_at_lock and _provision_complete(org, pre_caps):
                return _serialize_org(org)
            if org != org_at_lock and _provision_complete(org, org_hub_capabilities(org)):
                return _serialize_org(org)

            _renew_org_lease(org_id)
            _set_provision_fields(
                org_id,
                provision_status="pending",
                provision_error="",
                provision_attempt=attempt,
            )
            org = get_org(org_id) or org
            repo_key = org.get("org_repo_key") or ""
            created_repo = not bool(repo_key)
            if not repo_key:
                _set_provision_fields(org_id, provision_status="repo_creating")
                org = get_org(org_id) or org
                repo_key = _create_org_repo(org)

            org = get_org(org_id) or org
            repo_key = org.get("org_repo_key") or repo_key
            _set_provision_fields(org_id, provision_status="branches_creating")
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=_ORG_PARALLEL_WORKERS,
                                    thread_name_prefix="org-prov") as _pool:
                _f_host = _pool.submit(_host_org_repo_parallel, org, repo_key)
                _f_branch = _pool.submit(
                    _ensure_org_repo_branches, org, repo_key,
                    enforce_default=created_repo, created=created_repo)
                _host_exc = _branch_exc = None
                try:
                    _f_host.result()
                except Exception as exc:
                    _host_exc = exc
                try:
                    _f_branch.result()
                except Exception as exc:
                    _branch_exc = exc

            if _host_exc is not None:
                raise _host_exc
            if _branch_exc is not None:
                message = _error_text(_branch_exc)[:1000]
                log.warning(f"org_provision branches pending org={org_id}: {message}")
                _set_provision_fields(
                    org_id,
                    provision_status="branches_pending",
                    provision_error=message,
                )
                _renew_org_lease(org_id)
                return _serialize_org(get_org(org_id))

            org = get_org(org_id) or org
            _set_provision_fields(org_id, provision_status="scene_creating")
            from src.domains.mgmt.org_context_repo import (
                ORG_REPO_COMBINED_BRANCH,
                ORG_REPO_DEFAULT_BRANCH,
            )

            _ensure_org_scene(
                org, repo_key,
                fallback_branch=ORG_REPO_DEFAULT_BRANCH)
            try:
                from src.domains.mgmt.pipeline_config import set_org_scene_work_branch

                _scene_id = (get_org(org_id) or org).get("org_scene_id") or ""
                if _scene_id:
                    set_org_scene_work_branch(
                        _scene_id, repo_key, ORG_REPO_COMBINED_BRANCH)
            except Exception as _wb_exc:
                log.warning(f"org_provision set work branch failed org={org_id}: {_wb_exc}")

            _renew_org_lease(org_id)
            _set_provision_fields(
                org_id,
                provision_status="ready",
                provision_error="",
                provisioned_at=_utc_now(),
            )
            _kick_content_sync(org_id)
            

            _refresh_org_overview(org_id)
            _schedule_repo_inventory_sync(org_id)

        except _LeaseLost:
            log.warning(f"org_provision lease lost org={org_id}")
            try:
                fail_org_provision_attempt(
                    org_id,
                    attempt,
                    "ORG_PROVISION_LEASE_LOST",
                )
            except Exception as mark_exc:
                log.warning(
                    f"org_provision lease-lost state update failed org={org_id}: {mark_exc}"
                )
        except Exception as exc:
            message = _error_text(exc)[:1000]
            log.warning(f"org_provision failed org={org_id}: {message}")
            _set_provision_fields(
                org_id,
                provision_status="failed",
                provision_error=message,
            )
        finally:
            release_lock(lease_key)
        return _serialize_org(get_org(org_id))


def provision_org(org_id: str) -> dict:
    from src.kernel import org_metrics
    from src.kernel.otel import feature_span

    started = time.monotonic()
    result_label = "failed"
    log_audit("org_provision_started", detail={"org_id": str(org_id)})
    try:
        with feature_span("org.provision", {"org_id": str(org_id)}):
            result = _provision_org_impl(org_id)
        result_label = str(result.get("provision_status") or "") or "unknown"
        _event = ("org_provision_completed" if result_label == "ready"
                  else ("org_provision_failed" if result_label == "failed" else ""))
        if _event:
            log_audit(
                _event,
                detail={
                    "org_id": str(org_id),
                    "provision_status": result_label,
                    "provision_error": str(result.get("provision_error") or "")[:500],
                },
            )
        return result
    except Exception as exc:
        result_label = "failed"
        log_audit("org_provision_failed", detail={
            "org_id": str(org_id),
            "provision_error": _error_text(exc)[:500],
        })
        raise
    finally:
        org_metrics.observe_provision(result_label, time.monotonic() - started)


def _kick_content_sync(org_id: str) -> None:
    org_id = str(org_id or "")
    if not org_id:
        return

    def _run() -> None:
        from src.domains.mgmt.org_context_repo import (
            sync_org_analysis_to_repo,
            sync_org_context_to_repo,
        )

        results: dict[str, bool] = {}
        for label, fn in (("context", sync_org_context_to_repo),
                          ("analysis", sync_org_analysis_to_repo)):
            for attempt in (1, 2):
                try:
                    results[label] = bool(fn(org_id))
                except Exception as exc:
                    results[label] = False
                    log.warning(f"org_provision async {label} sync attempt {attempt} "
                                f"failed org={org_id}: {exc}")
                if results[label]:
                    break
                if attempt == 1:
                    time.sleep(2)
        try:
            _refresh_org_overview(org_id)
        except Exception as exc:
            log.warning(f"org_provision async overview refresh failed org={org_id}: {exc}")
        log.info(
            f"org_provision async content sync done org={org_id} "
            f"context={results.get('context')} analysis={results.get('analysis')}")
        if not any(results.values()):
            try:
                log_audit(
                    "org_content_sync_failed",
                    detail={"org_id": org_id, **results},
                )
            except Exception as _ae:
                log.warning(f"org_provision content sync audit failed org={org_id}: {_ae}")

    threading.Thread(target=_run, name=f"org-content-sync-{org_id}", daemon=True).start()


def _refresh_org_overview(org_id: str) -> None:
    try:
        from src.domains.mgmt import org_context_store as _ocs
        from src.domains.mgmt.user.org_db import get_org, list_org_repos

        org = get_org(org_id) or {}
        if not org or int(org.get("is_personal") or 0):
            return
        repos = list_org_repos(org_id) or []
        scene_id = org.get("org_scene_id") or ""
        nodes: list = []
        try:
            from src.domains.mgmt.pipeline_config import get_pipeline_config

            cfg = get_pipeline_config(scene_id, repo_key=org.get("org_repo_key") or "") or {}
            nodes = cfg.get("nodes") or []
        except Exception:
            nodes = []
        lines = [
            "# 组织概览", "",
            f"- 名称：{org.get('name') or ''}",
            f"- Slug：{org.get('slug') or ''}",
            f"- 描述：{org.get('description') or '（未填写）'}",
            "- 类型：团队组织",
            f"- 组织仓库：`{org.get('org_repo_key') or ''}`",
            f"- 组织场景：`{scene_id}`",
        ]
        if nodes:
            lines.append("- 流水线节点：")
            for n in nodes:
                lines.append(
                    f"  - {n.get('name') or n.get('id') or ''}"
                    f"（tag={n.get('tag') or ''}, skill={n.get('skill') or ''}）")
        if repos:
            lines.append(f"- 已关联目标仓库（{len(repos)}）：")
            for r in repos:
                lines.append(
                    f"  - `{r.get('repo_key') or ''}`"
                    + ("（组织自动仓库）" if r.get("is_org_repo") else ""))
        else:
            lines.append("- 已关联目标仓库：暂无")
        lines += ["", "> 系统自动生成；组织需求下派的结论会自动沉淀为 decision 上下文。"]
        _md = "\n".join(lines)
        _ocs.upsert_context(
            org_id, "brief", "overview", "组织概览", _md,
            owner_id=str(org.get("owner_id") or ""), user_id=str(org.get("owner_id") or ""))
        try:
            from src.domains.mgmt.org_knowledge import upsert_knowledge
            upsert_knowledge(
                org_id, org.get("org_repo_key") or "", kind="summary", name="组织概览",
                description="组织仓库 / 场景 / 关联仓库自动汇总",
                content=_md, tags=["org", "overview"], applies_to="org",
                owner_id=str(org.get("owner_id") or ""),
                created_by=str(org.get("owner_id") or ""),
                source="system")
        except Exception as _ke:
            log.warning(f"refresh org overview knowledge failed org={org_id}: {_ke}")
    except Exception as e:
        log.warning(f"refresh org overview failed org={org_id}: {e}")


def _schedule_repo_inventory_sync(org_id: str) -> None:
    try:
        from src.domains.mgmt.org_repo_inventory import schedule_inventory_sync

        schedule_inventory_sync(org_id, trigger="provision",
                                delay=_inventory_sync_delay_seconds())
    except Exception as exc:
        log.warning(f"org_provision inventory sync hook failed org={org_id}: {exc}")


def _provision_worker(org_id: str) -> None:
    try:
        provision_org(org_id)
    except Exception as exc:
        log.warning(f"org_provision worker crashed org={org_id}: {exc}")
        try:
            _set_provision_fields(
                org_id,
                provision_status="failed",
                provision_error=_error_text(exc)[:1000],
            )
        except Exception:
            pass


def start_provision(org_id: str) -> None:
    threading.Thread(
        target=_provision_worker,
        args=(str(org_id),),
        name=f"org-provision-{org_id}",
        daemon=True,
    ).start()


def retry_pending_branch_provisions(limit: int = 5,
                                    min_age_seconds: int = 300) -> int:
    limit = max(1, min(int(limit or 5), 50))
    try:
        with org_db_lock:
            rows = org_db.cursor().execute(
                "SELECT id, updated_at FROM organization "
                "WHERE provision_status='branches_pending' LIMIT ?",
                (limit * 10,),
            ).fetchall()
    except Exception as exc:
        log.warning(f"retry_pending_branch_provisions query failed: {exc}")
        return 0
    now = datetime.now(timezone.utc)
    picked: list[str] = []
    for row in rows:
        org_id, ts = str(row[0] or ""), str(row[1] or "")
        if not org_id:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            dt = now
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if (now - dt).total_seconds() < min_age_seconds:
            continue
        picked.append(org_id)
        if len(picked) >= limit:
            break
    for org_id in picked:
        log.info(f"org_provision retry pending branches org={org_id}")
        start_provision(org_id)
    return len(picked)
