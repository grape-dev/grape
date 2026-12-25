from __future__ import annotations

import time

from src.kernel.config import log
from src.kernel.crypto import decrypt as crypto_decrypt
from src.kernel.crypto import encrypt as crypto_encrypt
from src.kernel.crypto import hmac_sha256 as crypto_hmac_sha256
from src.kernel.crypto import key_status as crypto_key_status
from src.kernel.id_gen import uuid7_str
from src.kernel.owner_db import db_pair

BETA_APPLY_EMAIL_TTL_SECONDS = 30 * 24 * 3600

TABLE = "grape_t_beta_apply_email"

STATUS_PENDING = "pending"
STATUS_SYNCED = "synced"
STATUS_CONFLICT = "conflict"

REASON_EXISTING_EMAIL = "existing_email"
REASON_EMAIL_TAKEN = "email_taken"
REASON_UPDATE_FAILED = "update_failed"
REASON_ALREADY_BOUND = "already_bound"
REASON_OAUTH_MISMATCH = "oauth_email_mismatch"
REASON_PROVIDER_NO_EMAIL = "provider_email_missing"

_HIDDEN_REASONS = frozenset({REASON_OAUTH_MISMATCH})

_db, _db_lock = db_pair("mgmt")


def _utc_str(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts if ts is not None else time.time()))


def _normalize_name(account_name: str) -> str:
    return (account_name or "").strip().lower()


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


_EMAIL_HASH_PURPOSE = "beta_apply_email:v1"


def _hash_email(email: str) -> str:
    return crypto_hmac_sha256(_normalize_email(email), _EMAIL_HASH_PURPOSE)


def _encrypt_email(email: str) -> str:
    return crypto_encrypt(_normalize_email(email))


def _decrypt_email(cipher: str) -> str:
    cipher = (cipher or "").strip()
    if not cipher:
        return ""
    try:
        return crypto_decrypt(cipher)
    except Exception as e:
        log.warning(f"beta_apply_email decrypt failed: {e}")
        return ""


def email_crypto_ready() -> bool:
    try:
        return bool(crypto_key_status().get("configured"))
    except Exception:
        return False



def record_application(account_type: str, account_name: str, email: str,
                       *, email_verified: bool, ip: str = "",
                       status: str = STATUS_PENDING, status_reason: str = "") -> bool:
    account_type = (account_type or "").strip().lower()
    name_key = _normalize_name(account_name)
    email = _normalize_email(email)
    reason = (status_reason or "").strip()
    if status not in (STATUS_PENDING, STATUS_SYNCED, STATUS_CONFLICT):
        raise ValueError(f"invalid beta_apply_email status: {status}")
    if not account_type or not name_key:
        log.warning("beta_apply_email.record_application skipped: empty account_type/name")
        return False
    try:
        with _db_lock:
            c = _db.cursor()
            row = c.execute(
                f"SELECT id FROM {TABLE} WHERE account_type=? AND account_name_key=?",
                (account_type, name_key),
            ).fetchone()
            now = _utc_str()
            if row:
                c.execute(
                    f"UPDATE {TABLE} SET account_name=?, email_cipher=?, email_hash=?, "
                    "email_verified=?, status=?, status_reason=?, ip=?, created_at=?, "
                    "consumed_at=NULL WHERE id=?",
                    ((account_name or "").strip(), _encrypt_email(email), _hash_email(email),
                     1 if email_verified else 0, status, reason, (ip or "")[:64], now,
                     row[0]),
                )
            else:
                c.execute(
                    f"INSERT INTO {TABLE} (id, account_type, account_name_key, account_name, "
                    "email_cipher, email_hash, email_verified, status, status_reason, ip, "
                    "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid7_str(), account_type, name_key, (account_name or "").strip(),
                     _encrypt_email(email), _hash_email(email),
                     1 if email_verified else 0, status, reason, (ip or "")[:64], now),
                )
            _db.commit()
        return True
    except Exception as e:
        log.warning(f"beta_apply_email.record_application failed "
                    f"(type={account_type}, name={account_name!r}): {e}")
        return False



def _row_to_record(row) -> dict:
    return {
        "id": row[0], "account_type": row[1], "account_name": row[3],
        "email": _decrypt_email(row[4]), "email_hash": row[5] or "",
        "email_verified": int(row[6] or 0),
        "status": row[7], "status_reason": row[8] or "", "created_at": row[9],
    }


