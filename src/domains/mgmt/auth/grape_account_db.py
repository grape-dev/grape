
import os
import threading
import time

from src.domains.mgmt.auth.business_data import BusinessDataProbe, legacy_table_tuples
from src.kernel.config import log







_IDENTITY_DOMAIN = "mgmt"
_IDENTITY_RELATION_REMEDIATION = (
    "python3 scripts/domain_view_freshness.py --repair（owner=mgmt 补建跨域视图；"
    "存量 mgmt 库缺基表时跑迁移 202611230013）")
_degraded_identity_ops: dict[str, int] = {}
_degraded_identity_warned: set[str] = set()
_degraded_identity_lock = threading.Lock()


def _is_missing_identity_relation(exc: BaseException) -> bool:
    msg = str(exc).lower()
    if "1146" in msg or "domain 'mgmt' unavailable" in msg:
        return True
    return ("external_identities" in msg
            and ("doesn't exist" in msg or "does not exist" in msg
                 or "unknown table" in msg))


def _degrade_identity_read(op: str, exc: BaseException) -> None:
    with _degraded_identity_lock:
        count = _degraded_identity_ops.get(op, 0) + 1
        _degraded_identity_ops[op] = count
        first = op not in _degraded_identity_warned
        if first:
            _degraded_identity_warned.add(op)
    if first:
        log.warning(
            f"identity read degraded ({op}): external_identities relation unavailable "
            f"(count={count}): {exc}; remediation: {_IDENTITY_RELATION_REMEDIATION}")
    else:
        log.debug(f"identity read degraded ({op}): still unavailable (count={count}): {exc}")


class _OwnedCursor:

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _MgmtDbProxy:

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.current_domain() == "mgmt":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("mgmt"):
            _conn = db_registry.new_connection("mgmt")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "mgmt":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("mgmt"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "mgmt":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
        if db_registry.uses_own_dsn("mgmt"):
            try:
                db_registry.domain_db("mgmt").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_mg_db = _MgmtDbProxy()

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.auth.password import hash_password, verify_password, needs_upgrade

def _safe_decrypt(encrypted: str) -> str:
    from src.domains.mgmt.auth.credential_crypto import decrypt
    try:
        return decrypt(encrypted)
    except (ValueError, RuntimeError) as e:
        log.warning(f"Safe decrypt failed: {e}")
        return ""

def _sync_um_platform_col(grape_user_id: str, provider: str, external_login: str):
    return None


def _classify_grape_account_conflict(err_str: str) -> "str | None":
    err = (err_str or "").lower()
    if "uq_active_email" in err or "active_email" in err:
        return "email_conflict"
    if "uq_grape_accounts_username_lower" in err or "username_lower" in err:
        return "username_conflict"
    if "unique" in err or "duplicate" in err or "1062" in err:
        if "email" in err:
            return "email_conflict"
        if "username" in err:
            return "username_conflict"
    return None


def create_grape_account(
    username: str,
    email: str,
    password: str,
    nickname: str = "",
    avatar_url: str = "",
    email_verified: bool = True,
) -> "dict | str | None":
    email = (email or "").lower().strip() or None
    pw_hash = hash_password(password)
    uid = uuid7_str()                   
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "INSERT INTO grape_accounts "
                "(id, username, email, email_source, password_hash, nickname, avatar_url, status, token_version, email_verified) "
                "VALUES (?,?,?, 'user',?,?,?,1,0,?)",
                (uid, username, email, pw_hash, nickname, avatar_url, 1 if email_verified else 0),
            )
            _mg_db.commit()
            log.info(f"Grape account created: {username} (id={uid})")
            return {"id": uid, "username": username, "email": email or ""}
    except Exception as e:
        conflict = _classify_grape_account_conflict(str(e))
        if conflict:
            log.warning(f"Create grape account conflict ({conflict}): {username} / {email}")
            return conflict
        log.warning(f"Create grape account failed: {e}")
        return None

def create_grape_account_oauth(
    username: str,
    email: str = "",
    nickname: str = "",
    avatar_url: str = "",
    email_verified: bool = False,
    provider: str = "",
) -> "dict | str | None":
    raw_email = (email or "").lower().strip() or None
    
    
    from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy

    email_stored, is_placeholder = ProviderEmailPolicy.for_storage(raw_email)
    uid = uuid7_str()                   
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "INSERT INTO grape_accounts "
                "(id, username, email, email_source, password_hash, nickname, avatar_url, "
                "status, token_version, email_verified, email_is_placeholder, created_by_oauth) "
                "VALUES (?,?,?,?, '',?,?,1,0,?,?,1)",
                (uid, username, email_stored, provider, nickname, avatar_url,
                 1 if email_verified else 0, is_placeholder),
            )
            _mg_db.commit()
            log.info(f"Grape account created (OAuth): {username} (id={uid}, placeholder={is_placeholder})")
            return {"id": uid, "username": username, "email": email_stored or ""}
    except Exception as e:
        err_str = str(e).lower()
        conflict = _classify_grape_account_conflict(err_str)
        if conflict == "username_conflict":
            log.warning(f"Create grape account (OAuth) username conflict: {username}")
            return "username_conflict"
        if conflict == "email_conflict":
            log.warning(f"Create grape account (OAuth) email conflict: {email_stored}")
            return "email_conflict"
        log.warning(f"Create grape account (OAuth) failed: {e}")
        return None

def release_failed_signup_account(user_id: str) -> bool:
    import time as _time

    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT username FROM grape_accounts WHERE id=? AND status=1", (user_id,))
            row = c.fetchone()
            if not row:
                _mg_db.commit()
                return False
            suffix = "_void_" + str(user_id)[:8]
            void_name = (f"{row[0] or 'user'}{suffix}")[:64]
            c.execute(
                "UPDATE grape_accounts SET status=3, email=NULL, email_is_placeholder=1, "
                "username=?, updated_at=? WHERE id=? AND status=1",
                (void_name, now, user_id),
            )
            if c.rowcount <= 0:
                _mg_db.commit()
                return False
            c.execute(
                "UPDATE external_identities SET status=0, access_token='', "
                "refresh_token='', token_expires_at='', updated_at=? "
                "WHERE grape_user_id=? AND status IN (1,4)",
                (now, user_id),
            )
            _mg_db.commit()
            log.info(f"failed signup rolled back: id={user_id} username→{void_name} (email released)")
            return True
    except Exception as e:
        log.warning(f"release_failed_signup_account failed: {e}")
        return False

