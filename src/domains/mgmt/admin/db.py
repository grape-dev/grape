import threading

from src.kernel.session_manager import db, db_lock
from src.kernel.config import log


def _hash_password_bcrypt(password: str) -> str:
    from src.domains.mgmt.auth.password import hash_password
    return hash_password(password)


def get_admin_by_username(username: str) -> dict | None:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username, password_hash, is_super, token_version, created_at, last_login_at "
                  "FROM admin_accounts WHERE LOWER(username)=LOWER(?)", (username,))
        row = c.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "username": row[1], "password_hash": row[2],
        "is_super": row[3], "token_version": row[4],
        "created_at": row[5], "last_login_at": row[6],
    }


DEFAULT_ADMIN_PASSWORD = "admin123"


def is_default_password_hash(password_hash: str) -> bool:
    import hashlib
    return (password_hash or "") == hashlib.sha256(DEFAULT_ADMIN_PASSWORD.encode()).hexdigest()


def admin_default_password_active(username: str = "admin") -> bool:
    from src.domains.mgmt.user.db import get_meta_value
    meta = (get_meta_value("admin_pwd_initial") or "").strip()
    if meta:
        return pwd_initial_from_snapshot(meta, "")
    admin = get_admin_by_username(username)
    return pwd_initial_from_snapshot(meta, (admin or {}).get("password_hash") or "")


def pwd_initial_from_snapshot(meta: str, password_hash: str) -> bool:
    m = (meta or "").strip()
    if m == "1":
        return True
    if m:
        return False
    return is_default_password_hash(password_hash)


def mark_default_password_initial(username: str = "admin") -> None:
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("admin_pwd_initial", "1")
    log.info(f"admin default password detected for {username}; meta admin_pwd_initial=1 persisted")


def verify_admin(username: str, password: str) -> dict | None:
    from src.domains.mgmt.auth.password import verify_password, needs_upgrade
    admin = get_admin_by_username(username)
    if not admin:
        return None
    if not verify_password(password, admin["password_hash"]):
        return None
    if needs_upgrade(admin["password_hash"]):
        try:
            new_hash = _hash_password_bcrypt(password)
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE admin_accounts SET password_hash=? WHERE id=?",
                          (new_hash, admin["id"]))
                db.commit()
            log.info(f"Admin password hash upgraded to bcrypt for user: {username}")
        except Exception as e:
            log.warning(f"Admin password hash upgrade failed (login still succeeds): {e}")
    return admin


def get_admin_token_version(admin_id: int) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM admin_accounts WHERE id=?", (admin_id,))
        row = c.fetchone()
    return row[0] if row else -1


def get_admin_auth_state(admin_id: int) -> dict | None:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version, username, is_super FROM admin_accounts WHERE id=?",
                  (admin_id,))
        row = c.fetchone()
    if not row:
        return None
    return {"token_version": row[0] if row[0] is not None else 0,
            "username": row[1] or "",
            "is_super": bool(row[2])}


def verify_admin_password_by_id(admin_id: int, password: str) -> bool:
    if not password:
        return False
    from src.domains.mgmt.auth.password import verify_password
    with db_lock:
        c = db.cursor()
        c.execute("SELECT password_hash FROM admin_accounts WHERE id=?", (admin_id,))
        row = c.fetchone()
    if not row or not row[0]:
        return False
    return bool(verify_password(password, row[0]))


def increment_admin_token_version(admin_id: int) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE admin_accounts SET token_version=token_version+1 WHERE id=?", (admin_id,))
        c.execute("SELECT token_version FROM admin_accounts WHERE id=?", (admin_id,))
        new_ver = c.fetchone()[0]
        db.commit()
    return new_ver


def update_admin_password(admin_id: int, new_password: str) -> bool:
    new_hash = _hash_password_bcrypt(new_password)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE admin_accounts SET password_hash=? WHERE id=?",
                  (new_hash, admin_id))
        db.commit()
    return True


def touch_admin_login(admin_id: int):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE admin_accounts SET last_login_at=datetime('now') WHERE id=?", (admin_id,))
        db.commit()


