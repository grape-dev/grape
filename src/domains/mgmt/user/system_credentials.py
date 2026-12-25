from __future__ import annotations

from src.kernel.config import log



def _require_admin(operator_id: int) -> None:
    from src.domains.mgmt.admin.db import get_admin_token_version
    if not operator_id or operator_id <= 0:
        raise PermissionError(
            f"grape_t_system_credentials write requires admin identity, got operator_id={operator_id}")
    ver = get_admin_token_version(operator_id)
    if ver < 0:
        raise PermissionError(
            f"operator_id={operator_id} is not an admin account (fail-closed)")


def _fingerprint(value: str) -> str:
    v = value or ""
    return v[-4:] if len(v) >= 4 else v


def _audit(event_type: str, operator_id: int, cred_type: str,
           detail_extra: dict | None = None) -> None:
    from src.domains.mgmt.auth import audit as auth_audit
    try:
        auth_audit.log_audit(event_type, operator_id=operator_id,
                             detail={"scope_type": "system", "cred_type": cred_type,
                                     **(detail_extra or {})})
    except Exception as e:
        log.warning(f"grape_t_system_credentials audit failed ({event_type}): {e}")


def _check_type(cred_type: str) -> None:
    from src.domains.mgmt.user.credential_registry import lookup
    spec = lookup(cred_type)
    if spec is None:
        raise ValueError(f"unknown system credential type: {cred_type!r} "
                         f"(registry: add spec first)")
    if spec.scope != "system":
        raise ValueError(f"credential type {cred_type!r} belongs to scope="
                         f"{spec.scope!r}, not 'system' (分域互斥，UC42⑤)")


def _encrypt_value(cred_type: str, value) -> str:
    import json
    from src.domains.mgmt.user.credential_registry import validate_fields
    if isinstance(value, dict):
        ok, missing = validate_fields(cred_type, value)
        if not ok:
            raise ValueError(f"{cred_type} missing required fields: {missing}")
        plaintext = json.dumps(value, ensure_ascii=False)
    else:
        plaintext = str(value)
    from src.domains.mgmt.auth.credential_crypto import encrypt
    return encrypt(plaintext)


def _decrypt_value(cred_type: str, cipher: str):
    import json
    from src.domains.mgmt.auth.credential_crypto import decrypt
    plaintext = decrypt(cipher)
    from src.domains.mgmt.user.credential_registry import lookup
    spec = lookup(cred_type)
    if spec is not None and spec.fields:
        try:
            return json.loads(plaintext)
        except (ValueError, TypeError):
            return plaintext
    return plaintext



def create(cred_type: str, value, operator_id: int,
           scope_type: str = "system", scope_id: str = "") -> str:
    _check_type(cred_type)
    _require_admin(operator_id)
    cipher = _encrypt_value(cred_type, value)
    from src.kernel.persistence.dto import SystemCredentialDTO
    from src.kernel.persistence.repositories import system_credential_repository as repo
    from src.kernel.persistence.uow import uow
    try:
        with uow() as session:
            if repo.get(session, scope_type, scope_id, cred_type) is not None:
                raise ValueError(
                    f"system credential already exists: {cred_type!r} "
                    f"(use update() to rotate)")
            row_id = repo.insert(session, scope_type, scope_id, cred_type, cipher)
    except ValueError:
        raise
    except Exception as e:
        if "UNIQUE" in str(e) or "Duplicate" in str(e):
            raise ValueError(f"system credential already exists: {cred_type!r}")
        raise
    fp = _fingerprint(value if isinstance(value, str) else json_like_fingerprint(value))
    _audit("system_credential_create", operator_id, cred_type,
           {"value_fp": fp, "credential_id": row_id})
    log.info(f"grape_t_system_credentials created: type={cred_type} operator={operator_id}")
    return row_id


def json_like_fingerprint(value) -> str:
    import json
    try:
        return _fingerprint(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError):
        return _fingerprint(str(value))


def update(cred_type: str, value, operator_id: int,
           scope_type: str = "system", scope_id: str = "") -> str:
    _check_type(cred_type)
    _require_admin(operator_id)
    cipher = _encrypt_value(cred_type, value)
    from src.kernel.persistence.repositories import system_credential_repository as repo
    from src.kernel.persistence.uow import uow
    with uow() as session:
        old = repo.get(session, scope_type, scope_id, cred_type)
        if old is None:
            raise ValueError(f"system credential not found: {cred_type!r} "
                             f"(use create() first)")
        old_id = old.id
        ok = repo.update_value(session, scope_type, scope_id, cred_type, cipher)
        assert ok, "row vanished between get and update (unexpected)"
    _audit("system_credential_update", operator_id, cred_type,
           {"old_value_fp": _fingerprint(old.value if False else ""),
            "value_fp": _fingerprint(value if isinstance(value, str)
                                     else json_like_fingerprint(value)),
            "credential_id": old_id})
    log.info(f"grape_t_system_credentials updated: type={cred_type} operator={operator_id}")
    return old_id