_ACCOUNT_COLUMNS = (
    "id, username, email, password_hash, nickname, avatar_url, "
    "status, token_version, created_at, updated_at, last_login_at, email_verified, email_source, "
    "email_is_placeholder, created_by_oauth"
)
_ACCOUNT_SELECT = f"SELECT {_ACCOUNT_COLUMNS} FROM grape_accounts "


def _fetch_account_locked(sql_tail: str, params: tuple, *,
                          label: str, strict: bool = False) -> "dict | None":
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(_ACCOUNT_SELECT + sql_tail, params)
            row = c.fetchone()
    except Exception as e:
        log.warning(f"Get grape account{label} failed: {e}")
        if strict:
            raise
        return None
    if not row:
        return None
    return _row_to_account(row)


def _fetch_account_read(sql_tail: str, params: tuple, *,
                        label: str, strict: bool = False) -> "dict | None":
    try:
        from src.kernel.bulk_read import reader as _reader
        with _reader("mgmt") as c:
            c.execute(_ACCOUNT_SELECT + sql_tail, params)
            row = c.fetchone()
    except Exception as e:
        log.warning(f"Get grape account{label} failed: {e}")
        if strict:
            raise
        return None
    if not row:
        return None
    return _row_to_account(row)


def get_grape_account_by_id(user_id: str) -> "dict | None":
    return _fetch_account_locked("WHERE id=?", (user_id,), label="")


def get_grape_account_by_id_read(user_id: str) -> "dict | None":
    return _fetch_account_read("WHERE id=?", (user_id,), label=" (read)")

def get_grape_account_by_username(username: str, strict: bool = False) -> "dict | None":
    return _fetch_account_locked(
        "WHERE LOWER(username)=LOWER(?)", (username,),
        label=" by username", strict=strict)

def get_grape_account_by_username_read(username: str, strict: bool = False) -> "dict | None":
    return _fetch_account_read(
        "WHERE LOWER(username)=LOWER(?)", (username,),
        label=" (read)", strict=strict)


def get_grape_account_by_email(email: str) -> "dict | None":
    email = email.lower().strip()
    
    
    return _fetch_account_locked(
        "WHERE email=? "
        "ORDER BY CASE WHEN status IN (1, 3) THEN 0 ELSE 1 END, updated_at DESC",
        (email,), label=" by email")

def get_grape_account_by_identifier(identifier: str) -> "dict | None":
    if "@" in identifier:
        return get_grape_account_by_email(identifier)
    return get_grape_account_by_username(identifier)

def _row_to_account(row) -> dict:
    return {
        "id": row[0], "username": row[1], "email": row[2] or "",
        "password_hash": row[3], "nickname": row[4], "avatar_url": row[5],
        "status": row[6], "token_version": row[7],
        "created_at": row[8], "updated_at": row[9],
        "last_login_at": row[10] if len(row) > 10 else None,
        "email_verified": row[11] if len(row) > 11 else 0,
        "email_source": row[12] if len(row) > 12 else None,
        "email_is_placeholder": row[13] if len(row) > 13 else 0,
        "created_by_oauth": row[14] if len(row) > 14 else 0,
    }

def verify_grape_account(identifier: str, password: str) -> "dict | None":
    account = get_grape_account_by_identifier(identifier)
    if not account:
        return None
    if not verify_password(password, account["password_hash"]):
        return None
    
    if needs_upgrade(account["password_hash"]):
        _upgrade_password_hash(account["id"], password)
    return account

def _upgrade_password_hash(user_id: str, plain: str) -> None:
    new_hash = hash_password(plain)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE grape_accounts SET password_hash=? WHERE id=?",
                (new_hash, user_id),
            )
            _mg_db.commit()
        log.info(f"Password hash upgraded for user {user_id}")
    except Exception as e:
        log.warning(f"Upgrade password hash failed: {e}")

def update_password(user_id: str, new_password: str) -> bool:
    new_hash = hash_password(new_password)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE grape_accounts SET password_hash=? WHERE id=?",
                (new_hash, user_id),
            )
            _mg_db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Update password failed: {e}")
        return False

def set_password(user_id: str, new_password: str) -> bool:
    return update_password(user_id, new_password)

def update_email(user_id: str, new_email: str) -> bool | str:
    new_email = (new_email or "").lower().strip() or None
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    if new_email:
        sql = (
            "UPDATE grape_accounts SET email=?, email_source='user', "
            "email_is_placeholder=0, email_verified=1, updated_at=? WHERE id=?"
        )
        params = (new_email, now, user_id)
    else:
        sql = (
            "UPDATE grape_accounts SET email=NULL, email_source=NULL, "
            "email_is_placeholder=1, email_verified=0, updated_at=? WHERE id=?"
        )
        params = (now, user_id)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(sql, params)
            _mg_db.commit()
            return c.rowcount > 0
    except Exception as e:
        
        err_msg = str(e).lower()
        if "unique" in err_msg or "duplicate" in err_msg or "1062" in err_msg:
            log.warning(f"Update email conflict (already taken): user_id={user_id}")
            return "conflict"
        log.warning(f"Update email failed: {e}")
        return False

def update_last_login_at(user_id: str) -> None:
    
    import time as _time
    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE grape_accounts SET last_login_at=? WHERE id=?",
                (now, user_id),
            )
            _mg_db.commit()
    except Exception as e:
        log.warning(f"Update last_login_at failed: {e}")

def update_profile(user_id: str, nickname: "str | None" = None, avatar_url: "str | None" = None,
                   nickname_override: "int | None" = None) -> bool:
    updates = []
    params = []
    if nickname is not None:
        updates.append("nickname=?")
        params.append(nickname)
        if nickname_override is None:
            nickname_override = 1 if nickname.strip() else 0
    if nickname_override is not None:
        updates.append("nickname_override=?")
        params.append(int(nickname_override))
    if avatar_url is not None:
        updates.append("avatar_url=?")
        params.append(avatar_url)
    if not updates:
        return True
    params.append(user_id)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                f"UPDATE grape_accounts SET {', '.join(updates)} WHERE id=?",
                params,
            )
            _mg_db.commit()
            
            
            
            return True
    except Exception as e:
        log.warning(f"Update profile failed: {e}")
        return False

def get_token_version(user_id: str) -> int:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT token_version FROM grape_accounts WHERE id=?",
                (user_id,),
            )
            row = c.fetchone()
        if not row:
            return -1
        return row[0] if row[0] is not None else 0
    except Exception:
        return -1

def increment_token_version(user_id: str) -> None:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE grape_accounts SET token_version=token_version+1 WHERE id=?",
                (user_id,),
            )
            _mg_db.commit()
    except Exception as e:
        log.warning(f"Increment token version failed: {e}")

