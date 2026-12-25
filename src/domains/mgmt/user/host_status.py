
TERMINAL = ("admin_required", "repo_moved", "repo_deleted", "credential_denied")

SPECIFIC_MISSING = ("webhook_missing", "bot_missing")

FLOW_MARKERS = ("webhook_pending", "partial")

REBUILD_HINTS = ("webhook_stale", "webhook_mismatch")

CREDENTIAL_MISSING = "credential_missing"

CREDENTIAL_EXPIRED = "credential_expired"
CREDENTIAL_DENIED_HEALTH = "credential_denied"

INDETERMINATE = ("unknown",)

KNOWN = frozenset(
    ("", CREDENTIAL_MISSING, CREDENTIAL_EXPIRED)
    + TERMINAL + SPECIFIC_MISSING + FLOW_MARKERS + REBUILD_HINTS + INDETERMINATE
)


def compose(credential_complete, raw_status: str) -> str:
    raw = str(raw_status or "")
    if raw in TERMINAL:
        return raw
    if credential_complete is None:
        return raw
    if raw in REBUILD_HINTS:
        return raw
    if not credential_complete:
        if raw in SPECIFIC_MISSING:
            return raw
        return CREDENTIAL_MISSING
    if raw in FLOW_MARKERS or raw == CREDENTIAL_MISSING:
        return ""
    return raw

def apply_credential_health(composed: str, health_val: str) -> str:
    if health_val == "expired":
        return CREDENTIAL_EXPIRED
    if health_val == "denied":
        return CREDENTIAL_DENIED_HEALTH
    return composed
