from __future__ import annotations

from src.kernel.config import log
from src.kernel.repo_key import parse_repo_key


def resolve_org_repo_default_branch(org: dict, repo_key: str, *,
                                    fallback: str = "") -> str:
    repo_key = str(repo_key or "").strip()
    if not fallback:
        from src.domains.mgmt.org_context_repo import ORG_REPO_DEFAULT_BRANCH

        fallback = ORG_REPO_DEFAULT_BRANCH
    if not repo_key:
        return fallback
    try:
        provider, owner, name = parse_repo_key(repo_key)
        if not (provider and owner and name):
            return fallback
        owner_id = str((org or {}).get("owner_id") or "").strip()
        username = ""
        try:
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id

            account = get_grape_account_by_id(owner_id) or {}
            username = str(account.get("username") or "")
        except Exception as exc:
            log.warning(f"org_repo_branch: load owner account failed org={org.get('id')}: {exc}")
        if not username:
            return fallback
        from src.api.deps import get_user_token_for

        token = get_user_token_for(username, user_id=owner_id, provider=provider) or ""
        if not token:
            return fallback
        from src.domains.runtime import public as runtime_public

        info = runtime_public.VcsApiClient(provider, token, owner, name).get_repo_info() or {}
        branch = str(info.get("default_branch") or "").strip()
        if branch:
            return branch
        log.warning(
            f"org_repo_branch: default_branch empty repo={repo_key} "
            f"error={str(info.get('error') or '')[:160]}")
    except Exception as exc:
        log.warning(f"org_repo_branch: resolve failed repo={repo_key}: {exc}")
    return fallback
