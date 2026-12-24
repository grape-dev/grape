import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability.trace import _task_item
from src.domains.runtime.engine.service import _token_diag_entry
from src.domains.runtime.engine.service import SESSION_TOKEN_ISSUE_FAILED

DIAG = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, "signer boom")


def _row(**kw):
    base = {"id": "t_x", "status": "failed", "runtime_id": 0, "created_at": "",
            "started_at": "", "completed_at": "", "errors": "", "stderr": "",
            "result_text": "", "repo_key": "gitcode:o/r", "issue_id": "", "event_seq": 0}
    base.update(kw)
    return base


def test_trace_failure_reason_skips_diagnostic_only_errors():
    row = _row(errors=json.dumps([DIAG], ensure_ascii=False),
               result_text="engine exit_code=127: opencode not found")
    item = _task_item(row, {}, [], False)
    assert "engine exit_code=127" in item["failure_reason"], item["failure_reason"]
    assert "session token" not in item["failure_reason"].lower(), item["failure_reason"]


def test_trace_failure_reason_keeps_real_error_next_to_diagnostic():
    real = {"error_code": "REAL_FAIL", "reason": "db down"}
    row = _row(errors=json.dumps([DIAG, real], ensure_ascii=False))
    item = _task_item(row, {}, [], False)
    assert "db down" in item["failure_reason"], item["failure_reason"]
    assert "session token" not in item["failure_reason"].lower(), item["failure_reason"]


def test_trace_failure_reason_keeps_non_json_errors():
    row = _row(errors="boom: legacy plain text")
    item = _task_item(row, {}, [], False)
    assert "boom: legacy plain text" in item["failure_reason"]


def test_summarize_task_errors_drops_diagnostics():
    from src.domains.runtime.public import summarize_task_errors

    raw = json.dumps([DIAG, {"error_code": "REAL_FAIL", "reason": "db down"}],
                     ensure_ascii=False)
    out = summarize_task_errors(raw)
    joined = " ".join(out)
    assert "db down" in joined, out
    assert "session token" not in joined.lower(), out
    assert all(isinstance(x, str) for x in out)


def test_summarize_task_errors_passthrough_and_limit():
    from src.domains.runtime.public import summarize_task_errors

    assert summarize_task_errors("") == []
    assert summarize_task_errors("plain text failure") == ["plain text failure"]
    many = json.dumps([{"reason": f"e{i}"} for i in range(9)], ensure_ascii=False)
    assert len(summarize_task_errors(many, limit=5)) == 5


def test_timeline_failure_reason_uses_shared_strip():
    import src.domains.insight.observability.trace as trace_mod
    src = open(trace_mod.__file__, encoding="utf-8").read()
    assert "strip_task_diagnostics" in src, "trace 必须复用统一过滤口径"
