from __future__ import annotations

import os
import time

from .wiring import get_service


def _interval() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS", "60") or 60))
    except ValueError:
        return 60.0


def _max_jobs_default() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_CONTEXT_MAX_JOBS", "16") or 16))
    except ValueError:
        return 16


def _lease_seconds_default() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_CONTEXT_LEASE_SECONDS", "450") or 450))
    except ValueError:
        return 450.0


def _maintenance_interval_default() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_CONTEXT_MAINTENANCE_INTERVAL_SECONDS", "3600") or 3600))
    except ValueError:
        return 3600.0


class ContextScheduler:
    def __init__(self, service=None, *, max_jobs: int | None = None,
                 lease_seconds: float | None = None) -> None:
        self.service = service
        self.max_jobs = int(max_jobs) if max_jobs is not None else _max_jobs_default()
        self.lease_seconds = float(lease_seconds) if lease_seconds is not None else _lease_seconds_default()
        self.maintenance_interval = _maintenance_interval_default()
        self._last_maintenance = 0.0

    def _service(self):
        return self.service or get_service()

    def handle_webhook(self, scope: str, provider: str, event_header: str, payload: dict, delivery_id: str = "") -> str:
        if not delivery_id:
            return ""
        inserted = self._service().ingest_delivery(scope, provider, event_header, payload, delivery_id)
        return delivery_id if inserted else ""

    def run_once(self) -> dict:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span("context.scheduler.run_once"), feature_profile(
                {"feature": "context", "op": "scheduler_run"}):
            return self._run_once()

    def _run_once(self) -> dict:
        service = self._service()
        deliveries = service.consume_deliveries(limit=self.max_jobs)
        processed = service.due_scan(limit=self.max_jobs, lease_seconds=self.lease_seconds)
        published = service.publish_ready_jobs(limit=self.max_jobs)
        flush = getattr(service.queue, "flush_access", None)
        if callable(flush):
            flush()
        now = time.time()
        purged = {}
        if now - self._last_maintenance > self.maintenance_interval:
            purged = service.maintenance()
            self._last_maintenance = now
        return {
            "deliveries": deliveries,
            "processed": processed,
            "published": published,
            "purged": purged,
        }

    def loop(self) -> None:
        interval = _interval()
        while True:
            try:
                self.run_once()
            except Exception as exc:
                from src.kernel.config import log
                log.warning(f"context scheduler loop failed: {exc}")
            time.sleep(interval)
