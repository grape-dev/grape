
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

from src.kernel.config import log


ERROR_DECRYPT_FAILED = "credential_decrypt_failed"

SOURCE_TABLE = "table"
SOURCE_META = "meta"


_TABLE_COLUMNS = {
    "client_id": "client_id_enc",
    "client_secret": "client_secret_enc",
}


class CredentialDecryptError(RuntimeError):

    code = ERROR_DECRYPT_FAILED

    def __init__(self, provider: str, field: str = "", reason: str = ""):
        self.provider = provider
        self.field = field
        self.column = _TABLE_COLUMNS.get(field, "")
        self.reason = reason
        super().__init__(
            f"{self.code}: provider={provider} field={field} "
            f"column={self.column or '-'} reason={reason or 'unknown'}")


@dataclass(frozen=True)
class Credential:

    value: str = ""
    source: str = ""
    error: str = ""
    field: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def present(self) -> bool:
        return bool(self.value)




_ALERT_WINDOW_S = 300.0
_alert_seen: "dict[tuple[str, str, str], float]" = {}


def _kid_of(blob: str) -> str:
    parts = str(blob or "").split(":", 2)
    return parts[0] if len(parts) == 3 else ""


def alert_decrypt_failed(provider: str, field: str, kid: str, err: Exception) -> None:
    key = (str(provider), str(field), str(kid))
    now = time.time()
    if now - _alert_seen.get(key, 0.0) < _ALERT_WINDOW_S:
        return
    _alert_seen[key] = now
    log.error("credential_decrypt_failed provider=%s field=%s kid=%s err=%s: %s",
              provider, field, kid, type(err).__name__, err)
    try:
        from src.domains.mgmt.auth.audit import log_audit

        log_audit(
            "credential_decrypt_failed",
            detail={
                "provider": str(provider),
                "field": str(field),
                "column": _TABLE_COLUMNS.get(field, ""),
                "kid": str(kid),
                "error": f"{type(err).__name__}: {err}",
                
                "source": "grape_t_oauth_channels",
            },
        )
    except Exception as e:  
        log.warning("credential_decrypt_failed audit event failed: %s", e)


class CredentialSource(ABC):

    name = "abstract"

    @abstractmethod
    def resolve(self, provider: str, field: str) -> Credential:
        ...

    def identity(self, provider: str) -> Credential:
        return self.resolve(provider, "client_id")

    def secret(self, provider: str) -> Credential:
        return self.resolve(provider, "client_secret")


class TableCredentialSource(CredentialSource):

    name = SOURCE_TABLE

    def _blob(self, provider: str, field: str) -> "str | None":
        column = _TABLE_COLUMNS.get(field)
        if not column:
            return None
        try:
            from src.domains.platform.public import is_table_backed

            if not is_table_backed():
                return None
            from sqlalchemy.orm import Session

            from src.kernel.persistence.engine import get_engine
            from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

            with Session(get_engine()) as s:
                row = OAuthChannelRepo.get(s, str(provider))
        except Exception as e:
            
            log.warning("credential table read failed (%s.%s), treat as not-migrated: %s",
                        provider, column, e)
            return None
        if row is None:
            return None
        return getattr(row, column, "") or ""

    def resolve(self, provider: str, field: str) -> Credential:
        blob = self._blob(provider, field)
        if not blob:
            return Credential(field=field)  
        from src.domains.mgmt.auth.credential_crypto import decrypt

        try:
            return Credential(value=decrypt(blob) or "", source=SOURCE_TABLE, field=field)
        except Exception as e:
            alert_decrypt_failed(provider, field, _kid_of(blob), e)
            return Credential(error=ERROR_DECRYPT_FAILED, field=field)


class MetaCredentialSource(CredentialSource):

    name = SOURCE_META

    def resolve(self, provider: str, field: str) -> Credential:
        if field not in _TABLE_COLUMNS:
            return Credential(field=field)
        from src.domains.mgmt.user.db import get_meta_value

        val = (get_meta_value(f"oauth_{provider}_{field}") or "").strip()
        return Credential(value=val, source=SOURCE_META if val else "", field=field)


class ProviderCredentialSource(CredentialSource):

    name = "provider"

    def __init__(self, table: "CredentialSource | None" = None,
                 legacy: "CredentialSource | None" = None):
        self.table = table or TableCredentialSource()
        self.legacy = legacy if legacy is not None else MetaCredentialSource()

    def pair(self, provider: str) -> "tuple[Credential, Credential]":
        cid = self.table.identity(provider)
        sec = self.table.secret(provider)
        if cid.error or sec.error:
            err = cid.error or sec.error
            return (Credential(error=err, field="client_id"),
                    Credential(error=err, field="client_secret"))
        if cid.present or sec.present:
            if not (cid.present and sec.present):
                log.warning("oauth channel credential 半配置 provider=%s "
                            "(client_id=%s, client_secret=%s): 不从 meta 补齐（混源=用错凭据）",
                            provider, cid.present, sec.present)
            return cid, sec
        return self.legacy.identity(provider), self.legacy.secret(provider)

    def resolve(self, provider: str, field: str) -> Credential:
        cid, sec = self.pair(provider)
        return cid if field == "client_id" else sec

    def configured(self, provider: str) -> bool:
        cid, _sec = self.pair(provider)
        return cid.present



provider_credentials = ProviderCredentialSource()


def configured_from_row(provider: str, cid_enc: str, sec_enc: str) -> bool:
    if not cid_enc and not sec_enc:
        return provider_credentials.configured(provider)
    from src.domains.mgmt.auth.credential_crypto import decrypt
    try:
        cid = decrypt(cid_enc) if cid_enc else ""
    except Exception as e:
        alert_decrypt_failed(provider, "client_id", _kid_of(cid_enc), e)
        return False
    if sec_enc:
        try:
            decrypt(sec_enc)
        except Exception as e:
            alert_decrypt_failed(provider, "client_secret", _kid_of(sec_enc), e)
            return False
    return bool(cid)