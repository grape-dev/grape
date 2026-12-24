
from __future__ import annotations

from src.kernel.otel import (
    _RelayBackoffPolicy,
    _RelaySpanExporter,
    current_trace_context_headers,
    end_db_span,
    external_call_span,
    init_otel,
    instrument_fastapi,
    otel_enabled,
    resume_trace_context,
    snapshot_trace_context,
    start_db_span,
    start_external_span,
    relay_failure_kind,
    start_task_span,
)
