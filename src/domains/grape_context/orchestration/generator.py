from __future__ import annotations

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.state import backoff
from src.domains.grape_context.domain.errors import AssetFetchError, TransientError
from src.domains.grape_context.domain.models import AggregateView, Manifest, Snapshot, WorkItem
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.observability import observed
from src.domains.grape_context.ports import (
    ClockPort,
    ConfigPort,
    ExtractorPort,
    KnowledgeStorePort,
    QueuePort,
    SourcePort,
)
from src.kernel.config import log

_UNSET = object()


class Generator:
    def __init__(self, source: SourcePort, extractor: ExtractorPort, queue: QueuePort,
                 store: KnowledgeStorePort, kinds: KindRegistry, config: ConfigPort,
                 clock: ClockPort):
        self.source = source
        self.extractor = extractor
        self.queue = queue
        self.store = store
        self.kinds = kinds
        self.config = config
        self.clock = clock

    def _fail(self, work: WorkItem, exc: Exception) -> str:
        settings = self.config.settings() or {}
        delay = backoff(work.attempts + 1,
                        float(settings.get("retry_backoff_base", 30)),
                        float(settings.get("retry_backoff_cap", 3600)))
        reason = sanitize_error(exc)
        self.queue.fail(work, delay, reason)
        log.warning(
            f"grape-context generation failed target={work.target_key} "
            f"unit={work.unit_key} attempt={work.attempts + 1} "
            f"retry_seconds={delay:.1f} error={reason}")
        return "failed"

    def _generate(self, work: WorkItem, snapshot: Snapshot, source_hash: str,
                  manifest: Manifest | None | object = _UNSET) -> str:
        try:
            kind = self.kinds.resolve(work.kind)
            if manifest is _UNSET:
                manifest = self.store.load_manifest(work.target_key)
            view = AggregateView.from_manifest(manifest, kind.kind)
            request = kind.build_extract_request(snapshot, view)
        except Exception as exc:
            return self._fail(work, exc)
        settings = self.config.settings() or {}
        try:
            asset_limit = max(0, int(settings.get("asset_max_images", 8) or 8))
        except (TypeError, ValueError):
            asset_limit = 8
        assets = []
        asset_errors: dict[str, str] = {}
        for index, asset_ref in enumerate(snapshot.assets):
            if index >= asset_limit:
                asset_errors[asset_ref.canonical_key] = "image count limit exceeded"
                continue
            try:
                assets.append(self.source.fetch_asset(asset_ref))
            except AssetFetchError as exc:
                if exc.retryable:
                    return self._fail(work, exc)
                asset_errors[asset_ref.canonical_key] = exc.reason
            except TransientError as exc:
                return self._fail(work, exc)
            except Exception as exc:
                return self._fail(work, exc)
        request.assets = assets
        request.asset_errors = asset_errors
        try:
            raw = self.extractor.extract(request)
            generated = kind.validate_generated(raw, request)
            files = kind.render(snapshot, generated)
            delta = kind.build_aggregate_delta(snapshot, generated, view)
        except TransientError as exc:
            return self._fail(work, exc)
        except Exception as exc:
            return self._fail(work, exc)
        work.source_hash = source_hash
        self.queue.mark_ready(work, generated, files, delta)
        return "ready"

    def generate(self, work: WorkItem, snapshot: Snapshot, source_hash: str,
                 manifest: Manifest | None | object = _UNSET) -> str:
        with observed("generate", {
                "target_key": work.target_key, "unit_key": work.unit_key}):
            return self._generate(work, snapshot, source_hash, manifest)