def get_status_and_token_version(user_id: str) -> "tuple[int, int, str] | None":
    try:
        from src.kernel.bulk_read import reader as _reader
        with _reader("mgmt") as c:
            c.execute(
                "SELECT status, token_version, username FROM grape_accounts WHERE id=?",
                (user_id,),
            )
            row = c.fetchone()
        if not row:
            return None
        return (row[0], row[1] if row[1] is not None else 0, row[2] or "")
    except Exception:
        return None

def is_placeholder_email(email: str, email_source: str = "") -> bool:
    from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy

    return ProviderEmailPolicy.is_private(email)

def is_email_registered(email: str) -> bool:
    email = email.lower().strip()
    if is_placeholder_email(email):
        return False
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT 1 FROM grape_accounts WHERE email=? AND email != '' "
                "AND status IN (0, 1, 3) LIMIT 1",
                (email,),
            )
            return c.fetchone() is not None
    except Exception:
        return False

def is_username_taken(username: str) -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                
                "SELECT 1 FROM grape_accounts WHERE LOWER(username)=LOWER(?) LIMIT 1",
                (username,),
            )
            return c.fetchone() is not None
    except Exception:
        return False

def soft_delete_account(user_id: str) -> bool:
    
    import time as _time
    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE grape_accounts SET status=3, updated_at=? "
                "WHERE id=? AND status=1",
                (now, user_id),
            )
            if c.rowcount <= 0:
                _mg_db.commit()
                return False
            
            
            
            from src.domains.mgmt.auth.identity_lifecycle import IdentityLifecycleService

            IdentityLifecycleService().release_on_deactivation(c, user_id, now)
            _mg_db.commit()
            return True
    except Exception as e:
        log.warning(f"Soft delete account failed: {e}")
        return False







def get_external_identity(provider: str, external_id: str,
                          statuses: "tuple[int, ...]" = (1,)) -> "dict | None":
    return _identity_lifecycle.get(provider, external_id, statuses=statuses)


def get_external_identity_any_status(provider: str, external_id: str) -> "dict | None":
    return _identity_lifecycle.get_any_status(provider, external_id)


def find_identity_by_tombstone(provider: str, external_id: str) -> "dict | None":
    return _identity_lifecycle.find_tombstone(provider, external_id)


def get_user_identities(grape_user_id: str, strict: bool = False) -> list[dict]:
    try:
        
        
        with _uow(_IDENTITY_DOMAIN) as session:
            ds = _iar.list_by_user_statuses(session, grape_user_id, statuses=(1, 4))
        return [{"provider": d.provider, "external_login": d.external_login,
                 "external_name": d.external_name, "external_avatar": d.external_avatar,
                 "created_at": d.created_at, "status": d.status,
                 
                 
                 
                 "has_oauth_token": bool(getattr(d, "access_token", ""))} for d in ds]
    except Exception as e:
        if _is_missing_identity_relation(e):
            _degrade_identity_read("get_user_identities", e)
        else:
            from src.kernel.db_errors import missing_schema
            log.warning(f"Get user identities failed: domain={_IDENTITY_DOMAIN} "
                        f"db={_mgmt_target_db_name()} missing_schema={missing_schema(e)} "
                        f"user={grape_user_id}: {e}")
        if strict:
            raise
        return []

def list_platform_links(grape_user_id: str, strict: bool = False, read_only: bool = False) -> list[dict]:
    out: list[dict] = []
    seen: set = set()
    _degraded: list = []   
    
    
    
    _tokens: dict = {}
    _token_errors: dict = {}
    try:
        
        
        
        
        for _t in get_user_identities_with_tokens(grape_user_id, errors=_token_errors,
                                                 strict=strict):
            _tokens[str(_t.get("provider") or "")] = _t
    except Exception as e:
        log.warning(f"list_platform_links: token scan failed: {e}")
        _degraded.append("token_scan")
    try:
        
        
        for ident in get_user_identities(grape_user_id, strict=strict):
            provider = str(ident.get("provider") or "")
            if not provider:
                continue
            item = dict(ident)
            item["source"] = "identity"
            item["has_pat_token"] = False
            _tok = _tokens.get(provider) or {}
            item["token_usable"] = bool(str(_tok.get("access_token") or "").strip()
                                        or str(_tok.get("refresh_token") or "").strip())
            if not item["token_usable"] and _token_errors.get(provider):
                
                item["credential_error"] = _token_errors[provider]
            out.append(item)
            seen.add(provider)
    except Exception as e:
        log.warning(f"list_platform_links: identity scan failed: {e}")
        _degraded.append("identity_scan")

    try:
        from src.domains.mgmt.user.db import get_credentials
        
        
        for cred in get_credentials(grape_user_id, include_unreadable=True, read_only=read_only):
            provider = str(cred.get("provider") or "")
            kind = str(cred.get("kind") or "")
            if kind:
                
                if kind != "pat":
                    continue
                platform = provider
            elif provider.endswith("_pat"):
                
                platform = provider[:-len("_pat")]
            else:
                continue
            cfg = cred.get("config") or {}
            token = str(cfg.get("token") or "").strip() if isinstance(cfg, dict) else ""
            _cred_err = str(cred.get("credential_error") or "")
            _cred_err_detail = str(cred.get("credential_error_detail") or "")
            if platform in seen:
                if token:
                    for item in out:
                        if item.get("provider") == platform:
                            item["has_pat_token"] = True
                            item["token_usable"] = True
                            item.pop("credential_error", None)
                            item.pop("credential_error_detail", None)
                            if not item.get("external_login"):
                                item["external_login"] = str(cfg.get("login") or "")
                elif _cred_err:
                    for item in out:
                        if item.get("provider") == platform:
                            item["credential_error"] = _cred_err
                            item["credential_error_detail"] = _cred_err_detail
                continue
            if not token and not _cred_err:
                continue
            out.append({
                "provider": platform,
                "external_id": "",
                "external_login": str(cfg.get("login") or "") if isinstance(cfg, dict) else "",
                "external_name": "",
                "external_avatar": "",
                "created_at": "",
                
                
                "status": 1,
                "has_oauth_token": False,
                "source": "pat",
                "has_pat_token": bool(token),
                "token_usable": bool(token),
                **({"credential_error": _cred_err,
                    "credential_error_detail": _cred_err_detail} if _cred_err else {}),
            })
            seen.add(platform)
    except Exception as e:
        log.warning(f"list_platform_links: credential scan failed: {e}")
        _degraded.append("credential_scan")
    if strict and _degraded:
        raise RuntimeError(f"list_platform_links degraded: {','.join(_degraded)}")
    return out


