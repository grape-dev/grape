from __future__ import annotations

import json
import time

from src.kernel.config import log

from src.domains.mgmt.auth.identity_unbind import (
    IdentityUnbindGateway,
    statement_for_backend,
)

TOMBSTONE_KEY = "tombstones"
VOID_EXTERNAL_ID_PREFIX = "unbound:"
TOMBSTONE_KEEP = 10
TICKET_TTL = 600

ACTIVE_STATUS = 1
UNBOUND_STATUS = 0
EXPIRED_STATUS = 4

LIVE_STATUSES = (ACTIVE_STATUS, EXPIRED_STATUS)
ANY_STATUSES = (UNBOUND_STATUS, ACTIVE_STATUS, EXPIRED_STATUS)


def _default_repository():
    from src.kernel.persistence.repositories import identity_admin_repository
    return identity_admin_repository


def _default_uow():
    from src.kernel.persistence.uow import uow
    return lambda: uow("mgmt")


def _default_cipher():
    from src.domains.mgmt.auth import credential_crypto
    return credential_crypto


def _default_db_access():
    from src.domains.mgmt.auth import grape_account_db as _gad
    return _gad._mg_db, _gad.db_lock


def _identity_meta(raw: str) -> dict:
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def is_void_external_id(external_id: str) -> bool:
    return str(external_id or "").startswith(VOID_EXTERNAL_ID_PREFIX)


def void_external_id(identity_id: str) -> str:
    return f"{VOID_EXTERNAL_ID_PREFIX}{identity_id}"


class TombstoneStore:

    TABLE = "grape_t_external_identity_tombstones"

    @staticmethod
    def _db():
        from src.kernel.session_manager import db
        return db

    def record(self, provider: str, external_id: str, grape_user_id: str,
               reason: str = "", now: str = "") -> bool:
        ext = str(external_id or "").strip()
        if not provider or not ext:
            return False
        try:
            import time as _time

            from src.kernel.id_gen import uuid7_str
            from src.kernel.session_manager import db_lock

            stamp = now or _time.strftime("%Y-%m-%d %H:%M:%S")
            with db_lock:
                c = self._db().cursor()
                c.execute(f"SELECT id, unbound_at FROM {self.TABLE} WHERE provider=? AND external_id=?",
                          (provider, ext))
                row = c.fetchone()
                if row:
                    if not row[1]:
                        c.execute(f"UPDATE {self.TABLE} SET unbound_at=? WHERE id=?", (stamp, row[0]))
                        self._db().commit()
                    return True
                c.execute(
                    f"INSERT INTO {self.TABLE} (id, provider, external_id, grape_user_id, unbound_at, reason) "
                    f"VALUES (?,?,?,?,?,?)",
                    (uuid7_str(), provider, ext, str(grape_user_id or ""), stamp, reason or ""))
                self._db().commit()
                return True
        except Exception as e:
            log.warning(f"tombstone record failed provider={provider} ext={ext}: {e}")
            return False

    def lookup(self, provider: str, external_id: str) -> "dict | None":
        ext = str(external_id or "").strip()
        if not provider or not ext:
            return None
        try:
            from src.kernel.session_manager import db_lock

            with db_lock:
                c = self._db().cursor()
                c.execute(f"SELECT grape_user_id, unbound_at, reason FROM {self.TABLE} "
                          f"WHERE provider=? AND external_id=?", (provider, ext))
                row = c.fetchone()
            if not row:
                return None
            return {"grape_user_id": str(row[0] or ""), "unbound_at": str(row[1] or ""),
                    "reason": str(row[2] or "")}
        except Exception as e:
            log.debug(f"tombstone lookup failed provider={provider}: {e}")
            return None


