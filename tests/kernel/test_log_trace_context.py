import logging
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.api.server_common import _trace_ids_from_traceparent
from src.kernel.config import (
    _RequestIdFilter,
    span_id_var,
    trace_id_var,
)

TRACE = "0123456789abcdef0123456789abcdef"
SPAN = "fedcba9876543210"


def test_parse_valid_traceparent():
    assert _trace_ids_from_traceparent(f"00-{TRACE}-{SPAN}-01") == (TRACE, SPAN)


def test_parse_uppercase_normalized():
    assert _trace_ids_from_traceparent(f"00-{TRACE.upper()}-{SPAN.upper()}-01") == (TRACE, SPAN)


def test_parse_invalid_values():
    for bad in ("", "00", "00-short-span-01", f"00-{TRACE}-short-01",
                f"00-{TRACE}-{SPAN}", "00-" + "z" * 32 + f"-{SPAN}-01"):
        assert _trace_ids_from_traceparent(bad) == ("", ""), bad


def test_filter_falls_back_to_context_vars():
    tok_t = trace_id_var.set(TRACE)
    tok_s = span_id_var.set(SPAN)
    try:
        record = logging.LogRecord("devops-bot", logging.INFO, __file__, 1, "hello", None, None)
        assert _RequestIdFilter().filter(record) is True
        assert getattr(record, "trace_id") == TRACE
        assert getattr(record, "span_id") == SPAN
    finally:
        trace_id_var.reset(tok_t)
        span_id_var.reset(tok_s)


def test_filter_empty_without_span_or_vars():
    record = logging.LogRecord("devops-bot", logging.INFO, __file__, 1, "hello", None, None)
    _RequestIdFilter().filter(record)
    assert getattr(record, "trace_id") == ""
    assert getattr(record, "span_id") == ""
