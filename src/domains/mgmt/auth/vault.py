from __future__ import annotations

import uuid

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
                    (secret, plugin_id, name, owner_id))
            else:
                ref = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO grape_t_plugin_credential_vault (id, ref, plugin_id, name,"
                    " secret, owner_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (uuid7_str(), ref, plugin_id, name, secret, owner_id))
            db.commit()
        log.info(f"credential_vault: secret stored plugin={plugin_id}"
                 f" name={name} owner={owner_id or '-'}")
        return HANDLE_PREFIX + ref

    def get_secret(self, handle: str) -> str | None:
        ref = handle_to_ref(handle)
        if not ref:
            return None
        with db_lock:
            cur = db.execute(
                "SELECT secret FROM grape_t_plugin_credential_vault WHERE ref=?", (ref,))
            row = cur.fetchone()
        if row is None:
            return None
        return row[0]


def handle_to_ref(handle: str) -> str:
    h = handle or ""
    if not h.startswith(HANDLE_PREFIX):
        return ""
    return h[len(HANDLE_PREFIX):].strip()


def is_handle(value: str) -> bool:
    return bool(handle_to_ref(value))
