from __future__ import annotations

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.kernel.session_manager import db, db_lock

OV_PLUGIN_ID = "openviking"
OV_CRED_KEY = "ov_api_key"

_CELL_MANAGED_CREDENTIALS = {OV_CRED_KEY: OV_PLUGIN_ID}

_CELL_MANAGED_MARKERS = ("org_cell", "cell", "vault_cell", "true")

OV_CREDENTIAL_CELLS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_ov_credential_cells (
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    org_id     INTEGER NOT NULL DEFAULT 0,
    base_url   TEXT DEFAULT '',
    vault_ref  TEXT NOT NULL,                -- vault://cred/<ref> 的 ref（不含明文）
    created_by INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (user_id, org_id)
)
"""

OV_CREDENTIAL_REVOCATIONS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_ov_credential_cell_revocations (
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    org_id     INTEGER NOT NULL DEFAULT 0,
    revoked_by INTEGER DEFAULT 0,
    revoked_at TEXT DEFAULT (datetime('now')),
    UNIQUE (user_id, org_id)
)
"""


def _cell_name(org_id: int) -> str:
    return f"{OV_CRED_KEY}@org{org_id or 0}"


def _ensure_table() -> None:
    with db_lock:
        db.execute(OV_CREDENTIAL_CELLS_DDL)
        db.execute(OV_CREDENTIAL_REVOCATIONS_DDL)
        db.commit()


_ensure_table()


def is_cell_managed_credential(cred_key: str, cred_spec: dict | None = None) -> bool:
    if cred_spec:
        marker = str(cred_spec.get("managed") or "").strip().lower()
        if marker:
            return marker in _CELL_MANAGED_MARKERS
    return (cred_key or "") in _CELL_MANAGED_CREDENTIALS


def put_cell(admin_user_id: int, target_user_id: int, org_id: int,
             ov_api_key: str, base_url: str = "") -> dict:
    from src.domains.mgmt.auth.vault import CredentialVault
    key = (ov_api_key or "").strip()
    if not key:
        raise ValueError("ov_api_key 不能为空")
    handle = CredentialVault().put_secret(
        plugin_id=OV_PLUGIN_ID, name=_cell_name(org_id),
        secret=key, owner_id=str(target_user_id))
    ref = handle.rsplit("/", 1)[-1]
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_ov_credential_cells (id, user_id, org_id, base_url, vault_ref, created_by) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(user_id, org_id) DO UPDATE SET "
            "base_url=excluded.base_url, vault_ref=excluded.vault_ref, "
            "created_by=excluded.created_by, updated_at=datetime('now')",
            (uuid7_str(), target_user_id, org_id or 0, (base_url or "").strip(), ref, admin_user_id or 0))
        db.commit()
    log.info(f"ov_credential_cell: stored user={target_user_id} org={org_id} by={admin_user_id}")
    return {"user_id": target_user_id, "org_id": org_id or 0, "vault_ref": ref}


def revoke_cell(target_user_id: int, org_id: int, revoked_by: int = 0) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT vault_ref FROM grape_t_ov_credential_cells WHERE user_id=? AND org_id=?",
                  (target_user_id, org_id or 0))
        row = c.fetchone()
        if not row:
            return False
        ref = row[0]
        c.execute("DELETE FROM grape_t_ov_credential_cells WHERE user_id=? AND org_id=?",
                  (target_user_id, org_id or 0))
        c.execute("DELETE FROM grape_t_plugin_credential_vault WHERE ref=?", (ref,))
        c.execute(
            "INSERT INTO grape_t_ov_credential_cell_revocations (id, user_id, org_id, revoked_by) "
            "VALUES (?,?,?,?) ON CONFLICT(user_id, org_id) DO UPDATE SET "
            "revoked_by=excluded.revoked_by, revoked_at=datetime('now')",
            (uuid7_str(), target_user_id, org_id or 0, revoked_by or 0))
        db.commit()
    log.info(f"ov_credential_cell: revoked user={target_user_id} org={org_id} by={revoked_by}")
    return True


def has_revoked_cell(user_id: int) -> bool:
    if not str(user_id or "").strip():
        return False
    with db_lock:
        row = db.cursor().execute(
            "SELECT 1 FROM grape_t_ov_credential_cell_revocations WHERE user_id=? LIMIT 1",
            (user_id,)).fetchone()
    return bool(row)


def resolve_cell(user_id: int, org_id: int | None = None) -> dict | None:
    if not str(user_id or "").strip():
        return None
    with db_lock:
        c = db.cursor()
        if org_id is not None:
            c.execute("SELECT vault_ref, base_url FROM grape_t_ov_credential_cells "
                      "WHERE user_id=? AND org_id=?", (user_id, org_id or 0))
        else:
            c.execute("SELECT vault_ref, base_url FROM grape_t_ov_credential_cells "
                      "WHERE user_id=? ORDER BY updated_at DESC, id DESC LIMIT 1", (user_id,))
        row = c.fetchone()
    if not row:
        return None
    ref, base_url = row[0], row[1] or ""
    from src.domains.mgmt.auth.vault import CredentialVault
    secret = CredentialVault().get_secret(
        f"vault://cred/{ref}", expected_owner_id=str(user_id),
        expected_plugin_id=OV_PLUGIN_ID)
    if not secret:
        return None
    return {"secret": secret, "base_url": base_url}


def list_cells(org_id: int) -> list[dict]:
    with db_lock:
        rows = db.cursor().execute(
            "SELECT cells.user_id, cells.org_id, cells.base_url, cells.created_at, "
            "cells.updated_at, acc.username, vault.ref IS NOT NULL "
            "FROM grape_t_ov_credential_cells cells "
            "LEFT JOIN grape_accounts acc ON acc.id = cells.user_id "
            "LEFT JOIN grape_t_plugin_credential_vault vault ON vault.ref = cells.vault_ref "
            "WHERE cells.org_id=? ORDER BY cells.user_id",
            (org_id,)).fetchall()
    out = []
    for uid, oid, base_url, created, updated, username, has_secret in rows or []:
        out.append({
            "user_id": uid,
            "username": username or "",
            "org_id": oid,
            "base_url": base_url,
            "has_secret": bool(has_secret),
            "created_at": created,
            "updated_at": updated,
        })
    return out
