
from __future__ import annotations

import os

from src.kernel.repo_key import same_repo_key

ENV_CRITERIA_REPOS = "GRAPE_CRITERIA_REPOS"

_DEFAULT_PROVIDER = "gitcode"


def _normalize_entry(raw: str) -> str:
    item = str(raw or "").strip()
    if not item:
        return ""
    if "*" in item:
        return ""
    provider, sep, owner_repo = item.partition(":")
    if not sep:
        provider, owner_repo = _DEFAULT_PROVIDER, item
    provider = provider.strip().lower()
    owner_repo = owner_repo.strip().strip("/")
    parts = [p for p in owner_repo.split("/") if p]
    if not provider or len(parts) < 2:
        return ""
    return f"{provider}:{'/'.join(parts)}"


def criteria_repo_entries() -> tuple[str, ...]:
    raw = os.environ.get(ENV_CRITERIA_REPOS) or ""
    entries: list[str] = []
    for chunk in raw.replace("\n", ",").split(","):
        for token in chunk.split():
            key = _normalize_entry(token)
            if key and key not in entries:
                entries.append(key)
    return tuple(entries)


def is_criteria_repo(repo_key: str) -> bool:
    target = str(repo_key or "").strip()
    if not target:
        return False
    return any(same_repo_key(target, key) for key in criteria_repo_entries())


def providers_for_bare_repo(owner_repo: str) -> tuple[str, ...]:
    bare = "/".join([p for p in str(owner_repo or "").strip().strip("/").split("/") if p][:2])
    if not bare or "/" not in bare:
        return ()
    providers = set()
    for key in criteria_repo_entries():
        provider, _, registered = key.partition(":")
        if registered.casefold() == bare.casefold():
            providers.add(provider)
    return tuple(sorted(providers))


def provider_for_bare_repo(owner_repo: str) -> str:
    providers = providers_for_bare_repo(owner_repo)
    return providers[0] if len(providers) == 1 else ""


__all__ = [
    "ENV_CRITERIA_REPOS",
    "criteria_repo_entries",
    "is_criteria_repo",
    "provider_for_bare_repo",
    "providers_for_bare_repo",
]