def get_user_identities_with_tokens(grape_user_id: str, errors: "dict | None" = None,
                                    strict: bool = False) -> list[dict]:
    try:
        
        
        with _uow(_IDENTITY_DOMAIN) as session:
            ds = _iar.list_by_user_statuses(session, grape_user_id, statuses=(1, 4))
        out = []
        for d in ds:
            item = {"provider": d.provider, "external_login": d.external_login,
                    "external_name": d.external_name, "external_avatar": d.external_avatar,
                    "access_token": "", "refresh_token": "",
                    "created_at": d.created_at, "status": d.status}
            for _field in ("access_token", "refresh_token"):
                _raw = getattr(d, _field, "") or ""
                if not _raw:
                    continue
                
                item[_field] = _safe_decrypt(_raw)
                if not item[_field]:
                    item.setdefault("credential_error", "decrypt_failed")
            if item.get("credential_error") and errors is not None:
                errors[str(d.provider)] = item["credential_error"]
            out.append(item)
        return out
    except Exception as e:
        if _is_missing_identity_relation(e):
            _degrade_identity_read("get_user_identities_with_tokens", e)
        else:
            from src.kernel.db_errors import missing_schema
            log.warning(f"Get user identities with tokens failed: domain={_IDENTITY_DOMAIN} "
                        f"db={_mgmt_target_db_name()} missing_schema={missing_schema(e)} "
                        f"user={grape_user_id}: {e}")
        if strict:
            raise
        return []

def _has_refresh_token(user_id: str, provider: str) -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT refresh_token FROM external_identities "
                "WHERE grape_user_id=? AND provider=? AND status IN (1, 4) LIMIT 1",
                (user_id, provider),
            )
            row = c.fetchone()
    except Exception as e:
        log.warning(f"_has_refresh_token: query failed: {e}")
        return False
    if not row:
        return False
    rt = _safe_decrypt(row[0] or "")
    return bool(rt)

def create_external_identity(
    grape_user_id: str,
    provider: str,
    external_id: str,
    external_login: str = "",
    external_name: str = "",
    external_avatar: str = "",
    access_token: str = "",
    refresh_token: str = "",
    expires_in: int = 0,
) -> bool:
    return _identity_lifecycle.bind(
        grape_user_id=grape_user_id, provider=provider, external_id=external_id,
        external_login=external_login, external_name=external_name,
        external_avatar=external_avatar, access_token=access_token,
        refresh_token=refresh_token, expires_in=expires_in)


def delete_external_identity(grape_user_id: str, provider: str,
                             require_keep_one: bool = True) -> bool:
    return _identity_lifecycle.unbind(
        grape_user_id, provider, require_keep_one=require_keep_one,
        user_has_password=has_password(grape_user_id))

def is_placeholder_account_mergeable(grape_user_id: str) -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT email_is_placeholder, created_by_oauth, password_hash, status "
                "FROM grape_accounts WHERE id=?",
                (grape_user_id,),
            )
            row = c.fetchone()
            if not row:
                return False
            if not (row[0] and row[1]):
                return False
            if row[2]:
                return False
            if row[3] != 1:
                return False
            c.execute(
                "SELECT COUNT(*) FROM external_identities "
                "WHERE grape_user_id=? AND status=1",
                (grape_user_id,),
            )
            ident_count = c.fetchone()[0]
            if ident_count != 1:
                return False
            
            return not _has_business_data(grape_user_id, c)
    except Exception as e:
        log.warning(f"is_placeholder_account_mergeable failed: {e}")
        return False




_BUSINESS_TABLES = legacy_table_tuples()


def _has_business_data(grape_user_id, cursor=None) -> bool:
    return BusinessDataProbe(cursor=cursor).has_business_data(grape_user_id)


_TRANSFER_CONFLICT_KEYS = {
    "user_repos": ("repo_key",),
    "user_credentials": ("provider", "kind"),
    "scene_likes": ("scene_id",),
    "skill_likes": ("skill_id",),
}


def _transfer_error_code(exc: BaseException) -> str:
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int):
        return str(args[0])
    return ""


def transfer_business_data(from_user_id: str, to_user_id: str, cursor=None) -> bool:
    c = cursor or _mg_db.cursor()
    for table, col, _ in _BUSINESS_TABLES:
        sql = ""
        try:
            if table == "user_repos":
                sql = (
                    f"UPDATE {table} SET {col}=? "
                    f"WHERE {col}=? AND repo_key NOT IN "
                    f"(SELECT repo_key FROM (SELECT repo_key FROM {table} WHERE {col}=?) t)"
                )
                c.execute(sql, (to_user_id, from_user_id, to_user_id))
                sql = (
                    f"DELETE FROM {table} WHERE {col}=? AND repo_key IN "
                    f"(SELECT repo_key FROM (SELECT repo_key FROM {table} WHERE {col}=?) t)"
                )
                c.execute(sql, (from_user_id, to_user_id))
                continue
            keys = _TRANSFER_CONFLICT_KEYS.get(table)
            if keys:
                cols = ", ".join(keys)
                sub = f"SELECT {cols} FROM (SELECT {cols} FROM {table} WHERE {col}=?) t"
                sql = f"DELETE FROM {table} WHERE {col}=? AND ({cols}) IN ({sub})"
                c.execute(sql, (from_user_id, to_user_id))
            sql = f"UPDATE {table} SET {col}=? WHERE {col}=?"
            c.execute(sql, (to_user_id, from_user_id))
        except Exception as e:
            log.warning(
                f"transfer_business_data: table {table} failed "
                f"code={_transfer_error_code(e)} sql={sql}: {e}")
            return False

    try:
        from src.kernel.provider import get_runtime_service
        get_runtime_service().transfer_user_business_data(from_user_id, to_user_id)
    except Exception as e:
        log.warning(
            f"transfer_business_data: runtime business rows transfer failed "
            f"code={_transfer_error_code(e)}: {e}")
        return False
    return True

