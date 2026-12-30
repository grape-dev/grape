
_OWNER_LAYER_SOURCES = ("user", "rc")


def _strip_preserving_metadata(token):
    if token is None:
        return ""
    text = str(token)
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped == text:
        return token
    try:
        from src.api.deps import UserToken
        if isinstance(token, UserToken):
            return UserToken(
                stripped,
                credential_kind=getattr(token, "credential_kind", "") or "",
                pat_fallback=getattr(token, "pat_fallback", None),
                identifier=getattr(token, "identifier", "") or "",
                user_id=getattr(token, "user_id", "") or "",
                provider=getattr(token, "provider", "") or "",
            )
    except Exception:
        pass
    return stripped


def resolve_owner_token(user_token: "str | None", cred_source: "str | None" = "",
                        cred_token: "str | None" = ""):
    explicit = _strip_preserving_metadata(user_token)
    if explicit:
        return explicit
    if (cred_source or "").strip() in _OWNER_LAYER_SOURCES:
        return _strip_preserving_metadata(cred_token)
    return ""