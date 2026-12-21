from __future__ import annotations

from src.domains.grape_context.domain.models import (
    AggregateRequest,
    AggregateResult,
    ExtractRequest,
    Generated,
)


class ExtractorAdapter:
    def __init__(self, config, llm_backend, worker_backend):
        self.config = config
        self.llm_backend = llm_backend
        self.worker_backend = worker_backend

    def _backend(self):
        settings = self.config.settings() or {}
        name = str(settings.get("extractor_backend") or "llm").lower()
        if name == "worker":
            return self.worker_backend
        return self.llm_backend

    def extract(self, request: ExtractRequest) -> Generated:
        result = self._backend().extract(request)
        if isinstance(result, Generated):
            return result
        return Generated(kind=request.kind, payload=result if isinstance(result, dict) else {})

    def aggregate(self, request: AggregateRequest) -> AggregateResult:
        result = self._backend().aggregate(request)
        if isinstance(result, AggregateResult):
            return result
        return AggregateResult(kind=request.kind,
                               payload=result if isinstance(result, dict) else {})
