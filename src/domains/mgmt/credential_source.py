from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from src.kernel.config import log

SOURCE_EXISTING_KEY = "existing_api_key"
SOURCE_AK_SK_EXCHANGE = "ak_sk_exchange"
SOURCE_MISSING = "missing_source"

REASON_CREDENTIAL_MISSING = "credential_missing"
REASON_API_KEY_MISSING = "api_key_missing"
REASON_PROVIDER_NOT_FOUND = "provider_not_found"
REASON_EXCHANGE_UNAVAILABLE = "exchange_unavailable"


@dataclass
class CredentialRef:

    source: str = SOURCE_MISSING
    credential_id: int = 0
    provider_id: str = ""
    provider_platform: str = ""
    scope: str = ""
    api_key_available: bool = False
    reason: str = ""
    exchange: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"source": self.source, "credential_id": int(self.credential_id or 0),
                "provider_id": self.provider_id, "platform": self.provider_platform,
                "scope": self.scope, "api_key_available": bool(self.api_key_available),
                "reason": self.reason}



def provider_row(provider_id: str) -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {}
    from src.domains.mgmt.public import sandbox_provider_by_id
    return sandbox_provider_by_id(pid) or {}


def provider_for_credential(credential_id) -> dict:
    cid = int(credential_id or 0)
    if cid <= 0:
        return {}
    try:
        from src.domains.mgmt.public import sandbox_provider_by_credential
        row = sandbox_provider_by_credential(cid) or ()
    except Exception as e:
        log.warning(f"credential_source: provider row read failed (credential={cid}): {e}")
        return {}
    if not row:
        return {}
    return {"provider_id": str(row[0]), "api_key_present": bool((row[1] or "").strip())}


def credential_row(credential_id) -> dict:
    cid = int(credential_id or 0)
    if cid <= 0:
        return {}
    try:
        from src.domains.runtime.public import admin_runtime_credential_row
        return admin_runtime_credential_row(cid) or {}
    except Exception as e:
        log.warning(f"credential_source: credential row read failed (id={cid}): {e}")
        return {}


def credential_candidates(owner_name: str, platform: str, repo_key: str = "") -> list:
    owner = str(owner_name or "").strip()
    if not owner or not platform:
        return []
    try:
        from src.domains.runtime.public import (
            active_sandbox_credentials_personal,
            active_sandbox_credentials_repo,
        )
        repo = [(int(cid), "repo")
                for cid in (active_sandbox_credentials_repo(owner, platform) or [])]
        personal = [(int(cid), "personal")
                    for cid in (active_sandbox_credentials_personal(owner, platform) or [])]
    except Exception as e:
        log.warning(f"credential_source: candidate scan failed (owner={owner}): {e}")
        return []
    return repo + personal



@dataclass
class ResolutionContext:

    ref: CredentialRef
    user: dict = field(default_factory=dict)
    platform: str = ""
    repo_key: str = ""
    allow_exchange: bool = False
    exchange_spec: dict = field(default_factory=dict)
    exchange_fn: Callable | None = None
    provider_reader: Callable = provider_row
    credential_reader: Callable = credential_row
    candidates_reader: Callable = credential_candidates
    provider_for_credential_reader: Callable = provider_for_credential
    explicit_credential_id: int = 0
    candidates: list = field(default_factory=list)

    @property
    def is_global(self) -> bool:
        return (str(self.ref.scope or "") == "global"
                or any(str(s or "") == "global" for _cid, s in self.candidates))

    def missing(self, reason: str) -> CredentialRef:
        self.ref.source = SOURCE_MISSING
        self.ref.reason = reason
        return self.ref