class IdentityLifecycleService:

    def __init__(self, repository=None, unit_of_work=None, cipher=None,
                 db_access=None, clock=None, log=None):
        self._repo_injected = repository is not None
        self._repo = repository or _default_repository()
        self._uow = unit_of_work or _default_uow()
        self._cipher = cipher
        self._db_access = db_access or _default_db_access
        self._clock = clock or (lambda: time.time())
        if log is None:
            from src.kernel.config import log as _log
            log = _log
        self._log = log

    def _key(self):
        if self._cipher is None:
            self._cipher = _default_cipher()
        return self._cipher

    def _encrypt(self, plain: str) -> str:
        return self._key().encrypt(plain) if plain else ""

    def _decrypt(self, cipher_text: str) -> str:
        raw = cipher_text or ""
        if not raw:
            return ""
        try:
            return self._key().decrypt(raw)
        except Exception:
            return raw

    def _now_str(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _expires_at(seconds: int) -> str:
        if not seconds:
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + seconds))

    def tombstones(self, raw_meta: str) -> list:
        lst = _identity_meta(raw_meta).get(TOMBSTONE_KEY)
        if not isinstance(lst, list):
            return []
        return [t for t in lst
                if isinstance(t, dict) and str(t.get("external_id") or "").strip()]

    def append_tombstone(self, raw_meta: str, old_external_id: str,
                         reason: str, now: str = "") -> str:
        old = str(old_external_id or "").strip()
        if not old or is_void_external_id(old):
            return raw_meta or "{}"
        meta = _identity_meta(raw_meta)
        lst = [t for t in self.tombstones(raw_meta)
               if str(t.get("external_id")) != old]
        lst.append({"external_id": old, "unbound_at": now or self._now_str(),
                    "reason": reason})
        meta[TOMBSTONE_KEY] = lst[-TOMBSTONE_KEEP:]
        return json.dumps(meta, ensure_ascii=False)

    def release_on_deactivation(self, cursor, grape_user_id: str, now: str = "") -> dict:
        now = now or self._now_str()
        cursor.execute(
            "SELECT id, external_id, COALESCE(metadata,'') FROM external_identities "
            "WHERE grape_user_id=? AND status IN (1,4)", (grape_user_id,))
        rows = cursor.fetchall()
        released = 0
        for row in rows:
            row_id, ext, meta = row[0], row[1], row[2]
            new_meta = self.append_tombstone(meta, ext, "account_soft_delete", now)
            try:
                row_provider = str(cursor.execute(
                    "SELECT provider FROM external_identities WHERE id=?", (row_id,)).fetchone()[0] or "")
            except Exception:
                row_provider = ""
            if row_provider:
                TombstoneStore().record(row_provider, ext, grape_user_id,
                                        "account_soft_delete", now)
            cursor.execute(
                "UPDATE external_identities SET status=0, access_token='', refresh_token='', "
                "token_expires_at='', external_id=?, metadata=?, updated_at=? WHERE id=?",
                (void_external_id(row_id), new_meta, now, row_id))
            released += 1
        return {"released": released}

    def get(self, provider: str, external_id: str,
            statuses=LIVE_STATUSES) -> "dict | None":
        try:
            with self._uow() as session:
                dto = self._repo.get_by_platform(session, provider, external_id,
                                                 statuses=tuple(statuses))
            if not dto:
                return None
            return {
                "id": dto.id, "grape_user_id": dto.grape_user_id,
                "provider": dto.provider, "external_id": dto.external_id,
                "external_login": dto.external_login,
                "external_name": dto.external_name,
                "external_avatar": dto.external_avatar,
                "status": dto.status,
                "access_token": self._decrypt(dto.access_token or ""),
                "refresh_token": self._decrypt(dto.refresh_token or ""),
            }
        except Exception as e:
            self._log.warning(f"Get external identity failed: {e}")
            return None

    def get_any_status(self, provider: str, external_id: str) -> "dict | None":
        try:
            with self._uow() as session:
                dto = self._repo.get_by_platform_any_status(session, provider, external_id)
            if not dto:
                return None
            return {"id": dto.id, "grape_user_id": dto.grape_user_id,
                    "status": dto.status}
        except Exception as e:
            self._log.warning(f"Get external identity any status failed: {e}")
            return None

    def find_tombstone(self, provider: str, external_id: str) -> "dict | None":
        hit = TombstoneStore().lookup(provider, external_id)
        if hit and hit.get("grape_user_id"):
            return {"grape_user_id": hit["grape_user_id"], "provider": provider,
                    "external_id": external_id, "external_login": "",
                    "external_name": "", "external_avatar": "", "status": 0,
                    "unbound_at": hit.get("unbound_at", "")}

        """按墓碑反查归属行：换绑/过期解绑后旧平台账号回登用。"""
        target = str(external_id or "").strip()
        if not target:
            return None
        try:
            with self._uow() as session:
                rows = self._repo.list_by_provider_statuses(session, provider,
                                                            statuses=ANY_STATUSES)
            for dto in rows:
                for tomb in self.tombstones(getattr(dto, "metadata_json", "")):
                    if str(tomb.get("external_id")) == target:
                        return {"id": dto.id, "grape_user_id": dto.grape_user_id,
                                "provider": dto.provider,
                                "external_id": dto.external_id,
                                "external_login": dto.external_login,
                                "external_name": dto.external_name,
                                "external_avatar": dto.external_avatar,
                                "status": dto.status,
                                "unbound_at": tomb.get("unbound_at", "")}
            return None
        except Exception as e:
            self._log.warning(f"find_identity_by_tombstone failed: {e}")
            return None

    def bind(self, grape_user_id: str, provider: str, external_id: str,
             external_login: str = "", external_name: str = "",
             external_avatar: str = "", access_token: str = "",
             refresh_token: str = "", expires_in: int = 0, reason: str = "rebind") -> bool:
        now = self._now_str()
        expires_at = self._expires_at(expires_in)
        try:
            at_cipher, rt_cipher = self._encrypt(access_token), self._encrypt(refresh_token)
            with self._uow() as session:
                holder = self._repo.get_by_platform_any_status(session, provider,
                                                               str(external_id))
                if (holder is not None
                        and str(getattr(holder, "grape_user_id", "") or "") != str(grape_user_id)):
                    self._log.warning(
                        "identity bind: target identity owned by another user "
                        "provider=%s external_id=%s owner=%s caller=%s",
                        provider, external_id,
                        getattr(holder, "grape_user_id", ""), grape_user_id)
                    return False
                own = self._repo.get_by_user_provider(session, grape_user_id, provider,
                                                      statuses=ANY_STATUSES)
                if own is not None:
                    prev_ext = str(getattr(own, "external_id", "") or "")
                    meta_json = getattr(own, "metadata_json", "") or "{}"
                    if holder is not None and str(holder.id) != str(own.id):
                        meta_json = self.append_tombstone(
                            meta_json, getattr(holder, "external_id", ""), "replaced", now)
                        self._repo.delete_by_id(session, holder.id)
                    if prev_ext and prev_ext != str(external_id):
                        meta_json = self.append_tombstone(meta_json, prev_ext, reason, now)
                        self._log.info(
                            "identity_tombstone_rebind: provider=%s user=%s external_id %s -> %s",
                            provider, grape_user_id, prev_ext, external_id)
                    self._repo.update_by_id(
                        session, own.id, external_id, external_login,
                        external_name, external_avatar or (own.external_avatar or ""),
                        at_cipher, rt_cipher, expires_at, now, status=ACTIVE_STATUS)
                    if meta_json != (getattr(own, "metadata_json", "") or "{}"):
                        self._repo.update_metadata_by_id(session, own.id, meta_json)
                    return True
                self._repo.create(session, grape_user_id, provider, external_id,
                                  external_login, external_name, external_avatar or "",
                                  at_cipher, rt_cipher, expires_at,
                                  status=ACTIVE_STATUS, created_at=now)
            return True
        except Exception as e:
            self._log.warning(f"Create external identity failed: {e}")
            return False

    def restore_from_tombstone(self, grape_user_id: str, provider: str, external_id: str,
                               access_token: str = "", refresh_token: str = "",
                               external_name: str = "", external_avatar: str = "",
                               expires_in: int = 0) -> bool:
        now = self._now_str()
        expires_at = self._expires_at(expires_in)
        try:
            with self._uow() as session:
                holder = self._repo.get_by_platform_any_status(session, provider,
                                                               str(external_id))
                if (holder is not None
                        and str(getattr(holder, "grape_user_id", "") or "") != str(grape_user_id)):
                    self._log.warning(
                        "restore_from_tombstone: target now owned by another user "
                        "provider=%s external_id=%s owner=%s caller=%s",
                        provider, external_id,
                        getattr(holder, "grape_user_id", ""), grape_user_id)
                    return False
                own = self._repo.get_by_user_provider(session, grape_user_id, provider,
                                                      statuses=ANY_STATUSES)
                if own is None:
                    return False
                prev_ext = str(getattr(own, "external_id", "") or "")
                meta_json = getattr(own, "metadata_json", "") or "{}"
                if holder is not None and str(holder.id) != str(own.id):
                    meta_json = self.append_tombstone(
                        meta_json, getattr(holder, "external_id", ""), "replaced", now)
                    self._repo.delete_by_id(session, holder.id)
                if prev_ext and prev_ext != str(external_id):
                    meta_json = self.append_tombstone(meta_json, prev_ext,
                                                     "rebind_reverted", now)
                self._repo.update_by_id(
                    session, own.id, external_id,
                    getattr(own, "external_login", "") or "",
                    external_name or (own.external_name or ""),
                    external_avatar or (own.external_avatar or ""),
                    self._encrypt(access_token) or (own.access_token or ""),
                    self._encrypt(refresh_token) or (own.refresh_token or ""),
                    expires_at or (own.token_expires_at or ""),
                    updated_at=now, status=ACTIVE_STATUS)
                if meta_json != (getattr(own, "metadata_json", "") or "{}"):
                    self._repo.update_metadata_by_id(session, own.id, meta_json)
            self._log.info("identity_tombstone_restored: provider=%s user=%s external_id=%s",
                           provider, grape_user_id, external_id)
            return True
        except Exception as e:
            self._log.warning(f"restore_from_tombstone failed: {e}")
            return False

    def update_tokens(self, grape_user_id: str, provider: str,
                      access_token: str = "", refresh_token: str = "",
                      expires_in: int = 0, external_name: str = "",
                      external_avatar: str = "") -> bool:
        now = self._now_str()
        try:
            with self._uow() as session:
                rows = self._repo.list_by_user_statuses(session, grape_user_id,
                                                        statuses=LIVE_STATUSES)
                target = next((d for d in rows if d.provider == provider), None)
                if target is None:
                    return False
                was_expired = int(target.status or 0) == EXPIRED_STATUS
                self._repo.update_by_id(
                    session, target.id, target.external_id, target.external_login,
                    external_name or target.external_name,
                    external_avatar or target.external_avatar,
                    self._encrypt(access_token) if access_token else target.access_token,
                    self._encrypt(refresh_token) if refresh_token else target.refresh_token,
                    self._expires_at(expires_in) if expires_in else target.token_expires_at,
                    updated_at=now, status=ACTIVE_STATUS)
            if was_expired:
                self._log.info("identity_status4_recovered: provider=%s user=%s",
                               provider, grape_user_id)
            return True
        except Exception as e:
            self._log.warning(f"Update external identity tokens failed: {e}")
            return False

    def unbind(self, grape_user_id: str, provider: str, require_keep_one: bool = True,
               user_has_password: "bool | None" = None) -> bool:
        if self._repo_injected:
            return self._unbind_via_repository(
                grape_user_id, provider, require_keep_one, user_has_password)
        now = self._now_str()
        db, lock = self._db_access()
        gateway = IdentityUnbindGateway(db, lock)
        try:
            target = gateway.load_target(grape_user_id, provider)
            if target is None:
                return False
            new_ext, new_meta = target.external_id, target.metadata or "{}"
            if target.is_expired:
                new_meta = self.append_tombstone(new_meta, target.external_id,
                                                 "unbind_expired", now)
                new_ext = void_external_id(target.identity_id)
            statement = statement_for_backend(
                target, grape_user_id, now=now, keep_one=require_keep_one,
                new_external_id=new_ext, new_metadata=new_meta)
            affected = gateway.execute(statement)
            if affected > 0:
                if target.is_expired:
                    try:
                        TombstoneStore().record(provider, target.external_id,
                                                str(grape_user_id), "unbind_expired", now)
                    except Exception as exc:
                        self._log.warning(
                            f"tombstone record failed (unbind): provider={provider} "
                            f"external_id={target.external_id} error={exc}")
                    self._log.info(
                        "identity_status4_unbound: provider=%s user=%s released_key external_id=%s",
                        provider, grape_user_id, target.external_id)
                return True
            if require_keep_one:
                self._log.warning(
                    "unbind_atomic_rejected: user=%s provider=%s "
                    "reason=no_active_row_or_last_login_method", grape_user_id, provider)
            return False
        except Exception as e:
            self._log.warning(f"Delete external identity failed: {e}")
            return False

    def _unbind_via_repository(self, grape_user_id: str, provider: str,
                               require_keep_one: bool = True,
                               user_has_password: "bool | None" = None) -> bool:
        now = self._now_str()
        try:
            with self._uow() as session:
                rows = self._repo.list_by_user_statuses(session, grape_user_id,
                                                        statuses=LIVE_STATUSES)
                if require_keep_one and len(rows) <= 1 and not user_has_password:
                    return False
                target = next((d for d in rows if d.provider == provider), None)
                if target is None:
                    return False
                ext = str(target.external_id or "")
                status = int(target.status or 0)
                new_ext = ext
                meta_json = getattr(target, "metadata_json", "") or "{}"
                if status == EXPIRED_STATUS:
                    meta_json = self.append_tombstone(meta_json, ext, "unbind_expired", now)
                    new_ext = void_external_id(target.id)
                self._repo.update_by_id(
                    session, target.id, new_ext, target.external_login,
                    target.external_name, target.external_avatar, "", "", "",
                    updated_at=now, status=UNBOUND_STATUS)
                if meta_json != (getattr(target, "metadata_json", "") or "{}"):
                    self._repo.update_metadata_by_id(session, target.id, meta_json)
            if status == EXPIRED_STATUS:
                try:
                    TombstoneStore().record(provider, ext, str(grape_user_id),
                                            "unbind_expired", now)
                except Exception as exc:
                    self._log.warning(f"tombstone record failed (unbind-repo): {exc}")
                self._log.info(
                    "identity_status4_unbound: provider=%s user=%s released_key external_id=%s",
                    provider, grape_user_id, ext)
            return True
        except Exception as e:
            self._log.warning(f"Delete external identity failed: {e}")
            return False

    def mark_expired(self, grape_user_id: str, provider: str) -> bool:
        db, lock = self._db_access()
        try:
            with lock:
                cursor = db.cursor()
                cursor.execute(
                    "UPDATE external_identities SET status=? "
                    "WHERE grape_user_id=? AND provider=? AND status=?",
                    (EXPIRED_STATUS, grape_user_id, provider, ACTIVE_STATUS))
                db.commit()
                if cursor.rowcount > 0:
                    self._log.info("mark_identity_expired: %s token expired for user=%s",
                                   provider, grape_user_id)
                    return True
                return False
        except Exception as e:
            self._log.warning(f"mark_identity_expired failed: {e}")
            return False

    def is_expired(self, grape_user_id: str, provider: str) -> bool:
        db, lock = self._db_access()
        try:
            with lock:
                cursor = db.cursor()
                cursor.execute(
                    "SELECT status FROM external_identities "
                    "WHERE grape_user_id=? AND provider=? LIMIT 1",
                    (grape_user_id, provider))
                row = cursor.fetchone()
                return bool(row and row[0] == EXPIRED_STATUS)
        except Exception:
            return False

    def issue_ticket(self, initiating_user_id: str, provider: str, external_id: str,
                     external_login: str = "", external_name: str = "",
                     external_avatar: str = "", original_user_id: str = "") -> "str | None":
        import secrets
        ticket = secrets.token_urlsafe(32)
        db, lock = self._db_access()
        now_epoch = self._clock()
        sql = ("INSERT INTO binding_tickets "
               "(ticket, initiating_user_id, provider, external_id, "
               "external_login, external_name, external_avatar, "
               "original_user_id, created_at, expires) VALUES (?,?,?,?,?,?,?,?,?,?)")
        params = (ticket, initiating_user_id, provider, external_id,
                  external_login, external_name, external_avatar,
                  original_user_id, now_epoch, now_epoch + TICKET_TTL)
        try:
            with lock:
                cursor = db.cursor()
                cursor.execute("DELETE FROM binding_tickets WHERE expires < ?", (now_epoch,))
                try:
                    cursor.execute(sql, params)
                except Exception as exc:
                    from src.kernel.session_manager import _is_constraint_error
                    if not _is_constraint_error(exc):
                        raise
                    cursor.execute("DELETE FROM binding_tickets WHERE ticket=?", (ticket,))
                    cursor.execute(sql, params)
                db.commit()
            return ticket
        except Exception as e:
            self._log.warning(f"save_binding_ticket failed: {e}")
            return None

    def validate_ticket(self, ticket: str, initiating_user_id: str,
                        consume: bool = True) -> "dict | None":
        db, lock = self._db_access()
        row = None
        try:
            with lock:
                cursor = db.cursor()
                cursor.execute(
                    "SELECT initiating_user_id, provider, external_id, "
                    "external_login, external_name, external_avatar, "
                    "original_user_id, expires FROM binding_tickets WHERE ticket=?",
                    (ticket,))
                row = cursor.fetchone()
                if row and consume:
                    cursor.execute("DELETE FROM binding_tickets WHERE ticket=?", (ticket,))
                    db.commit()
            if not row:
                return None
            if self._clock() > row[7]:
                return None
            if str(row[0]) != str(initiating_user_id):
                self._log.warning(
                    f"binding_ticket user mismatch: ticket_user={row[0]}, "
                    f"session_user={initiating_user_id}")
                return None
            return {"provider": row[1], "external_id": row[2],
                    "external_login": row[3], "external_name": row[4],
                    "external_avatar": row[5], "original_user_id": row[6]}
        except Exception as e:
            self._log.warning(f"validate_binding_ticket failed: {e}")
            return None

    def consume_ticket(self, ticket: str) -> bool:
        db, lock = self._db_access()
        try:
            with lock:
                cursor = db.cursor()
                cursor.execute("DELETE FROM binding_tickets WHERE ticket=?", (ticket,))
                db.commit()
                return cursor.rowcount > 0
        except Exception as e:
            self._log.warning(f"consume_binding_ticket failed: {e}")
            return False

    def pending_ticket(self, initiating_user_id: str) -> "dict | None":
        db, lock = self._db_access()
        try:
            with lock:
                cursor = db.cursor()
                now_epoch = self._clock()
                cursor.execute("DELETE FROM binding_tickets WHERE expires < ?", (now_epoch,))
                cursor.execute(
                    "SELECT ticket, provider, external_login, external_name, "
                    "external_avatar, original_user_id, expires "
                    "FROM binding_tickets WHERE initiating_user_id=? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (initiating_user_id,))
                row = cursor.fetchone()
                db.commit()
            if not row:
                return None
            if self._clock() > row[6]:
                return None
            return {"binding_ticket": row[0], "provider": row[1],
                    "external_login": row[2], "external_name": row[3],
                    "external_avatar": row[4], "original_user_id": row[5]}
        except Exception as e:
            self._log.warning(f"get_pending_transfer_context failed: {e}")
            return None


identity_lifecycle = IdentityLifecycleService()