def transfer_external_identity_in_tx(cursor, new_user_id: str, provider: str,
                                      external_id: str, external_login: str = "",
                                      external_name: str = "", external_avatar: str = "",
                                      access_token: str = "", refresh_token: str = "",
                                      expires_in: int = 0,
                                      original_user_id: str = "") -> bool:
    from src.domains.mgmt.auth.credential_crypto import encrypt
    import time as _time
    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    _has_token = bool(str(access_token or "").strip())
    _status = 1 if _has_token else 4
    _expires = ""
    if _has_token and expires_in:
        try:
            _expires = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime(_time.time() + int(expires_in)))
        except Exception:
            _expires = ""
    try:
        c = cursor
        
        
        
        if original_user_id:
            c.execute(
                "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
                "unbound_at=? WHERE grape_user_id=? AND provider=? AND status IN (1, 4)",
                (now, original_user_id, provider),
            )
        
        
        c.execute(
            "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
            "unbound_at=? WHERE grape_user_id=? AND provider=? AND status IN (1, 4)",
            (now, new_user_id, provider),
        )
        
        c.execute(
            "DELETE FROM external_identities WHERE provider=? AND external_id=? AND status IN (0, 4)",
            (provider, external_id),
        )
        
        c.execute(
            "DELETE FROM external_identities WHERE grape_user_id=? AND provider=? AND status IN (0, 4)",
            (new_user_id, provider),
        )
        
        c.execute(
            "INSERT INTO external_identities "
            "(id, grape_user_id, provider, external_id, external_login, "
            "external_name, external_avatar, access_token, refresh_token, "
            "token_expires_at, status) "
            "VALUES (?, ?,?,?,?,?,?,?,?,?,?)",
            (uuid7_str(), new_user_id, provider, external_id, external_login,
             external_name, external_avatar,
             encrypt(access_token) if _has_token else "",
             encrypt(refresh_token) if refresh_token else "",
             _expires, _status),
        )
        return True
    except Exception as e:
        log.warning(f"transfer_external_identity_in_tx failed: {e}")
        return False

def merge_placeholder_account(placeholder_user_id: str, target_user_id: str,
                               provider: str, external_id: str) -> bool:
    import warnings
    warnings.warn(
        "merge_placeholder_account is deprecated, use unbind_placeholder_binding + "
        "restore_binding_in_tx + mark_account_merged instead",
        DeprecationWarning,
        stacklevel=2,
    )
    import time as _t
    now = _t.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
                "unbound_at=? WHERE grape_user_id=? AND provider=? AND status=1",
                (now, placeholder_user_id, provider),
            )
            
            
            c.execute(
                "UPDATE grape_accounts SET status=4, username=?, "
                "email=NULL, email_source=NULL, email_is_placeholder=0, "
                "updated_at=? WHERE id=?",
                (f"merged_{placeholder_user_id}", now, placeholder_user_id),
            )
            _mg_db.commit()
            log.info(f"Placeholder account {placeholder_user_id} merged to {target_user_id} "
                     f"(provider={provider}, external_id={external_id})")
            return True
    except Exception as e:
        log.warning(f"merge_placeholder_account failed: {e}")
        return False

def unbind_placeholder_binding(cursor, placeholder_user_id: str, provider: str) -> bool:
    import time as _t
    now = _t.strftime("%Y-%m-%d %H:%M:%S")
    try:
        cursor.execute(
            "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
            "unbound_at=? WHERE grape_user_id=? AND provider=? AND status=1",
            (now, placeholder_user_id, provider),
        )
        return True
    except Exception as e:
        log.warning(f"unbind_placeholder_binding failed: {e}")
        return False

def restore_binding_in_tx(
    cursor, old_user_id: str, new_user_id: str, provider: str, external_id: str,
    external_login: str = "", external_name: str = "", external_avatar: str = "",
    access_token: str = "", refresh_token: str = "",
    expires_in: int = 0,
) -> bool:
    from src.domains.mgmt.auth.credential_crypto import encrypt
    import time as _t
    now = _t.strftime("%Y-%m-%d %H:%M:%S")
    _expires_at_str = ""
    if expires_in:
        _expires_at_str = _t.strftime("%Y-%m-%d %H:%M:%S",
                                       _t.gmtime(_t.time() + expires_in))
    try:
        c = cursor
        
        c.execute(
            "UPDATE external_identities SET "
            "grape_user_id=?, status=1, external_id=?, external_login=?, "
            "external_name=?, external_avatar=?, access_token=?, refresh_token=?, "
            "token_expires_at=?, unbound_at=NULL, updated_at=? "
            "WHERE grape_user_id=? AND provider=? AND status=0",
            (new_user_id, external_id, external_login, external_name,
             external_avatar, encrypt(access_token), encrypt(refresh_token),
             _expires_at_str, now, old_user_id, provider),
        )
        if c.rowcount > 0:
            return True
        
        c.execute(
            "DELETE FROM external_identities WHERE grape_user_id=? AND provider=? AND status=0",
            (new_user_id, provider),
        )
        c.execute(
            "INSERT INTO external_identities "
            "(id, grape_user_id, provider, external_id, external_login, "
            "external_name, external_avatar, access_token, refresh_token, token_expires_at) "
            "VALUES (?, ?,?,?,?,?,?,?,?,?)",
            (uuid7_str(), new_user_id, provider, external_id, external_login,
             external_name, external_avatar,
             encrypt(access_token), encrypt(refresh_token), _expires_at_str),
        )
        return True
    except Exception as e:
        log.warning(f"restore_binding_in_tx failed: {e}")
        return False

def mark_account_merged(cursor, placeholder_user_id: str) -> bool:
    import time as _t
    now = _t.strftime("%Y-%m-%d %H:%M:%S")
    try:
        cursor.execute(
            "UPDATE grape_accounts SET status=4, username=?, "
            "email=NULL, email_source=NULL, email_is_placeholder=0, "
            "updated_at=? WHERE id=?",
            (f"merged_{placeholder_user_id}", now, placeholder_user_id),
        )
        return True
    except Exception as e:
        log.warning(f"mark_account_merged failed: {e}")
        return False

def clear_placeholder_email(user_id: str, provider: str) -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT email, email_source, email_is_placeholder FROM grape_accounts WHERE id=?",
                (user_id,),
            )
            row = c.fetchone()
            if not row:
                return True
            email, email_source, is_placeholder = row
            
            if email and is_placeholder and email_source == provider:
                import time as _t
                
                now = _t.strftime("%Y-%m-%d %H:%M:%S", _t.gmtime())
                c.execute(
                    "UPDATE grape_accounts SET email=NULL, email_source=NULL, "
                    
                    
                    
                    "email_is_placeholder=1, email_verified=0, updated_at=? WHERE id=?",
                    (now, user_id),
                )
                _mg_db.commit()
                log.info(f"Cleared placeholder email for user={user_id}, provider={provider}")
            return True
    except Exception as e:
        log.warning(f"clear_placeholder_email failed: {e}")
        return False

def count_user_identities(grape_user_id: str, statuses: tuple = (1,)) -> int:
    try:
        wanted = tuple(int(s) for s in (statuses or (1,)))
        ph = ",".join("?" for _ in wanted)
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                f"SELECT COUNT(*) FROM external_identities WHERE grape_user_id=? "
                f"AND status IN ({ph})",
                (grape_user_id, *wanted),
            )
            return c.fetchone()[0]
    except Exception:
        return 0

