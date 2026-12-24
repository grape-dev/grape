from __future__ import annotations

from typing import Any


def _rt():
    from src.domains.runtime import public as rt

    return rt


def list_runtime_credentials(org_id: str = "", personal_org: bool = True) -> list[dict[str, Any]]:
    return _rt().list_runtime_credentials(org_id, personal_org)


def credential_scope_owner(cred_id) -> "tuple | None":
    return _rt().credential_scope_owner(cred_id)


def credential_scope_owners(cred_ids) -> "dict[int, tuple]":
    return _rt().credential_scope_owners(cred_ids)


def admin_runtime_credential_row(cid: int) -> "dict | None":
    return _rt().admin_runtime_credential_row(cid)


def admin_update_runtime_credential_name(cid: int, name: str) -> int:
    return _rt().admin_update_runtime_credential_name(cid, name)


def admin_reissue_runtime_credential(cid: int, token_hash: str,
                                     reset_device: bool = False) -> int:
    return _rt().admin_reissue_runtime_credential(cid, token_hash, reset_device)


def admin_set_runtime_credential_status(cid: int, status: str) -> int:
    return _rt().admin_set_runtime_credential_status(cid, status)


def admin_reset_runtime_credential_device(cid: int) -> int:
    return _rt().admin_reset_runtime_credential_device(cid)


def delete_runtime_credential(cid: str) -> int:
    return _rt().delete_runtime_credential(cid)
