
from __future__ import annotations

import os
from typing import Optional


def otlp_enabled() -> bool:
    return bool(os.environ.get("GRAPE_OTLP_ENDPOINT", "").strip())


def setup_tracing(service_default: str) -> Optional[object]:
    if not otlp_enabled():
        return None

    endpoint = os.environ["GRAPE_OTLP_ENDPOINT"].strip()
    service = os.environ.get("GRAPE_TRACE_SERVICE", "").strip() or service_default
    try:
        ratio = float(os.environ.get("GRAPE_TRACE_RATIO", "0.2"))
    except ValueError:
        ratio = 0.2

    from opentelemetry import trace
    existing = trace.get_tracer_provider()
    if type(existing).__name__ != "ProxyTracerProvider":
        return existing

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    resource = Resource.create({
        "service.name": service,
        "service.namespace": "grape",
        "deployment.environment": os.environ.get("GRAPE_TRACE_ENV", "dev"),
    })
    provider = TracerProvider(
        resource=resource,
        sampler=ParentBased(TraceIdRatioBased(ratio)),
    )
    exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    excluded = os.environ.get(
        "GRAPE_TRACE_EXCLUDE", "health,healthz,readyz,metrics,api/ping"
    ).split(",")
    globals()["_PENDING_FASTAPI_EXCLUDE"] = ",".join(p.strip() for p in excluded if p.strip())

    try:
        from opentelemetry.instrumentation.requests import RequestsInstrumentor
        RequestsInstrumentor().instrument()
    except Exception:
        pass

    return provider


def instrument_fastapi_app(app) -> None:
    pending = globals().get("_PENDING_FASTAPI_EXCLUDE")
    if not otlp_enabled() or pending is None:
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    FastAPIInstrumentor.instrument_app(app, excluded_urls=pending)
    globals()["_PENDING_FASTAPI_EXCLUDE"] = None
