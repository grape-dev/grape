from __future__ import annotations

import uuid

from src.domains.grape_context.domain.models import UnitTrigger, WorkItem
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.ports import ClockPort, ConfigPort, QueuePort


class TriggerHandler:
    def __init__(self, config: ConfigPort, queue: QueuePort,
                 kinds: KindRegistry, clock: ClockPort):
        self.config = config
        self.queue = queue
        self.kinds = kinds
        self.clock = clock

    def ingest(self, trigger: UnitTrigger) -> WorkItem | None:
        target = self.config.load(trigger.target_key)
        if target is None or not target.enabled:
            return None
        binding = target.binding_for(trigger.source_ref.short_name, trigger.kind)
        if binding is None:
            return None
        kind = self.kinds.resolve(trigger.kind)
        kind.validate_binding(binding)
        if (trigger.source_ref.provider != binding.provider
                or trigger.source_ref.owner != binding.owner
                or trigger.source_ref.repo != binding.repo):
            return None
        unit_key = kind.unit_key(trigger.source_ref)
        settings = self.config.settings() or {}
        interval = float(settings.get("min_regeneration_interval", 60) or 0)
        work = WorkItem(
            id=str(uuid.uuid4()),
            target_key=trigger.target_key,
            kind=trigger.kind,
            unit_key=unit_key,
            source_ref=trigger.source_ref,
            state="pending",
            force=bool(trigger.force),
        )
        self.queue.upsert_pending(work, min_regeneration_interval=interval)
        return work