def list_grape_users(page: int = 1, per_page: int = 20, q: str = "") -> dict:
    from src.kernel.session_manager import db, db_lock
    import time
    offset = (page - 1) * per_page
    try:
        with db_lock:
            c = db.cursor()
            where = "WHERE status != 2"
            params = []
            if q:
                where += " AND (username LIKE ? OR email LIKE ?)"
                params.extend([f"%{q}%", f"%{q}%"])
            c.execute(f"SELECT COUNT(*) FROM grape_accounts {where}", params)
            total = c.fetchone()[0]
            c.execute(
                f"SELECT id, username, email, nickname, status, token_version, "
                f"last_login_at, created_at, updated_at "
                f"FROM grape_accounts {where} "
                f"ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [per_page, offset],
            )
            rows = c.fetchall()
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"List grape users failed: {e}")
        return {"users": [], "total": 0, "page": page, "per_page": per_page}
    return {
        "users": [
            {"id": r[0], "username": r[1], "email": r[2] or "", "nickname": r[3] or "",
             "status": r[4], "token_version": r[5], "last_login_at": r[6],
             "created_at": r[7], "updated_at": r[8]}
            for r in rows
        ],
        "total": total, "page": page, "per_page": per_page,
    }


def get_grape_user_detail(user_id: str) -> dict | None:
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.auth.grape_account_db import get_user_identities, has_password
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, username, email, status, token_version, "
                "last_login_at, created_at, updated_at "
                "FROM grape_accounts WHERE id=?",
                (user_id,),
            )
            row = c.fetchone()
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Get grape user detail failed: {e}")
        return None
    if not row:
        return None
    identities = get_user_identities(user_id)
    return {
        "id": row[0], "username": row[1], "email": row[2] or "", "status": row[3],
        "token_version": row[4], "last_login_at": row[5], "created_at": row[6],
        "updated_at": row[7],
        "has_password": has_password(user_id),
        "identities": identities,
        "bindings": [i["provider"] for i in identities],
    }


def disable_grape_user(user_id: str, reason: str = "") -> bool:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET status=0, updated_at=datetime('now') "
                "WHERE id=? AND status=1",
                (user_id,),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Disable grape user failed: {e}")
        return False


def restore_grape_user(user_id: str) -> bool:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET status=1, token_version=token_version+1, "
                "updated_at=datetime('now') "
                "WHERE id=? AND status IN (0, 3)",
                (user_id,),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Restore grape user failed: {e}")
        return False


def list_signup_whitelist() -> list[dict]:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, type, value, remark, created_at "
                "FROM signup_whitelist ORDER BY created_at DESC"
            )
            rows = c.fetchall()
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"List signup whitelist failed: {e}")
        return []
    return [
        {"id": r[0], "type": r[1], "value": r[2], "remark": r[3], "created_at": r[4]}
        for r in rows
    ]


def add_signup_whitelist(wtype: str, value: str, remark: str = "") -> bool:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO signup_whitelist (type, value, remark) VALUES (?,?,?)",
                (wtype, value, remark),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Add signup whitelist failed: {e}")
        return False


def delete_signup_whitelist(item_id: int) -> bool:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM signup_whitelist WHERE id=?", (item_id,))
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Delete signup whitelist failed: {e}")
        return False



def list_login_whitelist() -> list[dict]:
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(login_whitelist)").fetchall()]
            whitelist_cols = [col for col in cols
                              if col.endswith("_username") and col != "id"]
            has_row_cols = {"provider", "username"} <= set(cols)
            select_parts = ["id"] + (["provider", "username"] if has_row_cols else []) \
                + whitelist_cols + ["remark", "created_at"]
            c.execute(
                f"SELECT {', '.join(select_parts)} FROM login_whitelist ORDER BY created_at DESC"
            )
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"List login whitelist failed: {e}")
        return []
    out = []
    for r in rows:
        item_id, remark, created_at = r[0], r[-2] or "", r[-1] or ""
        legacy_start = 1
        prov, uname = "", ""
        if has_row_cols:
            prov, uname = r[1], r[2]
            legacy_start = 3
            if prov:
                out.append({"id": item_id, "provider": prov, "username": uname or "",
                            "remark": remark, "created_at": created_at,
                            "legacy": False})
        for i, col in enumerate(whitelist_cols, start=legacy_start):
            val = r[i] or ""
            if val:
                out.append({"id": item_id, "provider": col[:-len("_username")],
                            "username": val, "remark": remark,
                            "created_at": created_at, "legacy": True})
    return out


def add_login_whitelist(provider: str, username: str, remark: str = "") -> bool:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO login_whitelist (provider, username, remark) VALUES (?, ?, ?)",
                (provider, username, remark),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Add login whitelist failed: {e}")
        return False