_COLUMNS = ("id, account_type, account_name_key, account_name, email_cipher, email_hash, "
            "email_verified, status, status_reason, created_at")


def find_claimable(account_type: str, account_name: str, *, now: float | None = None,
                   ttl: int = BETA_APPLY_EMAIL_TTL_SECONDS) -> dict | None:
    account_type = (account_type or "").strip().lower()
    name_key = _normalize_name(account_name)
    if not account_type or not name_key:
        return None
    cutoff = _utc_str((now if now is not None else time.time()) - ttl)
    try:
        with _db_lock:
            c = _db.cursor()
            row = c.execute(
                f"SELECT {_COLUMNS} FROM {TABLE} "
                "WHERE account_type=? AND account_name_key=? "
                "AND email_verified=1 AND status IN (?, ?) AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1",
                (account_type, name_key, STATUS_PENDING, STATUS_CONFLICT, cutoff),
            ).fetchone()
        return _row_to_record(row) if row else None
    except Exception as e:
        log.warning(f"beta_apply_email.find_claimable failed "
                    f"(type={account_type}, name={account_name!r}): {e}")
        return None


def mark_status(record_id: str, status: str, reason: str = "") -> bool:
    if status not in (STATUS_PENDING, STATUS_SYNCED, STATUS_CONFLICT):
        raise ValueError(f"invalid beta_apply_email status: {status}")
    reason = (reason or "").strip()
    current = get_record(record_id)
    if current and current["status"] == status and current.get("status_reason", "") == reason \
            and status != STATUS_PENDING:
        return True
    try:
        with _db_lock:
            c = _db.cursor()
            c.execute(
                f"UPDATE {TABLE} SET status=?, status_reason=?, consumed_at=? WHERE id=?",
                (status, reason, _utc_str() if status != STATUS_PENDING else None, record_id),
            )
            _db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"beta_apply_email.mark_status failed (id={record_id}, status={status}): {e}")
        return False


def get_record(record_id: str) -> dict | None:
    try:
        with _db_lock:
            row = _db.cursor().execute(
                f"SELECT {_COLUMNS} FROM {TABLE} WHERE id=?", (record_id,)).fetchone()
        return _row_to_record(row) if row else None
    except Exception as e:
        log.debug(f"beta_apply_email.get_record failed (id={record_id}): {e}")
        return None


def find_latest(account_type: str, account_name: str, *, now: float | None = None,
                ttl: int = BETA_APPLY_EMAIL_TTL_SECONDS) -> dict | None:
    account_type = (account_type or "").strip().lower()
    name_key = _normalize_name(account_name)
    if not account_type or not name_key:
        return None
    cutoff = _utc_str((now if now is not None else time.time()) - ttl)
    try:
        with _db_lock:
            c = _db.cursor()
            row = c.execute(
                f"SELECT {_COLUMNS} FROM {TABLE} "
                "WHERE account_type=? AND account_name_key=? AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1",
                (account_type, name_key, cutoff),
            ).fetchone()
        return _row_to_record(row) if row else None
    except Exception as e:
        log.warning(f"beta_apply_email.find_latest failed "
                    f"(type={account_type}, name={account_name!r}): {e}")
        return None


def get_beta_apply_email_status(user_id: str, provider: str = "",
                                account_name: str = "",
                                identities: list[dict] | None = None) -> dict | None:
    pairs: list[tuple[str, str]] = []
    if provider and account_name:
        pairs.append((provider, account_name))
    if not pairs:
        idents = identities
        if idents is None:
            try:
                from src.domains.mgmt.auth.grape_account_db import get_user_identities
                idents = get_user_identities(user_id)
            except Exception as e:
                log.debug(f"beta_apply_email status: identities unavailable: {e}")
                idents = []
        for ident in idents or []:
            pairs.append((ident.get("provider", ""), ident.get("external_login", "")))
    for prov, name in pairs:
        record = find_latest(prov, name)
        if record and record.get("status_reason") not in _HIDDEN_REASONS:
            from src.domains.mgmt.auth.audit import mask_email
            return {"status": record["status"],
                    "email_masked": mask_email(record["email"]),
                    "account_type": record["account_type"]}
    return None



