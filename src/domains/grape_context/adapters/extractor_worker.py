from __future__ import annotations

import json
import time

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.domain.errors import TransientError, ValidationError
from src.kernel.config import log
from src.domains.grape_context.domain.models import (
    AggregateRequest,
    AggregateResult,
    ExtractRequest,
    Generated,
)


class WorkerExtractorBackend:
    def __init__(self, config, clock):
        self.config = config
        self.clock = clock

    def _settings(self) -> dict:
        settings = self.config.settings() or {}
        worker = dict(settings.get("worker") or {})
        if not worker.get("agent_session_id"):
            raise ValidationError("grape-context worker backend is not configured")
        if not (int(worker.get("runtime_id") or 0) or worker.get("pool_agent_type")):
            raise ValidationError("worker backend requires runtime_id or pool_agent_type")
        return worker

    def _run(self, prompt: str) -> dict:
        cfg = self._settings()
        started = time.monotonic()
        try:
            from src.domains.runtime.engine.service import enqueue_task
            from src.domains.runtime.public import tasks_result_texts

            task_id = enqueue_task(
                agent_session_id=cfg["agent_session_id"],
                runtime_id=int(cfg.get("runtime_id") or 0),
                pool_agent_type=str(cfg.get("pool_agent_type") or ""),
                agent_type=str(cfg.get("agent_type") or "issue"),
                repo_key=str(cfg.get("repo_key") or ""),
                issue_id=str(cfg.get("issue_id") or ""),
                cwd=str(cfg.get("cwd") or ""),
                prompt=prompt,
                event_type="grape_context_extract",
            )
        except ValidationError:
            raise
        except Exception as exc:
            raise TransientError(f"worker task enqueue failed: {exc}") from exc
        if isinstance(task_id, (tuple, list)) and task_id:
            task_id = task_id[0]
        if not task_id:
            raise TransientError("worker task enqueue returned no task id")
        log.info(
            f"grape-context worker request task={task_id} status=enqueued "
            f"duration_ms={(time.monotonic() - started) * 1000:.0f}")
        timeout = float(cfg.get("timeout_seconds", 600) or 600)
        poll = max(0.1, float(cfg.get("poll_interval", 2) or 2))
        deadline = time.monotonic() + timeout
        last_error = ""
        logged_error = ""
        while time.monotonic() < deadline:
            try:
                results = tasks_result_texts([task_id])
                text = str(results.get(task_id) or "").strip()
            except Exception as exc:
                message = f"{type(exc).__name__}: {sanitize_error(exc)}"
                last_error = message
                if message != logged_error:
                    log.warning(
                        f"grape-context worker result poll failed task={task_id}: {message}")
                    logged_error = message
                text = ""
            if text:
                try:
                    result = json.loads(text)
                except Exception as exc:
                    raise ValidationError(
                        f"worker result is not valid JSON: {sanitize_error(exc, 200)}") from exc
                log.info(
                    f"grape-context worker request task={task_id} status=completed "
                    f"duration_ms={(time.monotonic() - started) * 1000:.0f}")
                return result
            self.clock.sleep(poll)
        duration_ms = (time.monotonic() - started) * 1000
        log.warning(
            f"grape-context worker request task={task_id} status=timeout "
            f"duration_ms={duration_ms:.0f} last_error={last_error}")
        if last_error:
            raise TransientError(f"worker extraction timed out (last error: {last_error})")
        raise TransientError("worker extraction timed out")

    def extract(self, request: ExtractRequest) -> Generated:
        payload = self._run(request.prompt)
        return Generated(kind=request.kind, payload=payload if isinstance(payload, dict) else {})

    def aggregate(self, request: AggregateRequest) -> AggregateResult:
        payload = self._run(request.prompt)
        return AggregateResult(kind=request.kind,
                               payload=payload if isinstance(payload, dict) else {})