def delete_login_whitelist(item_id: int, provider: str = "") -> bool:
    import re as _re
    if provider and not _re.match(r'^[a-z0-9_]+$', provider):
        log.warning(f"delete_login_whitelist: invalid provider='{provider}'")
        return False
    try:
        with db_lock:
            c = db.cursor()
            if not provider:
                c.execute("DELETE FROM login_whitelist WHERE id=?", (item_id,))
                db.commit()
                return c.rowcount > 0
            c.execute(
                "DELETE FROM login_whitelist WHERE id=? AND provider=?",
                (item_id, provider),
            )
            deleted = c.rowcount
            col = f"{provider}_username"
            cleared = 0
            try:
                c.execute(
                    f"UPDATE login_whitelist SET {col}='' WHERE id=? AND {col}!=''",
                    (item_id,),
                )
                cleared = c.rowcount
            except Exception:
                cleared = 0
            db.commit()
            if deleted or cleared:
                cols = [r[1] for r in c.execute("PRAGMA table_info(login_whitelist)").fetchall()]
                wl_cols = [col for col in cols if col.endswith("_username")]
                sel = ", ".join(["provider"] + wl_cols)
                row = c.execute(
                    f"SELECT {sel} FROM login_whitelist WHERE id=?", (item_id,)
                ).fetchone()
                if row is not None:
                    prov_v = row[0] or ""
                    legacy_empty = all((v or "") == "" for v in row[1:])
                    if not prov_v and legacy_empty:
                        c.execute("DELETE FROM login_whitelist WHERE id=?", (item_id,))
                        db.commit()
                return True
            return False
    except Exception as e:
        log.warning(f"Delete login whitelist failed: {e}")
        return False


def get_login_whitelist_enabled() -> bool:
    try:
        from src.kernel.config import _is_login_whitelist_enabled
        return _is_login_whitelist_enabled()
    except Exception:
        return False


def set_login_whitelist_enabled(enabled: bool) -> bool:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("login_whitelist_enabled", "true" if enabled else "false")
        try:
            from src.kernel.config import invalidate_login_whitelist_cache
            invalidate_login_whitelist_cache()
        except Exception:
            pass
        return True
    except Exception as e:
        log.warning(f"Set login whitelist enabled failed: {e}")
        return False



def create_grape_user(username: str, email: str, password: str, nickname: str = "") -> dict | str | None:
    from src.domains.mgmt.auth.password import hash_password
    pw_hash = hash_password(password)
    email = (email or "").lower().strip() or None
    from src.kernel.id_gen import uuid7_str
    uid = uuid7_str()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_accounts (id, username, email, email_source, password_hash, nickname, status, token_version, email_verified) "
                "VALUES (?,?,?, 'user',?,?,1,0,1)",
                (uid, username, email, pw_hash, nickname),
            )
            db.commit()
            return {"id": uid, "username": username, "email": email or "", "nickname": nickname}
    except Exception as e:
        err = str(e).lower()
        if "unique" in err or "duplicate" in err or "1062" in err:
            if "email" in err:
                return "email_conflict"
            return "username_conflict"
        log.warning(f"Create grape user failed: {e}")
        return None


def update_grape_user(user_id: str, email: str = None, nickname: str = None) -> bool | str:
    fields = []
    params = []
    if email is not None:
        norm = (email or "").lower().strip() or None
        fields.append("email=?")
        params.append(norm)
    if nickname is not None:
        fields.append("nickname=?")
        params.append(nickname)
    if not fields:
        return False
    fields.append("updated_at=datetime('now')")
    params.append(user_id)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"UPDATE grape_accounts SET {','.join(fields)} WHERE id=?", params)
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        err = str(e).lower()
        if "unique" in err or "duplicate" in err or "1062" in err:
            log.warning(f"Update grape user email conflict: user_id={user_id}")
            return "conflict"
        log.warning(f"Update grape user failed: {e}")
        return False


def reset_grape_user_password(user_id: str, new_password: str) -> bool:
    from src.domains.mgmt.auth.password import hash_password
    pw_hash = hash_password(new_password)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET password_hash=?, token_version=token_version+1, updated_at=datetime('now') WHERE id=?",
                (pw_hash, user_id),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Reset grape user password failed: {e}")
        return False
