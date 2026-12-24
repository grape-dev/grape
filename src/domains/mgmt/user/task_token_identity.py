from __future__ import annotations

from src.kernel.config import log
from src.domains.mgmt.auth.dispatch_identity import DispatchMode, dispatch_identity


def provider_of(repo_key: str) -> str:
    return repo_key.split(":", 1)[0].lower() if ":" in repo_key else "gitcode"


def user_token_by_id(repo_key: str, user_id) -> str:
    provider = provider_of(repo_key)
    try:
        from src.domains.mgmt.user.db import (
            get_user_github_token_by_id, get_user_gitcode_token)

        if provider == "github":
            return get_user_github_token_by_id(user_id) or ""
        if provider == "gitcode":
            return get_user_gitcode_token(user_id) or ""
    except Exception as e:
        log.warning(f"user_token_by_id({provider}, {user_id}) failed: {e}")
    return ""


def user_identity_token(task: dict, repo_key: str) -> "tuple[str, str]":
    if not repo_key:
        return "", ""
    ident = dispatch_identity(task_user_id=(task or {}).get("user_id"),
                              account_name=(task or {}).get("account") or "")
    if ident.mode is not DispatchMode.ON or not ident.applies:
        return "", ""
    token = user_token_by_id(repo_key, ident.user_id)
    if token:
        log.info(f"get_task_token: dispatch identity user_id={ident.user_id} "
                 f"source={ident.source.value} provider={provider_of(repo_key)}")
        return token, ident.source.value
    log.info(f"get_task_token: dispatch identity user_id={ident.user_id} "
             f"source={ident.source.value} has no usable token for {repo_key}; "
             f"falling back to the repo chain")
    return "", ident.source.value
