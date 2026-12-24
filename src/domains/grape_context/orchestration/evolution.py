from __future__ import annotations

import uuid

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.manifest import (
    compute_sources_fingerprint,
    validate_manifest,
)
from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import SCHEMA_VERSION, SourceRef, WorkItem
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.ports import (
    ClockPort,
    ConfigPort,
    KnowledgeStorePort,
    QueuePort,
)


class EvolutionDecider:
    def __init__(self, store: KnowledgeStorePort, queue: QueuePort,
                 kinds: KindRegistry, config: ConfigPort, clock: ClockPort):
        self.store = store
        self.queue = queue
        self.kinds = kinds
        self.config = config
        self.clock = clock

    def decide(self, target_key: str, change: dict | None = None) -> dict:
        try:
            manifest = self.store.load_manifest(target_key)
        except ValidationError as exc:
            return {"action": "fail_closed", "target_key": target_key,
                    "reason": sanitize_error(exc)}
        if manifest is None:
            return {"action": "noop", "target_key": target_key, "reason": "no manifest"}
        try:
            validate_manifest(manifest, SCHEMA_VERSION, self.kinds.kind_versions())
        except ValidationError as exc:
            return {"action": "fail_closed", "target_key": target_key,
                    "reason": sanitize_error(exc)}
        target = self.config.load(target_key)
        fingerprint = compute_sources_fingerprint(target.sources) if target else ""
        if manifest.sources_fingerprint and fingerprint and manifest.sources_fingerprint != fingerprint:
            return {"action": "incremental", "target_key": target_key,
                    "reason": "sources_fingerprint",
                    "units": list(manifest.entries.keys())}
        change = change or {}
        if change.get("full_rebuild"):
            return {"action": "full_rebuild", "target_key": target_key,
                    "reason": "requested"}
        if change.get("render_format") or change.get("new_fields") or change.get("kind_version"):
            return {"action": "incremental", "target_key": target_key,
                    "reason": "render_format_or_kind_version",
                    "units": list(manifest.entries.keys())}
        return {"action": "noop", "target_key": target_key}

    def apply(self, target_key: str, change: dict | None = None) -> dict:
        decision = self.decide(target_key, change)
        if decision.get("action") == "fail_closed":
            return decision
        if decision.get("action") != "incremental":
            return decision
        manifest = self.store.load_manifest(target_key)
        if manifest is None:
            return decision
        works: list[WorkItem] = []
        for unit_key in decision.get("units") or []:
            entry = manifest.entries.get(unit_key)
            if entry is None:
                continue
            ref = SourceRef.from_dict(entry.source_ref)
            if ref.target_key != target_key:
                ref = SourceRef(kind=ref.kind, target_key=target_key,
                                short_name=ref.short_name, provider=ref.provider,
                                owner=ref.owner, repo=ref.repo, object_id=ref.object_id)
            works.append(WorkItem(
                id=str(uuid.uuid4()),
                target_key=target_key,
                kind=entry.kind,
                unit_key=unit_key,
                source_ref=ref,
                state="pending",
                force=True,
            ))
        if not works:
            return decision
        if decision.get("reason") == "sources_fingerprint":
            target = self.config.load(target_key)
            fingerprint = compute_sources_fingerprint(target.sources) if target else ""
            enqueued = self.queue.enqueue_evolution(works, fingerprint)
        else:
            for work in works:
                self.queue.upsert_pending(work)
            enqueued = len(works)
        decision["enqueued"] = enqueued
        return decision
