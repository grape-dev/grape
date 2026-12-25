from __future__ import annotations

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS
from src.kernel.owner_db import owner_db, owner_lock


def is_platform_admin_account(username: str = "", user_id: str = "") -> bool:
    uname = str(username or "").strip()
    uid = str(user_id or "").strip()
    if not uname and not uid:
        return False
    try:
        with owner_lock("mgmt"):
            c = owner_db("mgmt").cursor()
            if uname:
                c.execute(
                    "SELECT is_super FROM admin_accounts WHERE LOWER(username)=LOWER(?)",
                    (uname,),
                )
                row = c.fetchone()
                if row and row[0]:
                    return True
            if uid:
                c.execute(
                    "SELECT a.is_super FROM admin_accounts a "
                    "JOIN grape_accounts u ON LOWER(a.username)=LOWER(u.username) "
                    "WHERE u.id=?",
                    (uid,),
                )
                row = c.fetchone()
                return bool(row and row[0])
    except DB_ERRORS as e:
        log.warning(f"platform admin lookup failed user={uname or uid}: {type(e).__name__}: {e}")
        return False
    return False


def is_platform_admin_user(user: dict) -> bool:
    u = user if isinstance(user, dict) else {}
    if (bool(u.get("is_admin"))
            or bool(u.get("is_platform_admin"))
            or str(u.get("token_type") or "") == "admin"):
        return True
    return is_platform_admin_account(
        str(u.get("username") or ""),
        str(u.get("id") or ""),
    )
