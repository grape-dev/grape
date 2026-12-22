from __future__ import annotations

import threading
import time
import uuid

from src.domains.grape_context.core.canonical import content_hash
from src.domains.grape_context.core.manifest import (
    compute_sources_fingerprint,
    empty_manifest,
    manifest_hash,
    verify_published,
)
from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.state import backoff
from src.domains.grape_context.domain.errors import ConflictError, ValidationError
from src.domains.grape_context.domain.models import (
    AggregateEntry,
    AggregateView,
    FileSet,
    ManifestEntry,
    PublishBatch,
    PublishChange,
    PublishedState,
    WorkItem,
)
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.observability import observed
from src.domains.grape_context.ports import (
    ClockPort,
    ConfigPort,
    KnowledgeStorePort,
    LockPort,
    QueuePort,
)
from src.kernel import grape_context_metrics as metrics
from src.kernel.config import log


# Numeric rationale: join bound only prevents shutdown stall; the renewal thread
# wakes immediately on the stop event. <undecided: renewal thread stop latency measurement>
_RENEW_JOIN_TIMEOUT_SECONDS = 1.0


class _LockBusy(Exception):
    pass


class _LockSession:
    def __init__(self, lock: LockPort, key: str, ttl: int, holder: str):
        self.lock = lock
        self.key = key
        self.ttl = max(1, int(ttl))
        self.holder = holder
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_LockSession":
        if not self.lock.acquire(self.key, self.ttl, self.holder):
            raise _LockBusy(f"lock busy: {self.key}")
        self._thread = threading.Thread(target=self._renew_loop, daemon=True)
        self._thread.start()
        return self

    def _renew_loop(self) -> None:
        interval = max(1.0, self.ttl / 3.0)
        while not self._stop.wait(interval):
            try:
                if not self.lock.renew(self.key, self.ttl, self.holder):
                    self.lost.set()
                    return
            except Exception:
                self.lost.set()
                return

    def alive(self) -> bool:
        return not self.lost.is_set()

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=_RENEW_JOIN_TIMEOUT_SECONDS)
        try:
            self.lock.release(self.key, self.holder)
        except Exception:
            pass


