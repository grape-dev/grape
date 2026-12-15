
from src.kernel.config import log


def user_token(repo_key: str, user: dict | None) -> str:
    user = user or {}
    username = str(user.get("username") or "")
    user_id = str(user.get("id") or "")
    if not username and not user_id:
        return ""
    try:
        from src.api.deps import get_user_token_for_repo
        return get_user_token_for_repo(repo_key, username, user_id=user_id) or ""
    except Exception as e:  # noqa: BLE001 - 取凭据失败按「无凭据」处理
        log.warning(f"human_token: user token for {repo_key} failed: {e}")
        return ""


def bot_token(repo_key: str) -> str:
    try:
        from src.domains.mgmt.public import get_repo_token_for
        return get_repo_token_for(repo_key=repo_key) or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"human_token: bot token for {repo_key} failed: {e}")
        return ""


def refresh_user_token(user: dict | None, provider: str) -> str:
    user = user or {}
    try:
        from src.kernel.auth_sdk.provider_link import refresh_token_for
        return refresh_token_for(str(user.get("id") or ""), provider or "gitcode") or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"human_token: refresh {provider} token failed: {e}")
        return ""


_SOURCE_IDENTITY = {"rc": "repo_bot", "global": "global_bot", "user": "host_user"}


def identity_label(source: str) -> str:
    s = (source or "").strip()
    if s in ("caller", "caller_fallback"):
        return "caller"
    return _SOURCE_IDENTITY.get(s, "bot_chain")


def bot_identity_label(repo_key: str) -> str:
    try:
        from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
        _c = resolve_credential_detailed(repo_key, probe=False)
        if _c is not None and _c.ok and _c.token:
            return identity_label(_c.source)
    except Exception as e:  # noqa: BLE001
        log.debug(f"human_token: bot source label for {repo_key} unavailable: {e}")
    return "bot_chain"


def write_tokens(repo_key: str, user: dict | None) -> "list[tuple[str, str]]":
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tok, source in ((user_token(repo_key, user), "user"),
                        (bot_token(repo_key), "bot")):
        if tok and tok not in seen:
            seen.add(tok)
            out.append((tok, source))
    return out
