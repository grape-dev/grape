from __future__ import annotations

from dataclasses import dataclass

from src.kernel.config import log
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens
from src.kernel.ports.vcs_provider import VCSProviderPort


@dataclass
class CredentialResolution:
    ok: bool
    token: str = ""
    source: str = ""
    login: str = ""
    error_code: str = ""
    level: str = ""
    degraded: "tuple[str, ...]" = ()


_SOURCE_TO_LEVEL = {"rc": "repo_bot", "global": "global_bot", "user": "user"}


def resolve_credential_detailed(repo_key: str, provider: "VCSProviderPort | None" = None,
                                probe: bool = False) -> "CredentialResolution | None":
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key or "")
    if not rk:
        return None
    if provider is None:
        from src.kernel.token_resolver import create_provider_from_repo_key
        provider = create_provider_from_repo_key(rk)
    p_name = provider.provider_name
    from src.kernel.credential_errors import CredentialErrorCode

    _degraded: list[str] = []
    _decrypt_failed = False
    _marked_expired = False

    def _note(layer: str, reason: str) -> None:
        _degraded.append(f"{layer}:{reason}")
        log.warning(f"credential resolve degraded: repo={rk} provider={p_name} "
                    f"layer={layer} reason={reason}")

    def _fail(code: str) -> "CredentialResolution":
        log.info(f"credential resolve failed: repo={rk} provider={p_name} "
                 f"error_code={code} degraded={list(_degraded)}")
        return CredentialResolution(ok=False, error_code=code,
                                    degraded=tuple(_degraded))

    def _try_hit(token: str, source: str) -> "CredentialResolution | None":
        log.info(f"credential resolve: repo={rk} provider={p_name} source={source}")
        _res = CredentialResolution(ok=True, token=token, source=source,
                                    level=_SOURCE_TO_LEVEL.get(source, ""))
        if not probe:
            _res.degraded = tuple(_degraded)
            return _res
        _probed = _probe_credential_token(_res, provider)
        if _probed.ok:
            _probed.degraded = tuple(_degraded)
            return _probed
        if _probed.error_code == CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value:
            _note(source, "rejected_upstream")
            return None
        _probed.degraded = tuple(_degraded)
        return _probed

    _path_b = False
    _get_host_uid = None
    try:
        from src.domains.mgmt.user.db import get_host_user_id as _get_host_uid
        _path_b = str(_get_host_uid(rk) or "") not in ("", "0")
    except Exception:
        _path_b = False

    from src.domains.mgmt.auth.credential_crypto import decrypt as _crypto_decrypt

    if not _path_b:
        try:
            from src.domains.insight import public as _insight_public
            raw_rc = _insight_public.repo_credential_value(rk, "bot")
        except Exception as e:
            log.warning(f"resolve_credential_detailed: rc read failed repo={rk}: {e}")
            raw_rc = ""
        _rc_legacy = False
        if not raw_rc:
            try:
                _field = ""
                try:
                    _field = getattr(provider, "token_storage_field", lambda: "")() or ""
                except Exception:
                    _field = ""
                if _field:
                    _legacy_raw = _repos.repo_bot_token_from_legacy_column_any(rk, _field)
                    if _legacy_raw:
                        raw_rc = _legacy_raw
                        _rc_legacy = True
                        log.info(f"credential resolve: repo={rk} provider={p_name} "
                                 f"source=rc(legacy column)")
            except Exception as e:
                log.warning(f"resolve_credential_detailed: legacy rc read failed "
                            f"repo={rk}: {type(e).__name__}")
        if raw_rc:
            try:
                _tok = (_tokens.repo_secret_decrypt(raw_rc) if _rc_legacy
                        else _crypto_decrypt(raw_rc))
            except Exception as e:
                log.warning(f"credential resolve: rc decrypt failed repo={rk}: "
                            f"err_type={type(e).__name__}")
                _decrypt_failed = True
                _note("rc", "decrypt_failed")
                _tok = ""
            if _tok:
                try:
                    from src.domains.mgmt.public import repo_bot_token_status_any
                    from src.domains.mgmt.user.credential_health import BOT_STATUS_INACTIVE
                    if repo_bot_token_status_any(rk).strip().lower() in BOT_STATUS_INACTIVE:
                        log.info(f"credential resolve: rc token marked inactive "
                                 f"(expired/denied/invalid), skip repo={rk}")
                        _marked_expired = True
                        _note("rc", "marked_expired")
                        _tok = ""
                except Exception as e:
                    log.warning(f"credential resolve: rc status check failed "
                                f"repo={rk}: err_type={type(e).__name__}")
                if _tok:
                    _res = _try_hit(_tok, "rc")
                    if _res is not None:
                        return _res

    if not _path_b:
        try:
            from src.domains.mgmt.user.db import (get_global_bot_token_for,
                                                  global_bot_token_decrypt_failed)
            _gtok = get_global_bot_token_for(p_name)
            _g_expired = False
            try:
                _status_key = provider.global_bot_status_meta_key()
                from src.domains.mgmt.user.db import get_meta_value
                _g_expired = bool(_status_key) and get_meta_value(_status_key) == "expired"
            except Exception:
                _g_expired = False
            if _gtok and not _g_expired:
                _res = _try_hit(_gtok, "global")
                if _res is not None:
                    return _res
            elif _gtok and _g_expired:
                _marked_expired = True
                _note("global", "marked_expired")
            elif (not _gtok) and global_bot_token_decrypt_failed(p_name):
                log.warning(f"credential resolve: global bot ciphertext decrypt "
                            f"failed provider={p_name}")
                _decrypt_failed = True
                _note("global", "decrypt_failed")
        except Exception as e:
            log.warning(f"resolve_credential_detailed: global read failed repo={rk}: {e}")

    try:
        _host_uid = str(_get_host_uid(rk) or "") if _get_host_uid else ""
        if _host_uid not in ("", "0"):
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
            _acc = get_grape_account_by_id(_host_uid)
            if _acc:
                from src.domains.mgmt.public import stored_access_token_any
                raw_user = stored_access_token_any(_acc["id"], p_name)
                if raw_user:
                    try:
                        _utok = _crypto_decrypt(raw_user)
                    except Exception as e:
                        log.warning(f"credential resolve: user identity decrypt "
                                    f"failed repo={rk}: err_type={type(e).__name__}")
                        _decrypt_failed = True
                        _note("user", "decrypt_failed")
                        _utok = ""
                    if _utok:
                        _res = _try_hit(_utok, "user")
                        if _res is not None:
                            return _res
    except Exception as e:
        log.warning(f"resolve_credential_detailed: user layer failed repo={rk}: {e}")

    if (any(d.endswith(":rejected_upstream") for d in _degraded)
            or _marked_expired):
        return _fail(CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value)
    if _decrypt_failed:
        return _fail(CredentialErrorCode.TOKEN_DECRYPT_FAILED.value)
    return _fail(CredentialErrorCode.TOKEN_MISSING.value)


def _probe_credential_token(resolution: "CredentialResolution",
                            provider: "VCSProviderPort") -> "CredentialResolution":
    if not resolution or not resolution.ok or not resolution.token:
        return resolution
    from src.kernel.credential_errors import CredentialErrorCode
    try:
        _info = provider.verify_token(resolution.token)
        _login = (_info.get("login") or "") if isinstance(_info, dict) else ""
        if _login:
            resolution.login = _login
        return resolution
    except Exception as e:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        http_code = extract_http_status_from_exc(e)
        if http_code == 401:
            log.info(f"credential probe: upstream rejected token (401) "
                     f"source={resolution.source}")
            return CredentialResolution(ok=False,
                                        error_code=CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value)
        log.warning(f"credential probe: non-401 error, keep token: "
                    f"source={resolution.source} status={http_code} "
                    f"err_type={type(e).__name__}")
        return resolution