class Publisher:
    def __init__(self, store: KnowledgeStorePort, queue: QueuePort, lock: LockPort,
                 config: ConfigPort, clock: ClockPort, kinds: KindRegistry):
        self.store = store
        self.queue = queue
        self.lock = lock
        self.config = config
        self.clock = clock
        self.kinds = kinds

    def _lock_session(self, target_key: str) -> _LockSession:
        settings = self.config.settings() or {}
        ttl = int(settings.get("lock_ttl", 120) or 120)
        holder = f"grape-context-{uuid.uuid4().hex}"
        return _LockSession(self.lock, f"grape-context:{target_key}", ttl, holder)

    def _record_failure(self, target_key: str, exc: Exception) -> None:
        settings = self.config.settings() or {}
        target = self.config.load(target_key)
        attempt = (target.publish_attempts if target else 0) + 1
        delay = backoff(attempt, float(settings.get("publish_backoff_base", 60)),
                        float(settings.get("publish_backoff_cap", 3600)))
        self.queue.record_publish_failure(target_key, delay, sanitize_error(exc))
        metrics.record_publish_retry()
        log.warning(
            f"grape-context publish failed target={target_key} attempt={attempt} "
            f"retry_seconds={delay:.1f} error={sanitize_error(exc)}")

    def _record_permanent_failure(self, target_key: str, exc: Exception) -> None:
        self.queue.record_publish_permanent_failure(target_key, sanitize_error(exc))
        log.warning(
            f"grape-context publish failed permanently target={target_key} "
            f"error={sanitize_error(exc)}")

    def _sources_fingerprint(self, target_key: str) -> str:
        target = self.config.load(target_key)
        return compute_sources_fingerprint(target.sources) if target else ""

    def _ready_under_lock(self, target_key: str,
                          items: list[WorkItem]) -> list[WorkItem]:
        ready_ids = {item.id for item in self.queue.list_ready(target_key)}
        return [item for item in items
                if item.id in ready_ids and item.state == "ready"
                and item.files is not None]

    def _load_manifest_for_change(self, target_key: str):
        loaded = self.store.load_manifest(target_key)
        base_hash = manifest_hash(loaded) if loaded is not None else ""
        if loaded is None:
            manifest = empty_manifest(
                kind_versions=self.kinds.kind_versions(),
                sources_fingerprint=self._sources_fingerprint(target_key))
        else:
            manifest = loaded
            manifest.kind_versions.update(self.kinds.kind_versions())
            fingerprint = self._sources_fingerprint(target_key)
            if fingerprint:
                manifest.sources_fingerprint = fingerprint
        return base_hash, manifest

    def _compose_change(self, target_key: str,
                        items: list[WorkItem]) -> PublishChange:
        base_hash, manifest = self._load_manifest_for_change(target_key)
        new_files = FileSet()
        for item in items:
            kind = self.kinds.resolve(item.kind)
            new_files.merge(item.files)
            manifest.entries[item.unit_key] = ManifestEntry(
                kind=item.kind,
                source_ref=item.source_ref.to_dict(),
                source_hash=item.source_hash,
                files=item.files.hashes(),
                kind_version=kind.kind_version,
            )
        batch = PublishBatch(items)
        for kind_name, deltas in batch.deltas().items():
            kind = self.kinds.resolve(kind_name)
            if not getattr(kind, "supports_aggregate", False):
                continue
            view = AggregateView.from_manifest(manifest, kind.kind)
            new_view = kind.apply_aggregate_deltas(view, deltas)
            agg_files = kind.render_aggregate(new_view)
            new_files.merge(agg_files)
            manifest.aggregates[kind.kind] = AggregateEntry(
                kind=kind.kind,
                groups=new_view.groups,
                input_hash=content_hash(new_view.groups),
                files=agg_files.hashes(),
            )
        return PublishChange(base_manifest_hash=base_hash, files=new_files,
                             manifest=manifest)

    def _publish_batch(self, target_key: str,
                       items: list[WorkItem] | None = None) -> PublishedState | None:
        started = time.monotonic()
        outcome: str | None = None
        now = self.clock.now()
        if self.queue.publish_next_retry_at(target_key) > now:
            return None
        if self.queue.publish_blocked(target_key):
            return None
        if items is None:
            items = self.queue.list_ready(target_key)
        items = [i for i in (items or [])
                 if i.state == "ready" and i.files is not None]
        if not items:
            return None
        try:
            with self._lock_session(target_key) as session:
                items = self._ready_under_lock(target_key, items)
                if not items:
                    return None
                change = self._compose_change(target_key, items)
                if not session.alive():
                    raise ConflictError("lock lost before publish")
                try:
                    published = self.store.publish(target_key, change)
                    verify_published(published)
                except ValidationError as exc:
                    outcome = "failure"
                    self._record_permanent_failure(target_key, exc)
                    return None
                except Exception as exc:
                    outcome = "conflict" if isinstance(exc, ConflictError) else "failure"
                    self._record_failure(target_key, exc)
                    return None
                self.queue.complete_batch([item.id for item in items])
                self.queue.clear_publish_failure(target_key)
                outcome = "success"
                log.info(
                    f"grape-context publish succeeded target={target_key} "
                    f"units={len(items)} duration_ms={(time.monotonic() - started) * 1000:.0f}")
                return published
        except _LockBusy:
            outcome = "lock_busy"
            log.info(f"grape-context publish skipped target={target_key} reason=lock_busy")
            return None
        except ConflictError as exc:
            outcome = "conflict"
            self._record_failure(target_key, exc)
            return None
        except ValidationError as exc:
            outcome = "failure"
            self._record_permanent_failure(target_key, exc)
            return None
        except Exception as exc:
            outcome = "failure"
            self._record_failure(target_key, exc)
            return None
        finally:
            if outcome is not None:
                metrics.observe_publish(outcome, time.monotonic() - started)

    def publish_batch(self, target_key: str,
                      items: list[WorkItem] | None = None) -> PublishedState | None:
        with observed("publish_batch", {"target_key": target_key}):
            return self._publish_batch(target_key, items)

    def _publish_aggregate(self, target_key: str, kind_name: str,
                           view: AggregateView, files: FileSet,
                           base_input_hash: str) -> PublishedState | None:
        started = time.monotonic()
        outcome: str | None = None
        now = self.clock.now()
        if self.queue.publish_next_retry_at(target_key) > now:
            metrics.observe_publish("conflict", time.monotonic() - started)
            raise ConflictError("publish backoff active")
        if self.queue.publish_blocked(target_key):
            metrics.observe_publish("failure", time.monotonic() - started)
            raise ConflictError("publish blocked by permanent failure")
        try:
            with self._lock_session(target_key) as session:
                base_hash, manifest = self._load_manifest_for_change(target_key)
                existing = manifest.aggregates.get(kind_name)
                current_input = existing.input_hash if existing else content_hash([])
                if base_input_hash != current_input:
                    raise ConflictError("aggregate input changed")
                new_input = content_hash(view.groups)
                if (existing is not None and existing.input_hash == new_input
                        and existing.files == files.hashes()):
                    loaded_state = self.store.load_published(target_key)
                    return loaded_state or PublishedState(manifest=manifest, files=files)
                manifest.aggregates[kind_name] = AggregateEntry(
                    kind=kind_name,
                    groups=view.groups,
                    input_hash=content_hash(view.groups),
                    files=files.hashes(),
                )
                change = PublishChange(
                    base_manifest_hash=base_hash,
                    files=files,
                    manifest=manifest,
                    base_aggregate_input_hash=base_input_hash,
                    aggregate_kind=kind_name,
                )
                if not session.alive():
                    raise ConflictError("lock lost before publish")
                published = self.store.publish(target_key, change)
                verify_published(published)
                self.queue.clear_publish_failure(target_key)
                outcome = "success"
                log.info(
                    f"grape-context aggregate publish succeeded target={target_key} "
                    f"kind={kind_name} duration_ms={(time.monotonic() - started) * 1000:.0f}")
                return published
        except _LockBusy:
            outcome = "lock_busy"
            log.info(f"grape-context aggregate publish skipped target={target_key} reason=lock_busy")
            return None
        except ConflictError:
            outcome = "conflict"
            raise
        except ValidationError as exc:
            outcome = "failure"
            self._record_permanent_failure(target_key, exc)
            return None
        except Exception as exc:
            outcome = "failure"
            self._record_failure(target_key, exc)
            return None
        finally:
            if outcome is not None:
                metrics.observe_publish(outcome, time.monotonic() - started)

    def publish_aggregate(self, target_key: str, kind_name: str,
                          view: AggregateView, files: FileSet,
                          base_input_hash: str) -> PublishedState | None:
        with observed("publish_aggregate", {
                "target_key": target_key, "kind": kind_name}):
            return self._publish_aggregate(
                target_key, kind_name, view, files, base_input_hash)
