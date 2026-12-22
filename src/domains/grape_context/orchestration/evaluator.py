from __future__ import annotations

from typing import TYPE_CHECKING

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.state import backoff
from src.domains.grape_context.domain.errors import NotFoundError, TransientError
from src.domains.grape_context.domain.models import WorkItem
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.observability import observed
from src.domains.grape_context.ports import (
    ClockPort,
    ConfigPort,
    KnowledgeStorePort,
    QueuePort,
    SourcePort,
)
from src.kernel import grape_context_metrics as metrics
from src.kernel.config import log

if TYPE_CHECKING:
    from src.domains.grape_context.orchestration.generator import Generator


class Evaluator:
    def __init__(self, source: SourcePort, store: KnowledgeStorePort, queue: QueuePort,
                 kinds: KindRegistry, config: ConfigPort, clock: ClockPort,
                 generator: "Generator | None" = None):
        self.source = source
        self.store = store
        self.queue = queue
        self.kinds = kinds
        self.config = config
        self.clock = clock
        self.generator = generator

    def _fail(self, work: WorkItem, exc: Exception) -> str:
        settings = self.config.settings() or {}
        delay = backoff(work.attempts + 1,
                        float(settings.get("retry_backoff_base", 30)),
                        float(settings.get("retry_backoff_cap", 3600)))
        reason = sanitize_error(exc)
        self.queue.fail(work, delay, reason)
        log.warning(
            f"grape-context evaluation failed target={work.target_key} "
            f"unit={work.unit_key} attempt={work.attempts + 1} "
            f"retry_seconds={delay:.1f} error={reason}")
        return "failed"

    def _evaluate_claimed(self, work: WorkItem) -> str:
        kind = self.kinds.resolve(work.kind)
        try:
            snapshot = self.source.fetch_snapshot(work.source_ref)
        except NotFoundError:
            self.queue.finish(work.id, lease=work.next_retry_at)
            return "dropped"
        except TransientError as exc:
            return self._fail(work, exc)
        except Exception as exc:
            return self._fail(work, exc)
        content_hash = kind.hash_snapshot(snapshot)
        work.source_hash = content_hash
        try:
            manifest = self.store.load_manifest(work.target_key)
        except Exception as exc:
            return self._fail(work, exc)
        entry = manifest.entries.get(work.unit_key) if manifest else None
        if entry is not None and entry.source_hash == content_hash and not work.force:
            self.queue.finish(work.id, lease=work.next_retry_at)
            return "skipped"
        if self.generator is None:
            return "changed"
        return self.generator.generate(work, snapshot, content_hash, manifest)

    def evaluate(self, work: WorkItem | None = None, *, now: float | None = None,
                 target_key: str | None = None) -> str:
        if work is None:
            work = self.queue.claim_due(target_key, self.clock.now() if now is None else now)
        if work is None:
            return "none"
        with observed("evaluate", {
                "target_key": work.target_key, "unit_key": work.unit_key}) as span:
            try:
                outcome = self._evaluate_claimed(work)
            except Exception:
                metrics.observe_evaluate("failed")
                raise
            metrics.observe_evaluate(outcome)
            if span is not None:
                try:
                    span.set_attribute("grape_context.outcome", outcome)
                except Exception:
                    pass
            return outcome
