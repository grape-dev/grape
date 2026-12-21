from __future__ import annotations

import threading

from src.domains.grape_context.adapters.config_clock import ConfigClockAdapter
from src.domains.grape_context.adapters.db_queue import DbQueueAdapter
from src.domains.grape_context.adapters.extractor import ExtractorAdapter
from src.domains.grape_context.adapters.extractor_llm import LLMExtractorBackend
from src.domains.grape_context.adapters.extractor_worker import WorkerExtractorBackend
from src.domains.grape_context.adapters.git_store import GitStoreAdapter
from src.domains.grape_context.adapters.issue_source import IssueSourceAdapter
from src.domains.grape_context.adapters.lock import LockAdapter
from src.domains.grape_context.kinds.registry import build_default_registry
from src.domains.grape_context.public import GrapeContextService

_service: GrapeContextService | None = None
_lock = threading.Lock()


def build_service() -> GrapeContextService:
    config = ConfigClockAdapter()
    kinds = build_default_registry()
    source = IssueSourceAdapter(kinds, config)
    extractor = ExtractorAdapter(
        config,
        LLMExtractorBackend(config),
        WorkerExtractorBackend(config, config),
    )
    store = GitStoreAdapter(kinds, config)
    queue = DbQueueAdapter(config, config)
    return GrapeContextService(
        config=config,
        source=source,
        extractor=extractor,
        store=store,
        queue=queue,
        lock=LockAdapter(),
        clock=config,
        kinds=kinds,
    )


def get_service() -> GrapeContextService:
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