def delete(cred_type: str, operator_id: int,
           scope_type: str = "system", scope_id: str = "") -> bool:
    _check_type(cred_type)
    _require_admin(operator_id)
    from src.kernel.persistence.repositories import system_credential_repository as repo
    from src.kernel.persistence.uow import uow
    with uow() as session:
        existed = repo.delete(session, scope_type, scope_id, cred_type)
    if existed:
        _audit("system_credential_delete", operator_id, cred_type,
               {"scope_id": scope_id})
        log.info(f"grape_t_system_credentials deleted: type={cred_type} operator={operator_id}")
    return existed



def get(cred_type: str, scope_type: str = "system", scope_id: str = ""):
    _check_type(cred_type)
    from src.kernel.persistence.dto import SystemCredentialDTO
    from src.kernel.persistence.repositories import system_credential_repository as repo
    from src.kernel.persistence.uow import uow
    with uow() as session:
        m = repo.get(session, scope_type, scope_id, cred_type)
        if m is None:
            return None
        return SystemCredentialDTO(
            id=m.id, scope_type=m.scope_type, scope_id=m.scope_id,
            cred_type=m.cred_type, value=_decrypt_value(cred_type, m.value),
            created_at=m.created_at, updated_at=m.updated_at)


def list_by_type(cred_type: str) -> list:
    _check_type(cred_type)
    from src.kernel.persistence.dto import SystemCredentialDTO
    from src.kernel.persistence.repositories import system_credential_repository as repo
    from src.kernel.persistence.uow import uow
    with uow() as session:
        rows = repo.list_by_type(session, cred_type)
        return [SystemCredentialDTO(
            id=m.id, scope_type=m.scope_type, scope_id=m.scope_id,
            cred_type=m.cred_type, value=_decrypt_value(cred_type, m.value),
            created_at=m.created_at, updated_at=m.updated_at) for m in rows]


def use(cred_type: str, actor_id: int = 0, executor_context: str = "",
        scope_type: str = "system", scope_id: str = ""):
    from src.kernel.persistence.dto import SystemCredentialDTO
    from src.kernel.persistence.repositories import system_credential_repository as repo
    from src.kernel.persistence.uow import uow
    with uow() as session:
        m = repo.get(session, scope_type, scope_id, cred_type)
        if m is None:
            return None
        plain = _decrypt_value(cred_type, m.value)
        dto = SystemCredentialDTO(
            id=m.id, scope_type=m.scope_type, scope_id=m.scope_id,
            cred_type=m.cred_type, value=plain,
            created_at=m.created_at, updated_at=m.updated_at)
    try:
        from src.kernel.persistence.credential_usage_log import log_usage
        log_usage(dto.id, user_id=0,
                  credential_kind="system_credentials",
                  initiating_actor_id=actor_id,
                  executor_context=executor_context or "use",
                  operation=f"system_cred_use:{cred_type}")
    except Exception as e:
        log.warning(f"grape_t_system_credentials usage audit failed: {e}")
    return dto



_ENV_FALLBACKS = {
    "vlm_api_key": ("VLM_API_KEY", None),
    "obs_aksk": (None, {"ak": "OBS_ACCESS_KEY", "sk": "OBS_SECRET_KEY"}),
    "resend_api_key": ("RESEND_API_KEY", None),
    "admin_beta_api_key": ("ADMIN_BETA_APPLY_API_KEY", None),
}


def resolve(cred_type: str, actor_id: int = 0, executor_context: str = ""):
    dto = use(cred_type, actor_id=actor_id, executor_context=executor_context or "resolve")
    if dto is not None:
        return dto.value
    fb = _ENV_FALLBACKS.get(cred_type)
    if fb is None:
        return None
    env_single, env_map = fb
    import os
    if env_single:
        return os.environ.get(env_single, "") or None
    if env_map:
        out = {k: os.environ.get(v, "") for k, v in env_map.items()}
        return out if any(out.values()) else None
    return None
