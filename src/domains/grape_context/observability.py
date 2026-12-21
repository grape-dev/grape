from __future__ import annotations

from contextlib import contextmanager

from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile


@contextmanager
def observed(operation: str, attrs: dict | None = None):
    """Trace span + Pyroscope feature tag for a grape-context operation."""
    with feature_span(f"grape_context.{operation}", attrs or {}) as span:
        with feature_profile({"feature": "grape_context", "operation": operation}):
            yield span
