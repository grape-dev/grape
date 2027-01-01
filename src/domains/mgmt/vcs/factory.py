
from src.kernel.config import log
from src.kernel.ports import vcs_cards as _vcs_cards

from .base import VCSProvider, _require_card


_WEBHOOK_SECRET_MIGRATION_PROTECTED = frozenset({"gitcode"})


def webhook_secret_migration_protected(provider: str) -> bool:
    return provider in _WEBHOOK_SECRET_MIGRATION_PROTECTED


def _supports_create_repo_kwargs(provider: str) -> bool:
    try:
        card = _vcs_cards.get_platform_card(str(provider or "").lower())
    except Exception as exc:
        log.warning(f"create_repo_kwargs: platform card lookup failed provider={provider!r}: {exc}")
        return False
    return bool(card and getattr(card, "create_repo_options", False))


def create_repo_kwargs(provider: str, auto_init: bool = False,
                       default_branch: str = "") -> dict:
    if _supports_create_repo_kwargs(provider):
        return {"auto_init": bool(auto_init),
                "default_branch": (default_branch or "main")}
    return {}

def resolve_provider(provider: str):
    cls = _provider_overrides().get(provider)
    if cls is not None:
        return cls()
    try:
        card = _vcs_cards.get_platform_card(provider)
    except Exception:
        card = None
    if card is None:
        return None
    if getattr(card, "dialect", "") == "gitlab":
        from .gitlab import GitLabProvider

        return GitLabProvider(card)
    if getattr(card, "dialect", "") == "azuredevops":
        from .azuredevops import AzureDevOpsProvider

        return AzureDevOpsProvider(card)
    from .base import GenericVcsProvider

    return GenericVcsProvider(card)


def create_provider(provider: str) -> VCSProvider:
    resolved = resolve_provider(provider)
    if resolved is not None:
        return resolved
    log.warning("provider factory fallback: provider=%r has no card override/module, "
                "returning GitCodeProvider (check platform card completeness)", provider)
    from .gitcode import GitCodeProvider

    return GitCodeProvider()

def create_provider_from_repo_key(repo_key: str) -> VCSProvider:
    from src.kernel.repo_key import parse_repo_key
    provider, _, _ = parse_repo_key(repo_key or "")
    return create_provider(provider)

def _provider_overrides():
    from .gitcode import GitCodeProvider
    from .gitee import GiteeProvider
    from .github import GitHubProvider
    from .gitlab import GitLabProvider

    return {"gitcode": GitCodeProvider, "gitee": GiteeProvider,
            "github": GitHubProvider, "gitlab": GitLabProvider}