def has_password(grape_user_id: str) -> bool:
    try:
        from src.kernel.bulk_read import reader as _reader
        with _reader("mgmt") as c:
            c.execute(
                "SELECT password_hash FROM grape_accounts WHERE id=?",
                (grape_user_id,),
            )
            row = c.fetchone()
        if not row:
            return False
        return bool(row[0])
    except Exception:
        return False

def update_external_identity_tokens(
    grape_user_id: str,
    provider: str,
    access_token: str = "",
    refresh_token: str = "",
    expires_in: int = 0,
    external_name: str = "",
    external_avatar: str = "",
) -> bool:
    return _identity_lifecycle.update_tokens(
        grape_user_id, provider, access_token=access_token,
        refresh_token=refresh_token, expires_in=expires_in,
        external_name=external_name, external_avatar=external_avatar)


def sync_external_login_on_rename(
    grape_user_id: str,
    provider: str,
    new_external_login: str,
    old_external_login: str = "",
) -> bool:
    new_login = (new_external_login or "").strip()
    old_login = (old_external_login or "").strip()
    if not new_login or new_login == old_login:
        return False

    
    
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE external_identities SET external_login=?, updated_at=datetime('now') "
                "WHERE grape_user_id=? AND provider=? AND status IN (1, 4)",
                (new_login, grape_user_id, provider),
            )
            _mg_db.commit()
    except Exception as e:
        log.warning(f"Sync external_login failed for user {grape_user_id} provider {provider}: {e}")
        return False

    
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE grape_accounts SET username=?, updated_at=datetime('now') WHERE id=?",
                (new_login, grape_user_id),
            )
            _mg_db.commit()
    except Exception as e:
        log.warning(f"Sync username failed for user {grape_user_id} (UNIQUE conflict? keep old username): {e}")

    
    _sync_um_platform_col(grape_user_id, provider, new_login)

    
    
    
    
    try:
        import re as _re
        if _re.match(r'^[a-z0-9_]+$', provider or ""):
            with db_lock:
                c = _mg_db.cursor()
                
                c.execute(
                    "UPDATE login_whitelist SET username=? "
                    "WHERE provider=? AND username=? AND username!=''",
                    (new_login, provider, old_login),
                )
                col = f"{provider}_username"
                try:
                    c.execute(
                        f"UPDATE login_whitelist SET {col}=? WHERE {col}=?",
                        (new_login, old_login),
                    )
                except Exception:
                    pass  
                _mg_db.commit()
    except Exception as e:
        log.warning(f"Sync login_whitelist failed for user {grape_user_id} provider {provider}: {e}")

    
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("login_rename", user_id=grape_user_id,
                  detail={"provider": provider, "old_login": old_login, "new_login": new_login})
    except Exception as e:
        log.warning(f"Sync audit login_rename failed for user {grape_user_id}: {e}")

    log.info(f"OAuth login name synced: user {grape_user_id} {provider} {old_login} -> {new_login}")
    return True


def sync_nickname_on_login(grape_user_id: str, provider: str, external_name: str) -> bool:
    new_name = (external_name or "").strip()
    if not new_name:
        return False
    try:
        
        
        
        
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT nickname FROM grape_accounts WHERE id=? AND nickname_override=0",
                (grape_user_id,),
            )
            row = c.fetchone()
            if not row:
                return False
            old_name = row[0] or ""
            if new_name == old_name:
                return False
            c.execute(
                "UPDATE grape_accounts SET nickname=?, updated_at=datetime('now') "
                "WHERE id=? AND nickname_override=0",
                (new_name, grape_user_id),
            )
            changed = c.rowcount
            _mg_db.commit()
        if not changed:
            return False
    except Exception as e:
        log.warning(f"Sync nickname failed for user {grape_user_id} provider {provider}: {e}")
        return False

    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("nickname_sync", user_id=grape_user_id,
                  detail={"provider": provider, "old": old_name, "new": new_name})
    except Exception as e:
        log.warning(f"Sync audit nickname_sync failed for user {grape_user_id}: {e}")

    log.info(f"OAuth login nickname synced: user {grape_user_id} {provider} {old_name!r} -> {new_name!r}")
    return True


def mark_identity_expired(grape_user_id: str, provider: str) -> bool:
    return _identity_lifecycle.mark_expired(grape_user_id, provider)


def is_identity_expired(grape_user_id: str, provider: str) -> bool:
    return _identity_lifecycle.is_expired(grape_user_id, provider)


def get_unbound_identity(provider: str, external_id: str) -> "dict | None":
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT grape_user_id, external_login, external_name, external_avatar, unbound_at "
                "FROM external_identities WHERE provider=? AND external_id=? AND status=0",
                (provider, external_id),
            )
            row = c.fetchone()
    except Exception as e:
        log.warning(f"Get unbound identity failed: {e}")
        return None
    if not row:
        return None
    return {
        "grape_user_id": row[0], "external_login": row[1],
        "external_name": row[2], "external_avatar": row[3],
        "unbound_at": row[4],
    }

def restore_external_identity(
    grape_user_id: str,
    provider: str,
    access_token: str = "",
    refresh_token: str = "",
    external_name: str = "",
    external_avatar: str = "",
    expires_in: int = 0,
) -> bool:
    from src.domains.mgmt.auth.credential_crypto import encrypt
    import time as _time
    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    _expires_at_str = ""
    if expires_in:
        _expires_at_str = _time.strftime("%Y-%m-%d %H:%M:%S",
                                         _time.gmtime(_time.time() + expires_in))
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            c.execute(
                "SELECT id FROM external_identities "
                "WHERE grape_user_id=? AND provider=? AND status=1",
                (grape_user_id, provider),
            )
            existing_active = c.fetchone()
            if existing_active:
                
                c.execute(
                    "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
                    "unbound_at=? WHERE id=?",
                    (now, existing_active[0]),
                )
            sets = [
                "status=1", "unbound_at=NULL", f"updated_at='{now}'",
            ]
            params = []
            if access_token:
                sets.append("access_token=?")
                params.append(encrypt(access_token))
            if refresh_token:
                sets.append("refresh_token=?")
                params.append(encrypt(refresh_token))
            if external_name:
                sets.append("external_name=?")
                params.append(external_name)
            if external_avatar:
                sets.append("external_avatar=?")
                params.append(external_avatar)
            
            if _expires_at_str:
                sets.append("token_expires_at=?")
                params.append(_expires_at_str)
            params.extend([grape_user_id, provider])
            c.execute(
                f"UPDATE external_identities SET {', '.join(sets)} "
                f"WHERE grape_user_id=? AND provider=? AND status=0",
                params,
            )
            _mg_db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Restore external identity failed: {e}")
        return False

