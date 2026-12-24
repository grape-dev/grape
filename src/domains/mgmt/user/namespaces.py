from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = [
    "NamespaceRef",
    "compose_namespaces",
    "namespace_from_org_row",
    "personal_namespace",
    "NamespaceNotVisible",
    "NamespaceLister",
    "KIND_PERSONAL",
    "KIND_ORG",
    "KIND_UNKNOWN",
    "listable_providers",
    "list_org_namespaces",
    "list_namespaces",
    "namespace_paths",
    "assert_owner_visible",
]

KIND_PERSONAL = "personal"
KIND_ORG = "org"
KIND_UNKNOWN = "unknown"

_PERSONAL_KINDS = frozenset({KIND_PERSONAL, "user"})
_ORG_KINDS = frozenset({KIND_ORG, "group"})


def classify_namespace_kind(raw_kind: str | None) -> str:
    kind = str(raw_kind or "").strip().lower()
    if kind in _PERSONAL_KINDS:
        return KIND_PERSONAL
    if kind in _ORG_KINDS:
        return KIND_ORG
    return KIND_UNKNOWN


@dataclass(frozen=True)
class NamespaceRef:

    provider: str
    path: str
    name: str
    avatar_url: str = ""
    kind: str = KIND_ORG

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", classify_namespace_kind(self.kind))

    @property
    def is_personal(self) -> bool:
        return self.kind == KIND_PERSONAL

    @property
    def is_org(self) -> bool:
        return self.kind == KIND_ORG

    def as_payload(self) -> dict[str, Any]:
        return {
            "login": self.path,
            "name": self.name or self.path,
            "avatar_url": self.avatar_url,
            "type": self.kind,
        }


class NamespaceNotVisible(ValueError):
    pass


@runtime_checkable
class NamespaceLister(Protocol):

    provider: str

    def list_orgs(self, token: str) -> list[NamespaceRef]:
        ...


class _FetcherLister:

    def __init__(self, provider: str, fetcher) -> None:
        self.provider = provider
        self._fetcher = fetcher

    def list_orgs(self, token: str) -> list[NamespaceRef]:
        return [
            NamespaceRef(provider=self.provider,
                         path=str((row or {}).get("login") or "").strip(),
                         name=str((row or {}).get("name") or ""),
                         avatar_url=str((row or {}).get("avatar_url") or ""),
                         kind=KIND_ORG)
            for row in (self._fetcher(token) or [])
            if str((row or {}).get("login") or "").strip()
        ]


class _CardSpacesLister:

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def list_orgs(self, token: str) -> list[NamespaceRef]:
        from src.domains.mgmt.vcs import create_provider

        spaces = create_provider(self.provider).list_create_spaces(token) or []
        return [
            NamespaceRef(provider=self.provider,
                         path=str((row or {}).get("path") or "").strip(),
                         name=str((row or {}).get("name") or ""),
                         kind=KIND_ORG)
            for row in spaces
            if str((row or {}).get("path") or "").strip()
        ]


class _GiteeUserOrgsLister:

    provider = "gitee"

    def list_orgs(self, token: str) -> list[NamespaceRef]:
        from src.domains.mgmt.vcs import create_provider

        http = getattr(create_provider(self.provider), "_http", None)
        if http is None:
            return []
        rows = http("GET", "/user/orgs?per_page=100", token) or []
        if not isinstance(rows, list):
            return []
        return [
            NamespaceRef(provider=self.provider,
                         path=str((row or {}).get("login") or (row or {}).get("path") or "").strip(),
                         name=str((row or {}).get("name") or ""),
                         avatar_url=str((row or {}).get("avatar_url") or ""),
                         kind=KIND_ORG)
            for row in rows
            if str((row or {}).get("login") or (row or {}).get("path") or "").strip()
        ]


def _registry() -> dict[str, NamespaceLister]:
    from src.domains.mgmt.user.repo_manager import fetch_github_orgs, fetch_user_orgs

    registry: dict[str, NamespaceLister] = {
        "gitcode": _FetcherLister("gitcode", lambda tok: fetch_user_orgs(tok, admin_only=True)),
        "github": _FetcherLister("github", lambda tok: fetch_github_orgs(tok, admin_only=True)),
        "gitlab": _CardSpacesLister("gitlab"),
        "gitee": _GiteeUserOrgsLister(),
    }
    for provider in _instance_card_providers():
        if provider not in registry:
            registry[provider] = _CardSpacesLister(provider)
    return registry


def _instance_card_providers() -> list[str]:
    try:
        from src.kernel.ports import vcs_cards

        providers = list(vcs_cards.list_vcs_platforms() or [])
    except Exception:
        return []
    out: list[str] = []
    for provider in providers:
        if provider in ("gitcode", "github", "gitlab", "gitee"):
            continue
        try:
            card = vcs_cards.get_platform_card(provider)
        except Exception as card_err:
            from src.kernel.config import log as _log
            _log.debug(f"instance providers: card lookup failed for {provider}: {card_err}")
            continue
        if card is not None and str(getattr(card, "dialect", "") or "") == "gitlab":
            out.append(provider)
    return out


