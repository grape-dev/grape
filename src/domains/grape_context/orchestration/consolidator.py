from __future__ import annotations

from src.domains.grape_context.core.canonical import content_hash
from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.state import backoff
from src.domains.grape_context.domain.errors import ConflictError
from src.domains.grape_context.domain.models import AggregateView
from src.domains.grape_context.kinds.registry import KindRegistry
from src.kernel import grape_context_metrics as metrics
from src.kernel.config import log
from src.domains.grape_context.ports import (
    ClockPort,
    ConfigPort,
    ExtractorPort,
    KnowledgeStorePort,
    QueuePort,
)


class Consolidator:
    def __init__(self, store: KnowledgeStorePort, extractor: ExtractorPort,
                 publisher, queue: QueuePort, kinds: KindRegistry,
                 config: ConfigPort, clock: ClockPort):
        self.store = store
        self.extractor = extractor
        self.publisher = publisher
        self.queue = queue
        self.kinds = kinds
        self.config = config
        self.clock = clock

    def request(self, target_key: str, kind: str, now: float | None = None) -> None:
        self.queue.request_aggregate(target_key, kind, self.clock.now() if now is None else now)

    def run_due(self, now: float | None = None, target_key: str | None = None) -> int:
        now = self.clock.now() if now is None else float(now)
        targets = [self.config.load(target_key)] if target_key else self.config.list_targets()
        count = 0
        for target in targets:
            if target is None or not target.enabled:
                continue
            for kind in self.kinds.all():
                if not getattr(kind, "supports_aggregate", False):
                    continue
                schedule = self.queue.aggregate_due(target.target_key, kind.kind, now)
                if schedule is None:
                    continue
                if self._run_kind(target.target_key, kind, now):
                    count += 1
        return count

    def _defer(self, target_key: str, kind: str, now: float, attempts: int = 1) -> None:
        settings = self.config.settings() or {}
        delay = backoff(attempts, float(settings.get("retry_backoff_base", 30)),
                        float(settings.get("retry_backoff_cap", 3600)))
        defer = getattr(self.queue, "defer_aggregate", None)
        if defer is not None:
            defer(target_key, kind, now + delay)
            metrics.record_publish_retry()

    def _run_kind(self, target_key: str, kind, now: float) -> bool:
        settings = self.config.settings() or {}
        interval = float(settings.get("aggregate_interval_seconds", 86400) or 86400)
        try:
            manifest = self.store.load_manifest(target_key)
        except Exception as exc:
            log.warning(
                f"grape-context consolidation manifest load failed for {target_key}: "
                f"{sanitize_error(exc)}")
            self._defer(target_key, kind.kind, now)
            return False
        if manifest is None:
            self.queue.mark_aggregate_done(target_key, kind.kind, now, now + interval)
            return True
        units = [
            {"target_key": target_key, "unit_key": unit_key, "kind": entry.kind,
             "source_ref": entry.source_ref, "source_hash": entry.source_hash}
            for unit_key, entry in manifest.entries.items() if entry.kind == kind.kind
        ]
        if not units:
            self.queue.mark_aggregate_done(target_key, kind.kind, now, now + interval)
            return True
        view = AggregateView.from_manifest(manifest, kind.kind)
        request = kind.build_aggregate_request(units, view)
        request.target_key = target_key
        try:
            raw = self.extractor.aggregate(request)
            result = kind.validate_aggregate(raw)
            new_view = kind.aggregate_view_from_result(result)
            files = kind.render_aggregate(new_view)
            base_hash = content_hash(view.groups)
            published = self.publisher.publish_aggregate(
                target_key, kind.kind, new_view, files, base_hash)
        except ConflictError as exc:
            log.warning(f"grape-context consolidation conflict for {target_key}: "
                        f"{sanitize_error(exc)}")
            self._defer(target_key, kind.kind, now)
            return False
        except Exception as exc:
            log.warning(f"grape-context consolidation failed for {target_key}: "
                        f"{sanitize_error(exc)}")
            self._defer(target_key, kind.kind, now)
            return False
        if published is None:
            self._defer(target_key, kind.kind, now)
            return False
        self.queue.mark_aggregate_done(target_key, kind.kind, now, now + interval)
        return True
