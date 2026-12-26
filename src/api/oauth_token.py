from src.kernel.config import log

REAUTH_REQUIRED_ACTION = "reauth_required"

_PROVIDER_LABELS = {"github": "GitHub", "gitcode": "GitCode",
                    "gitee": "Gitee", "gitlab": "GitLab"}


def _provider_label(provider: str) -> str:
    _p = (provider or "").strip().lower()
    return _PROVIDER_LABELS.get(_p, _p.capitalize())


def reauth_required_detail(provider: str) -> dict:
    _provider = (provider or "").strip()
    return {
        "code": 401,
        "message": f"{_provider_label(_provider)} 授权已过期，请重新登录授权",
        "action": REAUTH_REQUIRED_ACTION,
        "provider": _provider,
    }


def raise_reauth_required(provider: str):
    from fastapi import HTTPException
    raise HTTPException(status_code=401, detail=reauth_required_detail(provider))


def sanitize_upstream_error(err) -> str:
    import re
    msg = str(err or "")
    msg = re.sub(r'\s*https?://\S+', '', msg)
    msg = re.sub(r'\s{2,}', ' ', msg).strip()
    return msg[:300]


def _is_token_error(err: Exception) -> bool:
    import re
    msg = str(err)
    codes = re.findall(r'\((\d{3})\)', msg)
    for code_str in codes:
        code = int(code_str)
        if code == 401:
            return True
        if code == 403 and ("token" in msg.lower() or "forbidden" in msg.lower()):
            return True
    if "Bad credentials" in msg:
        return True
    return False


def _is_business_forbidden(err: Exception) -> bool:
    import re
    msg = str(err)
    codes = re.findall(r'\((\d{3})\)', msg)
    has_403 = any(int(c) == 403 for c in codes)
    return has_403 and not _is_token_error(err)


def with_oauth_token(user: dict, provider: str, api_call_fn, *args, **kwargs):
    from fastapi import HTTPException
    from src.domains.mgmt.user.db import refresh_oauth_token

    user_id = user["id"]
    username = user["username"]

    from src.api.deps import get_user_token_for
    token = get_user_token_for(username, user_id=user_id, provider=provider)

    if not token:
        raise_reauth_required(provider)

    try:
        return api_call_fn(token, *args, **kwargs)
    except Exception as e:
        if not _is_token_error(e):
            raise
        new_token = None
        if getattr(token, "_pat_fb_attempted", False):
            log.info(f"with_oauth_token: PAT->OAuth fallback already failed for "
                     f"user={user_id}, provider={provider}; skip duplicate refresh")
        else:
            log.info(f"with_oauth_token: token error for user={user_id}, provider={provider}, attempting refresh: {str(e)[:100]}")
            new_token = refresh_oauth_token(user_id, provider)
        if not new_token:
            raise_reauth_required(provider)

        try:
            return api_call_fn(new_token, *args, **kwargs)
        except Exception as e2:
            if _is_token_error(e2):
                try:
                    from src.domains.mgmt.user.db import mark_identity_reauth_required
                    mark_identity_reauth_required(user_id, provider, "post_refresh_401")
                except Exception as _me:
                    log.warning(f"with_oauth_token: mark reauth failed: {_me}")
                raise_reauth_required(provider)
            if _is_business_forbidden(e2):
                raise HTTPException(status_code=403, detail={
                    "code": 403,
                    "message": "无权限执行此操作"
                })
            raise