def listable_providers() -> list[str]:
    return sorted(_registry())


def list_org_namespaces(provider: str, token: str) -> list[NamespaceRef]:
    lister = _registry().get(str(provider or "").lower())
    if lister is None or not token:
        return []
    return lister.list_orgs(token)


def personal_namespace(provider: str, account: Mapping[str, Any] | None) -> NamespaceRef | None:
    login = str((account or {}).get("login") or "").strip()
    if not login:
        return None
    return NamespaceRef(
        provider=provider, path=login,
        name=str((account or {}).get("name") or login),
        avatar_url=str((account or {}).get("avatar_url") or ""),
        kind=KIND_PERSONAL,
    )


def namespace_from_org_row(provider: str, row: Mapping[str, Any] | None) -> NamespaceRef | None:
    raw = row or {}
    path = str(raw.get("login") or raw.get("path") or raw.get("full_path") or "").strip()
    if not path:
        return None
    return NamespaceRef(provider=provider, path=path,
                        name=str(raw.get("name") or path),
                        avatar_url=str(raw.get("avatar_url") or ""),
                        kind=KIND_ORG)


def compose_namespaces(provider: str, account: Mapping[str, Any] | None,
                       org_rows: list[Mapping[str, Any]] | None) -> list[NamespaceRef]:
    refs: list[NamespaceRef] = []
    personal = personal_namespace(provider, account)
    if personal is not None:
        refs.append(personal)
    for row in (org_rows or []):
        ref = namespace_from_org_row(provider, row)
        if ref is not None and all(r.path != ref.path for r in refs):
            refs.append(ref)
    return refs


def platform_login(provider: str, token: str) -> str:
    try:
        from src.domains.mgmt.vcs import create_provider

        info = create_provider(provider).verify_token(token) or {}
        if isinstance(info, dict):
            return str(info.get("login") or info.get("username") or "").strip()
    except Exception:
        return ""
    return ""


def list_namespaces(provider: str, token: str, account: Mapping[str, Any] | None = None) -> list[NamespaceRef]:
    org_rows = [ref.as_payload() for ref in list_org_namespaces(provider, token)]
    acct = dict(account or {})
    verified = platform_login(provider, token)
    if verified:
        acct["login"] = verified
    return compose_namespaces(provider, acct, org_rows)


_NS_TTL_SECONDS = 30

def _ns_cache():
    from src.kernel.ttl_cache import TTLCache
    global _NS_CACHE
    if _NS_CACHE is None:
        _NS_CACHE = TTLCache("user_namespace_paths", lambda: _NS_TTL_SECONDS)
    return _NS_CACHE

_NS_CACHE = None


def _ns_cache_key(provider: str, token: str, account: Mapping[str, Any] | None) -> str:
    import hashlib
    acct = str((account or {}).get("login") or (account or {}).get("username") or "")
    return f"{provider}|{hashlib.sha256(str(token or '').encode()).hexdigest()[:16]}|{acct}"


def reset_namespace_cache() -> None:
    global _NS_CACHE
    if _NS_CACHE is not None:
        _NS_CACHE = None


def namespace_paths(provider: str, token: str, account: Mapping[str, Any] | None = None) -> set[str]:
    key = _ns_cache_key(provider, token, account)
    cached = _ns_cache().get(key)
    if cached is not None:
        return set(cached)
    paths = {ref.path for ref in list_namespaces(provider, token, account) if ref.path}
    _ns_cache().set(key, paths)
    return paths


def _is_gitlab_dialect(provider: str) -> bool:
    try:
        from src.domains.runtime.public import get_platform_card as _gpc
        card = _gpc(provider)
        return bool(card is not None and getattr(card, "dialect", "") == "gitlab")
    except Exception as e:
        from src.kernel.config import log as _log
        _log.debug(f"_is_gitlab_dialect({provider}) failed: {e}")
        return False


def assert_owner_visible(provider: str, token: str, owner: str,
                         account: Mapping[str, Any] | None = None) -> None:
    wanted = str(owner or "").strip()
    if not wanted:
        return
    visible = namespace_paths(provider, token, account)
    if wanted in visible:
        return
    if "/" in wanted and _is_gitlab_dialect(provider):
        try:
            from src.domains.mgmt.vcs import create_provider as _cp
            if _cp(provider).resolve_namespace(token, wanted):
                return
        except Exception as e:
            from src.kernel.config import log as _log
            _log.debug(f"assert_owner_visible: resolve_namespace({wanted}) failed: {e}")
    raise NamespaceNotVisible(
        f"{provider}: 所属空间 {wanted} 不在当前账号可用的空间清单内"
    )
