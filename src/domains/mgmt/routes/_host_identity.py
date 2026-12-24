
_OWNER_LAYER_SOURCES = ("user", "rc")


def resolve_owner_token(user_token: "str | None", cred_source: "str | None" = "",
                        cred_token: "str | None" = "") -> str:
    explicit = (user_token or "").strip()
    if explicit:
        return explicit
    if (cred_source or "").strip() in _OWNER_LAYER_SOURCES:
        return (cred_token or "").strip()
    return ""