class ExistingKeyStrategy:

    name = "existing_key"

    def resolve(self, ctx: ResolutionContext) -> CredentialRef | None:
        ref = ctx.ref
        explicit = int(ctx.explicit_credential_id or 0)

        if ref.provider_id:
            prow = ctx.provider_reader(ref.provider_id)
            if not prow:
                return ctx.missing(REASON_PROVIDER_NOT_FOUND)
            ref.provider_platform = str(prow.get("platform") or "")
            if not explicit:
                explicit = int(prow.get("runtime_credential_id") or 0)
            if prow.get("api_key_present"):
                ref.api_key_available = True
                ref.source = SOURCE_EXISTING_KEY
                ref.credential_id = 0
                if explicit:
                    crow = ctx.credential_reader(explicit)
                    if crow:
                        ref.credential_id = int(explicit)
                        ref.scope = str(crow.get("scope") or ref.scope or "")
                return ref
            ref.credential_id = int(explicit or 0)
            crow = ctx.credential_reader(explicit) if explicit else {}
            if not crow:
                return ctx.missing(REASON_CREDENTIAL_MISSING)
            ref.scope = str(crow.get("scope") or ref.scope or "")
            return ctx.missing(REASON_API_KEY_MISSING)

        if explicit:
            crow = ctx.credential_reader(explicit)
            if not crow:
                return ctx.missing(REASON_CREDENTIAL_MISSING)
            ref.credential_id = explicit
            ref.scope = str(crow.get("scope") or ref.scope or "")
            ctx.candidates = [(explicit, ref.scope)]
        else:
            ctx.candidates = ctx.candidates_reader(
                str(ctx.user.get("username") or ""), ctx.platform, ctx.repo_key)

        for cid, cand_scope in ctx.candidates:
            prow = ctx.provider_for_credential_reader(cid)
            if prow and prow.get("api_key_present"):
                ref.credential_id = int(cid)
                ref.provider_id = str(prow.get("provider_id") or "")
                ref.provider_platform = ctx.platform or ref.provider_platform
                ref.scope = str(cand_scope or ref.scope or "")
                ref.api_key_available = True
                ref.source = SOURCE_EXISTING_KEY
                return ref
        return None


class ExchangeStrategy:

    name = "exchange"

    def resolve(self, ctx: ResolutionContext) -> CredentialRef | None:
        if not ctx.allow_exchange or ctx.exchange_fn is None:
            return None
        if ctx.is_global:
            return None
        return ctx.exchange_fn(user=ctx.user, spec=dict(ctx.exchange_spec or {}),
                               ref=ctx.ref)


class MissingStrategy:

    name = "missing"

    def resolve(self, ctx: ResolutionContext) -> CredentialRef:
        reason = REASON_API_KEY_MISSING if ctx.candidates else REASON_CREDENTIAL_MISSING
        return ctx.missing(reason)


class CredentialSourceResolver:

    def __init__(self, *, provider_reader=None, credential_reader=None,
                 candidates_reader=None, provider_for_credential_reader=None,
                 strategies=None):
        self._provider = provider_reader or provider_row
        self._credential = credential_reader or credential_row
        self._candidates = candidates_reader or credential_candidates
        self._provider_for_credential = (
            provider_for_credential_reader or provider_for_credential)
        self.strategies = tuple(strategies or (
            ExistingKeyStrategy(), ExchangeStrategy(), MissingStrategy()))

    def resolve(self, *, scope: str = "", provider_id=None, credential_id=0,
                repo_key: str = "", user=None, allow_exchange: bool = False,
                exchange_spec: dict | None = None, exchange_fn=None,
                platform: str = "") -> CredentialRef:
        ctx = ResolutionContext(
            ref=CredentialRef(provider_id=str(provider_id or "").strip(),
                              scope=str(scope or "")),
            user=dict(user or {}),
            platform=platform,
            repo_key=repo_key,
            allow_exchange=allow_exchange,
            exchange_spec=dict(exchange_spec or {}),
            exchange_fn=exchange_fn,
            provider_reader=self._provider,
            credential_reader=self._credential,
            candidates_reader=self._candidates,
            provider_for_credential_reader=self._provider_for_credential,
            explicit_credential_id=int(credential_id or 0),
        )
        for strategy in self.strategies:
            ref = strategy.resolve(ctx)
            if ref is not None:
                return ref
        return ctx.missing(REASON_CREDENTIAL_MISSING)


def resolve_credential_source(*, scope: str = "", provider_id=None, credential_id=0,
                              repo_key: str = "", user=None, allow_exchange: bool = False,
                              exchange_spec: dict | None = None, exchange_fn=None,
                              platform: str = "",
                              provider_reader=None, credential_reader=None,
                              candidates_reader=None,
                              provider_for_credential_reader=None) -> CredentialRef:
    return CredentialSourceResolver(
        provider_reader=provider_reader,
        credential_reader=credential_reader,
        candidates_reader=candidates_reader,
        provider_for_credential_reader=provider_for_credential_reader,
    ).resolve(
        scope=scope, provider_id=provider_id, credential_id=credential_id,
        repo_key=repo_key, user=user, allow_exchange=allow_exchange,
        exchange_spec=exchange_spec, exchange_fn=exchange_fn, platform=platform)
