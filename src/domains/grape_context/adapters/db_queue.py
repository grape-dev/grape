from __future__ import annotations

import json
from typing import Any

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.domain.models import (
    AggregateDelta,
    AggregateSchedule,
    FileSet,
    Generated,
    SourceRef,
    WorkItem,
)


class DbQueueAdapter:
    def __init__(self, config, clock):
        self.config = config
        self.clock = clock

    @staticmethod
    def _decode(row: dict[str, Any]) -> WorkItem:
        source_ref = SourceRef.from_dict(json.loads(row.get("source_ref_json") or "{}"))
        generated = None
        if row.get("generated_json"):
            generated = Generated.from_dict(json.loads(row["generated_json"]))
        files = None
        if row.get("files_json"):
            files = FileSet.from_dict(json.loads(row["files_json"]))
        delta = None
        if row.get("aggregate_delta_json"):
            delta = AggregateDelta.from_dict(json.loads(row["aggregate_delta_json"]))
        return WorkItem(
            id=str(row.get("id") or ""),
            target_key=str(row.get("target_key") or ""),
            kind=str(row.get("kind") or ""),
            unit_key=str(row.get("unit_key") or ""),
            source_ref=source_ref,
            state=str(row.get("state") or "pending"),
            force=bool(int(row.get("is_force", row.get("force")) or 0)),
            source_hash=str(row.get("source_hash") or ""),
            attempts=int(row.get("attempts") or 0),
            next_retry_at=float(row.get("next_retry_at") or 0),
            generated=generated,
            files=files,
            aggregate_delta=delta,
            last_error=str(row.get("last_error") or ""),
        )

    def upsert_pending(self, work: WorkItem, min_regeneration_interval: float = 0.0) -> None:
        from src.domains.mgmt.public import grape_context_queue_upsert_pending

        item = {
            "id": work.id,
            "target_key": work.target_key,
            "kind": work.kind,
            "unit_key": work.unit_key,
            "source_ref_json": json.dumps(work.source_ref.to_dict(), ensure_ascii=False),
            "force": bool(work.force),
        }
        grape_context_queue_upsert_pending(
            item, float(min_regeneration_interval), self.clock.now())

    def enqueue_evolution(self, items: list[WorkItem], fingerprint: str,
                          min_regeneration_interval: float = 0.0) -> int:
        from src.domains.mgmt.public import grape_context_queue_upsert_evolution

        payload = [{
            "id": work.id,
            "target_key": work.target_key,
            "kind": work.kind,
            "unit_key": work.unit_key,
            "source_ref_json": json.dumps(work.source_ref.to_dict(), ensure_ascii=False),
            "force": bool(work.force),
        } for work in items]
        target_key = items[0].target_key if items else ""
        return int(grape_context_queue_upsert_evolution(
            payload, target_key, fingerprint,
            float(min_regeneration_interval), self.clock.now()) or 0)

    def claim_due(self, target_key: str | None, now: float) -> WorkItem | None:
        from src.domains.mgmt.public import grape_context_queue_claim_due

        settings = self.config.settings() or {}
        row = grape_context_queue_claim_due(
            target_key, float(now),
            lease_seconds=float(settings.get("claim_lease_seconds", 900)))
        return self._decode(row) if row else None

    def mark_ready(self, work: WorkItem, generated: Generated, files: FileSet,
                   aggregate_delta: AggregateDelta | None = None) -> None:
        from src.domains.mgmt.public import grape_context_queue_mark_ready

        grape_context_queue_mark_ready(
            work.id,
            work.source_hash,
            json.dumps(generated.to_dict(), ensure_ascii=False),
            json.dumps(files.to_dict(), ensure_ascii=False),
            json.dumps(aggregate_delta.to_dict(), ensure_ascii=False) if aggregate_delta else "",
            self.clock.now(),
            float(work.next_retry_at),
        )

    def fail(self, work: WorkItem, delay_seconds: float, error: str = "") -> None:
        from src.domains.mgmt.public import grape_context_queue_fail

        attempts = work.attempts + 1
        next_retry = self.clock.now() + max(0.0, float(delay_seconds))
        grape_context_queue_fail(
            work.id, attempts, next_retry, sanitize_error(error), self.clock.now(),
            float(work.next_retry_at))

    def finish(self, work_id: str, lease: float | None = None) -> None:
        from src.domains.mgmt.public import grape_context_queue_delete

        grape_context_queue_delete(work_id, lease)

    def complete_batch(self, work_ids: list[str]) -> None:
        from src.domains.mgmt.public import grape_context_queue_delete_batch

        grape_context_queue_delete_batch(list(work_ids or []))

    def list_ready(self, target_key: str | None = None,
                   limit: int | None = None) -> list[WorkItem]:
        from src.domains.mgmt.public import grape_context_queue_list_ready

        if limit is None:
            settings = self.config.settings() or {}
            limit = int(settings.get("list_ready_limit", 50) or 50)
        rows = grape_context_queue_list_ready(target_key, limit=limit)
        return [self._decode(row) for row in rows]

    def stats(self) -> dict[str, dict[str, float]]:
        from src.domains.mgmt.public import grape_context_queue_stats

        return grape_context_queue_stats()

    def claim_webhook_event(self, now: float, lease_seconds: float = 900.0) -> dict | None:
        from src.domains.mgmt.public import grape_context_webhook_claim

        return grape_context_webhook_claim(float(now), lease_seconds=float(lease_seconds))

    def finish_webhook_event(self, event_id: str, lease: float) -> None:
        from src.domains.mgmt.public import grape_context_webhook_finish

        grape_context_webhook_finish(event_id, lease)

    def fail_webhook_event(self, event_id: str, attempts: int, delay_seconds: float,
                           error: str, lease: float) -> None:
        from src.domains.mgmt.public import grape_context_webhook_fail

        now = self.clock.now()
        grape_context_webhook_fail(
            event_id, attempts, now + max(0.0, float(delay_seconds)),
            sanitize_error(error), lease, now)

    def purge_webhook_events(self, now: float, retention_seconds: float) -> int:
        from src.domains.mgmt.public import grape_context_webhook_purge

        return int(grape_context_webhook_purge(
            float(now) - max(0.0, float(retention_seconds))) or 0)

    def aggregate_due(self, target_key: str, kind: str, now: float) -> AggregateSchedule | None:
        from src.domains.mgmt.public import grape_context_queue_aggregate_due

        row = grape_context_queue_aggregate_due(target_key, kind, now)
        if not row:
            return None
        return AggregateSchedule(
            target_key=str(row.get("target_key") or target_key),
            kind=str(row.get("kind") or kind),
            last_run_at=float(row.get("last_run_at") or 0),
            next_due_at=float(row.get("next_due_at") or 0),
        )

    def mark_aggregate_done(self, target_key: str, kind: str, now: float,
                            next_due_at: float) -> None:
        from src.domains.mgmt.public import grape_context_queue_mark_aggregate_done

        grape_context_queue_mark_aggregate_done(target_key, kind, now, next_due_at)

    def request_aggregate(self, target_key: str, kind: str, now: float) -> None:
        from src.domains.mgmt.public import grape_context_queue_request_aggregate

        grape_context_queue_request_aggregate(target_key, kind, now)

    def defer_aggregate(self, target_key: str, kind: str, next_due_at: float) -> None:
        from src.domains.mgmt.public import grape_context_queue_defer_aggregate

        grape_context_queue_defer_aggregate(target_key, kind, next_due_at)

    def publish_next_retry_at(self, target_key: str) -> float:
        from src.domains.mgmt.public import grape_context_target_publish_next_retry_at

        return grape_context_target_publish_next_retry_at(target_key)

    def publish_blocked(self, target_key: str) -> bool:
        from src.domains.mgmt.public import grape_context_target_publish_blocked

        return bool(grape_context_target_publish_blocked(target_key))

    def record_publish_failure(self, target_key: str, delay_seconds: float,
                               error: str = "") -> None:
        from src.domains.mgmt.public import grape_context_target_record_publish_failure

        grape_context_target_record_publish_failure(
            target_key, delay_seconds, sanitize_error(error), self.clock.now())

    def record_publish_permanent_failure(self, target_key: str, error: str = "") -> None:
        from src.domains.mgmt.public import (
            grape_context_target_record_publish_permanent_failure,
        )

        grape_context_target_record_publish_permanent_failure(
            target_key, sanitize_error(error))

    def clear_publish_failure(self, target_key: str) -> None:
        from src.domains.mgmt.public import grape_context_target_clear_publish_failure

        grape_context_target_clear_publish_failure(target_key)