def restore_tombstoned_identity(
    grape_user_id: str,
    provider: str,
    external_id: str,
    access_token: str = "",
    refresh_token: str = "",
    external_name: str = "",
    external_avatar: str = "",
    expires_in: int = 0,
) -> bool:
    return _identity_lifecycle.restore_from_tombstone(
        grape_user_id=grape_user_id, provider=provider, external_id=external_id,
        access_token=access_token, refresh_token=refresh_token,
        external_name=external_name, external_avatar=external_avatar,
        expires_in=expires_in)


def delete_unbound_identity(provider: str, external_id: str) -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "DELETE FROM external_identities WHERE provider=? AND external_id=? AND status=0",
                (provider, external_id),
            )
            _mg_db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Delete unbound identity failed: {e}")
        return False

def save_binding_ticket(
    initiating_user_id: str,
    provider: str,
    external_id: str,
    external_login: str = "",
    external_name: str = "",
    external_avatar: str = "",
    original_user_id: str = "",
) -> str | None:
    return _identity_lifecycle.issue_ticket(
        initiating_user_id=initiating_user_id, provider=provider,
        external_id=external_id, external_login=external_login,
        external_name=external_name, external_avatar=external_avatar,
        original_user_id=original_user_id)


def validate_binding_ticket(ticket: str, initiating_user_id: str,
                            consume: bool = True) -> dict | None:
    return _identity_lifecycle.validate_ticket(ticket, initiating_user_id,
                                               consume=consume)


def consume_binding_ticket(ticket: str) -> bool:
    return _identity_lifecycle.consume_ticket(ticket)


def get_pending_transfer_context(initiating_user_id: str) -> dict | None:
    return _identity_lifecycle.pending_ticket(initiating_user_id)


def transfer_external_identity(
    new_user_id: str,
    provider: str,
    external_id: str,
    external_login: str = "",
    external_name: str = "",
    external_avatar: str = "",
    access_token: str = "",
    refresh_token: str = "",
    original_user_id: str = "",
) -> bool:
    from src.domains.mgmt.auth.credential_crypto import encrypt
    import time as _time
    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            
            if original_user_id:
                c.execute(
                    "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
                    "unbound_at=? WHERE grape_user_id=? AND provider=? AND status IN (1, 4)",
                    (now, original_user_id, provider),
                )
            
            
            c.execute(
                "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
                "unbound_at=? WHERE grape_user_id=? AND provider=? AND status IN (1, 4)",
                (now, new_user_id, provider),
            )
            
            c.execute(
                "DELETE FROM external_identities WHERE provider=? AND external_id=? AND status IN (0, 4)",
                (provider, external_id),
            )
            
            
            c.execute(
                "DELETE FROM external_identities WHERE grape_user_id=? AND provider=? AND status IN (0, 4)",
                (new_user_id, provider),
            )
            
            c.execute(
                "INSERT INTO external_identities "
                "(id, grape_user_id, provider, external_id, external_login, "
                "external_name, external_avatar, access_token, refresh_token) "
                "VALUES (?, ?,?,?,?,?,?,?,?)",
                (uuid7_str(), new_user_id, provider, external_id, external_login,
                 external_name, external_avatar,
                 encrypt(access_token) if access_token else "",
                 encrypt(refresh_token) if refresh_token else ""),
            )
            _mg_db.commit()
        return True
    except Exception as e:
        log.warning(f"transfer_external_identity failed: {e}")
        try:
            _mg_db.rollback()
        except Exception:
            pass
        return False

import uuid

from src.kernel.id_gen import uuid7_str

from src.kernel.persistence.repositories import identity_admin_repository as _iar
from src.domains.mgmt.auth.identity_lifecycle import identity_lifecycle as _identity_lifecycle






from src.kernel.persistence.uow import uow as _uow


def _mgmt_target_db_name() -> str:
    from src.kernel import db_registry
    dsn = db_registry.dsn_of("mgmt")
    if dsn:
        try:
            return str(db_registry.parse_dsn(dsn).get("database") or "")
        except Exception:
            pass
    return os.environ.get("DEVOPS_DB_NAME", "")


def revoke_provider_credentials(grape_user_id: str, provider: str) -> dict:
    from src.domains.mgmt.user import db as user_db
    result = {}
    
    for kind in ("oauth", "pat"):
        key = f"{provider}_{kind}"
        try:
            result[key] = bool(user_db.delete_credential(grape_user_id, provider, kind=kind))
        except Exception as _e:
            log.warning(f"revoke_provider_credentials: revoke {key} failed "
                        f"(user={grape_user_id}): {_e}")
            result[key] = False
    return result

def resolve_user_id_by_platform_login(provider: str, platform_login: str) -> int | str:
    if not provider or not platform_login:
        return 0
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT um.grape_user_id FROM external_identities um "
                "WHERE um.provider=? AND um.external_login=? AND um.status=1 "
                "AND EXISTS (SELECT 1 FROM grape_accounts ga "
                "            WHERE ga.id=um.grape_user_id AND ga.status=1) "
                "ORDER BY um.grape_user_id LIMIT 1",
                (provider, platform_login))
            row = c.fetchone()
        return row[0] if row and row[0] else 0
    except Exception as e:
        log.warning(f"resolve_user_id_by_platform_login failed ({provider}/{platform_login}): {e}")
        return 0


def resolve_user_id_by_pat_login(provider: str, platform_login: str) -> int | str:
    prov = str(provider or "").strip().lower()
    login = str(platform_login or "").strip().lower()
    if not prov or not login:
        return 0
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT uc.user_id, COALESCE(uc.config_json,'') FROM user_credentials uc "
                "JOIN grape_accounts ga ON ga.id=uc.user_id AND ga.status=1 "
                "WHERE (LOWER(uc.provider)=? AND COALESCE(uc.kind,'')='pat') "
                "OR (LOWER(uc.provider)=? AND COALESCE(uc.kind,'')='')",
                (prov, f"{prov}_pat"))
            rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"resolve_user_id_by_pat_login failed ({provider}/{platform_login}): {e}")
        return 0
    import json as _json
    from src.domains.mgmt.auth.credential_crypto import decrypt
    matched: set[str] = set()
    for row in rows:
        if not row:
            continue
        uid = str(row[0] if row[0] is not None else "").strip()
        if not uid or uid == "0":
            continue
        raw = str(row[1] or "")
        if not raw:
            continue
        try:
            cfg = _json.loads(decrypt(raw))
        except (ValueError, RuntimeError) as e:
            log.warning(f"resolve_user_id_by_pat_login skip unreadable credential ({provider}): {type(e).__name__}")
            continue
        if not isinstance(cfg, dict):
            continue
        if not str(cfg.get("token") or "").strip():
            continue
        cfg_login = str(cfg.get("login") or "").strip().lower()
        if cfg_login and cfg_login == login:
            matched.add(uid)
    if len(matched) == 1:
        return next(iter(matched))
    if len(matched) > 1:
        log.warning(f"resolve_user_id_by_pat_login ambiguous ({provider}/{platform_login}): "
                    f"matched_users={len(matched)}")
    return 0

