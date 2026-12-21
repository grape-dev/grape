from __future__ import annotations

import uuid

from src.domains.grape_context.core.manifest import verify_file_hashes
from src.domains.grape_context.core.sanitize import sanitize_error
from src.kernel.config import log
from src.domains.grape_context.domain.models import SourceRef, WorkItem
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.ports import (
    ClockPort,
    ConfigPort,
    KnowledgeStorePort,
    QueuePort,
)


class GovernanceChecker:
    def __init__(self, store: KnowledgeStorePort, queue: QueuePort,
                 kinds: KindRegistry, config: ConfigPort, clock: ClockPort):
        self.store = store
        self.queue = queue
        self.kinds = kinds
        self.config = config
        self.clock = clock

    def inspect(self, target_key: str | None = None,
                now: float | None = None) -> int:
        now = self.clock.now() if now is None else float(now)
        targets = [self.config.load(target_key)] if target_key else self.config.list_targets()
        actions = 0
        for target in targets:
            if target is None or not target.enabled:
                continue
            try:
                published = self.store.load_published(target.target_key)
            except Exception as exc:
                log.warning(
                    f"grape-context governance load failed for {target.target_key}: "
                    f"{sanitize_error(exc)}")
                continue
            if published is None:
                continue
            mismatches = verify_file_hashes(published.manifest, published.files)
            requested: set[str] = set()
            for mismatch in mismatches:
                if mismatch.get("aggregate"):
                    kind_name = str(mismatch.get("kind") or "")
                    if kind_name and kind_name not in requested:
                        self.queue.request_aggregate(target.target_key, kind_name, now)
                        requested.add(kind_name)
                        actions += 1
                    continue
                unit_key = str(mismatch.get("unit_key") or "")
                entry = published.manifest.entries.get(unit_key)
                if entry is None:
                    continue
                ref = SourceRef.from_dict(entry.source_ref)
                if ref.target_key != target.target_key:
                    ref = SourceRef(kind=ref.kind, target_key=target.target_key,
                                    short_name=ref.short_name, provider=ref.provider,
                                    owner=ref.owner, repo=ref.repo,
                                    object_id=ref.object_id)
                binding = target.binding_for(ref.short_name, entry.kind)
                if binding is None:
                    continue
                kind = self.kinds.resolve(entry.kind)
                kind.validate_binding(binding)
                work = WorkItem(
                    id=str(uuid.uuid4()),
                    target_key=target.target_key,
                    kind=entry.kind,
                    unit_key=unit_key,
                    source_ref=ref,
                    state="pending",
                    force=True,
                    source_hash=entry.source_hash,
                )
                self.queue.upsert_pending(work)
                actions += 1
        return actions
