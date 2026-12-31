from __future__ import annotations

import os
import threading

from .adapters.extractor import LLMExtractor
from .adapters.policy import ContextPolicy, scope_for_repo
from .adapters.source import SourceRouter
from .kinds.issue import IssueKind
from .kinds.knowledge import KnowledgeKind
from .triggers import IssueKnowledgeTrigger
from .service import ContextService

_service: ContextService | None = None
_lock = threading.Lock()


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)) or default)
    except ValueError:
        return default


def build_service(*, store=None, policy=None, source=None, extractor=None, blobs=None) -> ContextService:
    from src.domains.mgmt.context_store import DbContextStore

    if store is None:
        store = DbContextStore(
            bm25_k1=_env_float("GRAPE_CONTEXT_BM25_K1", 1.2),
            bm25_b=_env_float("GRAPE_CONTEXT_BM25_B", 0.75),
            term_count_limit=_env_int("GRAPE_CONTEXT_SEARCH_TERM_COUNT_LIMIT", 2000),
            search_candidate_multiplier=_env_int(
                "GRAPE_CONTEXT_SEARCH_CANDIDATE_MULTIPLIER", 4),
            search_candidate_floor=_env_int("GRAPE_CONTEXT_SEARCH_CANDIDATE_FLOOR", 64),
            expand_candidate_multiplier=_env_int(
                "GRAPE_CONTEXT_SEARCH_EXPAND_CANDIDATE_MULTIPLIER", 8),
            expand_candidate_floor=_env_int("GRAPE_CONTEXT_SEARCH_EXPAND_CANDIDATE_FLOOR", 32),
            sql_chunk_size=_env_int("GRAPE_CONTEXT_SQL_CHUNK_SIZE", 200),
            search_stats_cache_ttl=_env_float("GRAPE_CONTEXT_SEARCH_STATS_CACHE_TTL", 60.0),
            search_stats_cache_max=_env_int("GRAPE_CONTEXT_SEARCH_STATS_CACHE_MAX", 256),
            access_flush_threshold=_env_int("GRAPE_CONTEXT_ACCESS_FLUSH_THRESHOLD", 64),
            access_flush_interval=_env_float("GRAPE_CONTEXT_ACCESS_FLUSH_INTERVAL", 5.0),
            access_buffer_max=_env_int("GRAPE_CONTEXT_ACCESS_BUFFER_MAX", 4096),
            redaction_cache_ttl=_env_float("GRAPE_CONTEXT_REDACTION_CACHE_TTL", 5.0),
            redaction_cache_max=_env_int("GRAPE_CONTEXT_REDACTION_CACHE_MAX", 256),
        )
    if blobs is None:
        from .adapters.blob_store import build_blob_store

        blobs = build_blob_store(store)
    return ContextService(
        store,
        policy=policy or ContextPolicy(),
        blobs=blobs,
        source=source or SourceRouter(),
        extractor=extractor or LLMExtractor(),
        kinds={
            "issue": IssueKind(),
            "knowledge": KnowledgeKind(triggers=[IssueKnowledgeTrigger()]),
        },
        hcap=int(os.environ.get("GRAPE_CONTEXT_MAX_HOPS", "2") or 2),
        max_budget=int(os.environ.get("GRAPE_CONTEXT_MAX_BUDGET", "32") or 32),
        max_search_limit=int(os.environ.get("GRAPE_CONTEXT_MAX_SEARCH", "64") or 64),
        search_key_overfetch=int(os.environ.get("GRAPE_CONTEXT_SEARCH_KEY_OVERFETCH", "2") or 2),
        search_content_overfetch=int(
            os.environ.get("GRAPE_CONTEXT_SEARCH_CONTENT_OVERFETCH", "4") or 4),
        search_expand_hops=int(
            os.environ.get("GRAPE_CONTEXT_SEARCH_EXPAND_HOPS", "0") or 0),
        search_expand_terms=int(
            os.environ.get("GRAPE_CONTEXT_SEARCH_EXPAND_TERMS", "8") or 8),
        search_term_limit=_env_int("GRAPE_CONTEXT_SEARCH_TERM_LIMIT", 16),
        search_expand_seed_artifacts=_env_int(
            "GRAPE_CONTEXT_SEARCH_EXPAND_SEED_ARTIFACTS", 4),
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