from __future__ import annotations

import uuid

from src.domains.mgmt.auth import credential_crypto
from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.kernel.scene_custom_env import is_secret_name
from src.kernel.session_manager import db, db_lock

HANDLE_PREFIX = "vault://cred/"


def is_credential_name(name: str) -> bool:
    return is_secret_name(name)


class CredentialVault:

    def put_secret(self, plugin_id: str, name: str, secret: str,
                   owner_id: str = "") -> str:
        if not name:
            raise ValueError("凭据名 name 不能为空")
        secret = "" if secret is None else str(secret)
        if not secret:
            raise ValueError("凭据明文不能为空（空值请直接从 overlay 删除该项）")
        sealed = credential_crypto.encrypt(secret)
        if not credential_crypto.is_ciphertext(sealed):
            raise RuntimeError("凭据加密失败，拒绝明文落库")
        with db_lock:
            cur = db.execute(
                "SELECT ref FROM grape_t_plugin_credential_vault"
                " WHERE plugin_id=? AND name=? AND owner_id=?",
                (plugin_id, name, owner_id))
            row = cur.fetchone()
            if row is not None:
                ref = row[0]
                db.execute(
                    "UPDATE grape_t_plugin_credential_vault SET secret=?"
                    " WHERE plugin_id=? AND name=? AND owner_id=?",
                    (sealed, plugin_id, name, owner_id))
            else:
                ref = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO grape_t_plugin_credential_vault (id, ref, plugin_id, name,"
                    " secret, owner_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (uuid7_str(), ref, plugin_id, name, sealed, owner_id))
            db.commit()
        log.info(f"credential_vault: secret stored plugin={plugin_id}"
                 f" name={name} owner={owner_id or '-'}")
        return HANDLE_PREFIX + ref

    def get_secret(self, handle: str, expected_owner_id: str | None = None,
                   expected_plugin_id: str | None = None) -> str | None:
        ref = handle_to_ref(handle)
        if not ref:
            return None
        with db_lock:
            cur = db.execute(
                "SELECT secret, owner_id, plugin_id FROM grape_t_plugin_credential_vault"
                " WHERE ref=?", (ref,))
            row = cur.fetchone()
        if row is None:
            return None
        raw, owner_id, plugin_id = row[0] or "", row[1] or "", row[2] or ""
        if expected_owner_id is not None and owner_id != str(expected_owner_id):
            return None
        if expected_plugin_id is not None and plugin_id != str(expected_plugin_id):
            return None
        if not raw:
            return ""
        if credential_crypto.is_ciphertext(raw):
            try:
                return credential_crypto.decrypt(raw)
            except Exception as e:
                log.warning(
                    f"credential_vault: decrypt failed plugin={plugin_id}"
                    f" name={ref} error={type(e).__name__}")
                return None
        self._migrate_plaintext(ref, raw)
        return raw

    def verify_handle(self, handle: str, expected_owner_id: str | None = None,
                      expected_plugin_id: str | None = None) -> bool:
        ref = handle_to_ref(handle)
        if not ref:
            return False
        with db_lock:
            cur = db.execute(
                "SELECT owner_id, plugin_id FROM grape_t_plugin_credential_vault"
                " WHERE ref=?", (ref,))
            row = cur.fetchone()
        if row is None:
            return False
        owner_id, plugin_id = row[0] or "", row[1] or ""
        if expected_owner_id is not None and owner_id != str(expected_owner_id):
            return False
        if expected_plugin_id is not None and plugin_id != str(expected_plugin_id):
            return False
        return True

    def _migrate_plaintext(self, ref: str, raw: str) -> None:
        try:
            sealed = credential_crypto.encrypt(raw)
        except Exception as e:
            log.warning(
                f"credential_vault: plaintext migration failed ref={ref}"
                f" error={type(e).__name__}")
            return
        if not credential_crypto.is_ciphertext(sealed):
            return
        with db_lock:
            db.execute(
                "UPDATE grape_t_plugin_credential_vault SET secret=? WHERE ref=?",
                (sealed, ref))
            db.commit()


def migrate_plaintext_secrets(dry_run: bool = False) -> dict:
    report = {
        "dry_run": bool(dry_run),
        "scanned": 0,
        "pending": 0,
        "encrypted": 0,
        "skipped": 0,
        "errors": 0,
    }
    try:
        with db_lock:
            rows = db.execute(
                "SELECT ref, secret FROM grape_t_plugin_credential_vault"
                " WHERE secret IS NOT NULL AND secret != ''").fetchall()
    except Exception as e:
        log.info(f"plugin_credential_vault migration skipped: {type(e).__name__}")
        return report
    pending = []
    for ref, raw in rows or []:
        report["scanned"] += 1
        value = str(raw or "")
        if credential_crypto.is_ciphertext(value):
            report["skipped"] += 1
            continue
        pending.append((ref, value))
    report["pending"] = len(pending)
    if dry_run:
        return report
    with db_lock:
        for ref, value in pending:
            try:
                sealed = credential_crypto.encrypt(value)
            except Exception as e:
                report["errors"] += 1
                log.warning(
                    f"credential_vault: batch migration row failed ref={ref}"
                    f" error={type(e).__name__}")
                continue
            if not credential_crypto.is_ciphertext(sealed):
                report["skipped"] += 1
                continue
            try:
                db.execute(
                    "UPDATE grape_t_plugin_credential_vault SET secret=? WHERE ref=?",
                    (sealed, ref))
            except Exception as e:
                report["errors"] += 1
                log.warning(
                    f"credential_vault: batch migration update failed ref={ref}"
                    f" error={type(e).__name__}")
                continue
            report["encrypted"] += 1
        if pending:
            db.commit()
    log.info(
        f"plugin_credential_vault migration scanned={report['scanned']}"
        f" pending={report['pending']} encrypted={report['encrypted']}"
        f" skipped={report['skipped']} errors={report['errors']}")
    return report


def handle_to_ref(handle: str) -> str:
    h = handle or ""
    if not h.startswith(HANDLE_PREFIX):
        return ""
    return h[len(HANDLE_PREFIX):].strip()


def is_handle(value: str) -> bool:
    return bool(handle_to_ref(value))