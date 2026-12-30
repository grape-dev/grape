from __future__ import annotations


def user_owns_identity(username, user_id, owner_name: str = "", owner_id: str = "") -> bool:
    """Shared ownership predicate for runtime/credential owner matching.

    Username matching is case-insensitive; id matching is exact. Callers that
    must treat a populated owner_name as authoritative simply omit owner_id.
    """
    uname = str(username or "").strip().lower()
    uid = str(user_id or "").strip()
    oname = str(owner_name or "").strip().lower()
    oid = str(owner_id or "").strip()
    if uname and oname and oname == uname:
        return True
    return bool(uid and oid and oid == uid)