def _identity_meta(meta_json: str) -> dict:
    import json as _json
    try:
        v = _json.loads(meta_json or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}

def mark_identity_pat(grape_user_id: str, provider: str, pat_login: str = "") -> None:
    import json as _json
    from sqlalchemy import select as _sel
    from src.kernel.persistence.models import ExternalIdentityModel as _M
    try:
        
        
        
        
        with _uow(_IDENTITY_DOMAIN) as session:
            rows = session.execute(_sel(_M).where(
                _M.grape_user_id == str(grape_user_id), _M.provider == provider,
                _M.status.in_((1, 4)))).scalars().all()
            if not rows:
                
                
                log.warning(
                    "mark_identity_pat: no active identity for user=%s provider=%s — "
                    "PAT metadata not marked (identity row may be missing or owned elsewhere)",
                    grape_user_id, provider)
            for m in rows:
                try:
                    meta = _json.loads(m.metadata_json or "{}")
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta.update({"source": "pat", "pat_login": pat_login})
                m.metadata_json = _json.dumps(meta, ensure_ascii=False)
    except Exception as e:
        log.warning(f"mark_identity_pat failed (user={grape_user_id}, provider={provider}): {e}")

def backfill_pat_identity_tokens() -> int:
    from sqlalchemy import select as _sel
    from src.kernel.persistence.models import ExternalIdentityModel as _M, UserCredentialModel as _C
    from src.domains.mgmt.auth.credential_crypto import decrypt
    import json as _json
    moved = 0
    moved_out = 0
    try:
        
        
        
        
        
        with _uow(_IDENTITY_DOMAIN) as session:
            
            pats = [c for c in session.execute(_sel(_C)).scalars().all()
                    if c.provider.endswith("_pat")]
            for c in pats:
                user_id, prov = c.user_id, c.provider[:-4]  
                try:
                    
                    
                    cfg = {}
                    if c.config_json:
                        try:
                            cfg = _json.loads(decrypt(c.config_json))
                        except Exception:
                            cfg = {}
                except Exception:
                    continue
                
                try:
                    cfg = _json.loads(decrypt(c.config_json)) if not isinstance(cfg, dict) else cfg
                except Exception:
                    pass
                tok = str((cfg or {}).get("token", "") or "")
                if not tok:
                    continue
                rows = session.execute(_sel(_M).where(
                    _M.grape_user_id == str(user_id), _M.provider == prov,
                    _M.status.in_((1, 4)))).scalars().all()
                for m in rows:
                    if not m.access_token:
                        continue
                    try:
                        at = decrypt(m.access_token)
                    except Exception:
                        continue
                    if at.strip() != tok.strip():  
                        continue
                    m.access_token = ""  
                    try:
                        meta = _json.loads(m.metadata_json or "{}")
                    except Exception:
                        meta = {}
                    if not isinstance(meta, dict):
                        meta = {}
                    meta.update({"source": "pat", "pat_login": m.external_login or ""})
                    m.metadata_json = _json.dumps(meta, ensure_ascii=False)
                    moved += 1
        if moved:
            log.info(f"backfill_pat_identity_tokens: {moved} row(s) migrated (ei token -> credential domain)")

        
        
        
        
        
        
        
        
        from src.domains.mgmt.auth.credential_crypto import decrypt as _dec
        moved_out = 0
        
        
        for m in session.execute(_sel(_M).where(_M.status.in_((1, 4)))).scalars().all():
            if m is None or not m.access_token:
                continue  
            
            
            try:
                _refresh = _dec(m.refresh_token).strip() if m.refresh_token else ""
            except Exception:
                _refresh = "?"
            if _refresh or m.token_expires_at:
                continue  
            try:
                _tok = _dec(m.access_token).strip()
            except Exception:
                continue  
            if not _tok or _oauth_channel_configured(m.provider):
                continue  
            prov, uid = m.provider, str(m.grape_user_id)
            try:
                from src.domains.mgmt.user.db import get_credential as _gc, set_credential as _sc
                _existing = _gc(uid, prov, kind="pat") or {}
                if str(_existing.get("token", "") or "").strip() == _tok:
                    
                    with db_lock:
                        c = _mg_db.cursor()
                        c.execute("UPDATE external_identities SET access_token='', "
                                  "metadata='' WHERE id=?", (str(m.id),))
                        _mg_db.commit()
                    moved_out += 1
                    continue
                _sc(uid, prov, {"token": _tok, "login": m.external_login or ""}, kind="pat")
                try:
                    meta = _json.loads(m.metadata_json or "{}")
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta.update({"source": "pat", "pat_login": m.external_login or ""})
                with db_lock:
                    c = _mg_db.cursor()
                    c.execute("UPDATE external_identities SET access_token='', "
                              "metadata=? WHERE id=?",
                              (_json.dumps(meta, ensure_ascii=False), str(m.id)))
                    _mg_db.commit()
                moved_out += 1
            except Exception as _e:
                log.warning(f"backfill: move-to-credential-domain failed "
                            f"(user={uid}, provider={prov}): {_e}")
                continue
        if moved_out:
            log.info(f"backfill_pat_identity_tokens: {moved_out} row(s) legacy PAT moved "
                     f"ei -> credential domain (D105k decoupling, supply preserved)")
        session.flush()  
    except Exception as e:
        log.warning(f"backfill_pat_identity_tokens failed (non-fatal): {e}", exc_info=True)
    return moved + moved_out

def _oauth_channel_configured(provider: str) -> bool:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        import json as _json
        if (get_meta_value(f"oauth_{provider}_client_id") or "").strip():
            return True
        card = get_meta_value("oauth_providers_config")
        if card:
            cfg = _json.loads(card)
            entry = cfg.get(provider) if isinstance(cfg, dict) else None
            if isinstance(entry, dict):
                return bool(str(entry.get("client_id") or "").strip()
                            or str(entry.get("client_key") or "").strip())
        return False
    except Exception:
        return False  
