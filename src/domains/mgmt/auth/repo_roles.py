
from src.kernel.config import log

def _split_repo_key(repo_key: str) -> tuple[str, str, str]:
    from src.kernel.repo_key import parse_repo_key
    try:
        provider, owner, name = parse_repo_key(repo_key or "")
        if owner and name:
            return provider or "gitcode", owner, name
    except Exception:
        pass
    raw = (repo_key or "").split(":", 1)[-1]
    parts = raw.split("/", 1)
    if len(parts) == 2 and parts[0] and parts[1]:
        return "gitcode", parts[0], parts[1]
    return "", "", ""

def _get_gitcode_login(user: dict) -> str:
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        for ident in get_user_identities_with_tokens(user.get("id", 0) or 0, strict=True):
            if ident.get("provider") == "gitcode":
                return ident.get("external_login", "") or ""
    except Exception as e:
        log.warning(f"repo_roles: get gitcode login failed "
                    f"(credential_unavailable: mgmt_read_failed, user={user.get('id')}): {e}")
    return ""

def _get_github_login(user: dict) -> str:
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        for ident in get_user_identities_with_tokens(user.get("id", 0) or 0, strict=True):
            if ident.get("provider") == "github":
                return ident.get("external_login", "") or ""
    except Exception as e:
        log.warning(f"repo_roles: get github login failed "
                    f"(credential_unavailable: mgmt_read_failed, user={user.get('id')}): {e}")
    return ""

def _check_gitcode_admin(token: str, owner: str, repo: str, username: str) -> bool:
    import urllib.parse
    from src.domains.mgmt.user.repo_manager import _req
    url = (f"https://gitcode.com/api/v5/repos/{owner}/"
           f"{urllib.parse.quote(repo, safe='')}/collaborators/"
           f"{urllib.parse.quote(username, safe='')}/permission")
    data = _req("GET", url, token)
    if str(data.get("role_name", "") or "").lower() == "admin":
        return True
    try:
        access_level = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        access_level = 0
    if access_level >= 50:
        return True
    if str(data.get("permission", "") or "").lower() == "admin":
        return True
    perm = data.get("permissions") or {}
    return bool(perm.get("admin")) if isinstance(perm, dict) else False

def _check_github_admin(token: str, owner: str, repo: str, username: str) -> bool:
    from src.domains.mgmt.user.repo_manager import get_github_collaborator_permission
    role = get_github_collaborator_permission(token, owner, repo, username)
    return str(role or "").lower() == "admin"

def is_repo_admin(user: dict, repo_key: str) -> bool:
    return get_repo_admin_identity(user, repo_key) is not None

def get_repo_admin_identity(user: dict, repo_key: str) -> "dict | None":
    provider, owner, repo = _split_repo_key(repo_key)
    if not owner or not repo or not user:
        return None

    username = _get_platform_login(user, provider)
    if not username:
        return None

    if username == owner:
        return {"username": username, "source": "owner"}

    try:
        from src.api.oauth_token import with_oauth_token

        def _check(token, _owner=owner, _repo=repo, _u=username, _p=provider):
            from src.domains.mgmt.vcs import create_provider
            perm = create_provider(_p).get_collaborator_permission(
                token, _owner, _repo, _u)
            return _is_admin_permission(perm)

        if with_oauth_token(user, provider, _check):
            return {"username": username, "source": "permission"}
        return None
    except Exception as e:
        log.info(f"repo_roles: admin check failed for user={user.get('id')} "
                 f"repo={repo_key} (fail-closed): {e}")
        return None

def _get_platform_login(user: dict, provider: str) -> str:
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        for ident in get_user_identities_with_tokens(user.get("id", "") or "", strict=True):
            if ident.get("provider") == provider:
                return ident.get("external_login", "") or ""
    except Exception as e:
        log.warning(f"repo_roles: get {provider} login failed "
                    f"(credential_unavailable: mgmt_read_failed, user={user.get('id')}): {e}")
    return ""

def _is_admin_permission(perm) -> bool:
    if isinstance(perm, str):
        return perm.lower() == "admin"
    if not isinstance(perm, dict):
        return False
    if str(perm.get("role_name", "") or "").lower() == "admin":
        return True
    try:
        access_level = int(perm.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        access_level = 0
    if access_level >= 50:
        return True
    if str(perm.get("permission", "") or "").lower() == "admin":
        return True
    sub = perm.get("permissions") or {}
    return bool(sub.get("admin")) if isinstance(sub, dict) else False