def sync_beta_apply_email(user_id: str, provider: str, account_name: str,
                          *, provider_email: str = "") -> dict | None:
    result = _sync_beta_apply_email_impl(user_id, provider, account_name,
                                         provider_email=provider_email)
    try:
        from src.kernel import beta_apply_metrics as ba_metrics

        if result is None:
            ba_metrics.record_sync("noop")
        else:
            ba_metrics.record_sync(result.get("action") or "failed",
                                   result.get("reason") or "")
    except Exception as e:
        log.debug(f"beta_apply_email metrics skipped (user={user_id}): {e}")
    return result


def _sync_beta_apply_email_impl(user_id: str, provider: str, account_name: str,
                                *, provider_email: str = "") -> dict | None:
    try:
        record = find_claimable(provider, account_name)
        if not record:
            return None
        email = record["email"]

        verified_owner_email = _normalize_email(provider_email)
        if not verified_owner_email:
            log.info(f"beta_apply_email pending: provider={provider} gives no email "
                     f"for account_name={account_name!r}; skip auto-bind")
            return {"action": "pending", "email": email,
                    "reason": REASON_PROVIDER_NO_EMAIL}
        if _hash_email(verified_owner_email) != (record.get("email_hash") or ""):
            changed = (record["status"] != STATUS_CONFLICT
                       or record.get("status_reason") != REASON_OAUTH_MISMATCH)
            mark_status(record["id"], STATUS_CONFLICT, reason=REASON_OAUTH_MISMATCH)
            if changed:
                _audit(user_id, record, "conflict", reason=REASON_OAUTH_MISMATCH)
            log.warning(f"beta_apply_email refused: provider email mismatch for "
                        f"user={user_id} provider={provider} "
                        f"(record_id={record['id']}); account email left untouched")
            return {"action": "conflict", "email": email,
                    "reason": REASON_OAUTH_MISMATCH}

        from src.domains.mgmt.auth import grape_account_db as gad
        from src.domains.mgmt.auth.email_change import EmailChangePolicy

        account = gad.get_grape_account_by_id(user_id)
        if not account:
            return None
        current = (account.get("email") or "").strip().lower()
        if current and current == email:
            mark_status(record["id"], STATUS_SYNCED, reason=REASON_ALREADY_BOUND)
            return {"action": "synced", "email": email, "reason": REASON_ALREADY_BOUND}
        if EmailChangePolicy.is_deliverable(account):
            changed = (record["status"] != STATUS_CONFLICT
                       or record.get("status_reason") != REASON_EXISTING_EMAIL)
            mark_status(record["id"], STATUS_CONFLICT, reason=REASON_EXISTING_EMAIL)
            if changed:
                _audit(user_id, record, "conflict", reason=REASON_EXISTING_EMAIL)
            return {"action": "conflict", "email": email, "reason": REASON_EXISTING_EMAIL}

        if gad.is_email_registered(email):
            changed = (record["status"] != STATUS_CONFLICT
                       or record.get("status_reason") != REASON_EMAIL_TAKEN)
            mark_status(record["id"], STATUS_CONFLICT, reason=REASON_EMAIL_TAKEN)
            if changed:
                _audit(user_id, record, "conflict", reason=REASON_EMAIL_TAKEN)
            return {"action": "conflict", "email": email, "reason": REASON_EMAIL_TAKEN}

        result = gad.update_email(user_id, email)
        if result is True:
            mark_status(record["id"], STATUS_SYNCED)
            _audit(user_id, record, "synced")
            log.info(f"beta_apply_email synced: user={user_id} provider={provider}")
            return {"action": "synced", "email": email, "reason": "bound"}
        reason = REASON_EMAIL_TAKEN if result == "conflict" else REASON_UPDATE_FAILED
        mark_status(record["id"], STATUS_CONFLICT, reason=reason)
        _audit(user_id, record, "conflict", reason=reason)
        return {"action": "conflict", "email": email, "reason": reason}
    except Exception as e:
        log.warning(f"beta_apply_email.sync failed (user={user_id}, provider={provider}): {e}")
        return None


def _audit(user_id: str, record: dict, action: str, reason: str = "") -> None:
    try:
        from src.domains.mgmt.auth import audit as auth_audit

        auth_audit.log_audit(
            "beta_apply_email_sync", user_id=user_id,
            detail={"action": action, "provider": record["account_type"],
                    "email": auth_audit.mask_email(record["email"]),
                    **({"reason": reason} if reason else {})},
        )
    except Exception as e:
        log.debug(f"beta_apply_email audit skipped: {e}")
