from __future__ import annotations

import os
import threading

from .adapters.extractor import LLMExtractor
from .adapters.policy import RepoPolicy, scope_for_repo
from .adapters.source import IssueSourceAdapter
from .kinds.issue import IssueKind
from .service import ContextService

_service: ContextService | None = None
_lock = threading.Lock()


def build_service(*, store=None, policy=None, source=None, extractor=None, blobs=None) -> ContextService:
    from src.domains.mgmt.context_store import DbContextStore

    store = store or DbContextStore()
    if blobs is None:
        from .adapters.blob_store import build_blob_store

        blobs = build_blob_store(store)
    return ContextService(
        store,
        policy=policy or RepoPolicy(),
        blobs=blobs,
        source=source or IssueSourceAdapter(),
        extractor=extractor or LLMExtractor(),
        kinds={"issue": IssueKind()},
        hcap=int(os.environ.get("GRAPE_CONTEXT_MAX_HOPS", "2") or 2),
        max_budget=int(os.environ.get("GRAPE_CONTEXT_MAX_BUDGET", "32") or 32),
        max_search_limit=int(os.environ.get("GRAPE_CONTEXT_MAX_SEARCH", "64") or 64),
    )


def get_service() -> ContextService:
    global _service
    if _service is None:
        with _lock:
            if _service is None:
                _service = build_service()
    return _service


def reset_service() -> None:
    global _service
    with _lock:
        _service = None


def scope_for_repo_key(repo_key: str) -> str:
    return scope_for_repo(repo_key)