import asyncio
import json

import pytest

from src.domains.runtime.engine import cloud_worker as cw
from src.kernel import prompt_builder as pb


class _Res:
    def __init__(self, stdout):
        self.stdout = stdout


class _Handle:
    def __init__(self, stdout):
        self._s = stdout

    def wait(self):
        return _Res(self._s)


class _Sandbox:
    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.calls = []

    def run_command(self, cmd, timeout=None):
        self.calls.append(cmd)
        idx = min(len(self.calls) - 1, len(self._outputs) - 1)
        return _Handle(self._outputs[idx])


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _sleep(_s):
        return None

    monkeypatch.setattr(cw.asyncio, "sleep", _sleep)
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", "0")


def test_egress_probe_retries_dns_timeout_and_recovers(monkeypatch):
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    sb = _Sandbox([
        "http_code=000\ncurl: (28) Resolving timed out after 8000 ms\n rc=28",
        "http_code=000\ncurl: (28) Resolving timed out after 8000 ms\n rc=28",
        "http_code=200\n rc=0",
    ])
    ok, msg, url, _kind = asyncio.run(cw._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert ok is True
    assert "200" in msg
    assert len(sb.calls) == 3
    assert url.endswith("/api/health")


def test_egress_probe_exhausts_retries_with_structured_redacted_detail(monkeypatch):
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    sb = _Sandbox(["http_code=000\ncurl: (28) Connection timed out\n rc=28"])
    ok, msg, url, _kind = asyncio.run(cw._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://user:secret@127.0.0.1:8080/api?token=abc"}))
    assert ok is False
    assert len(sb.calls) == 3
    assert "rc=28" in msg
    assert "attempts=3" in msg
    assert "error_type=timeout" in msg
    assert "secret" not in msg
    assert "token" not in msg
    assert "127.0.0.1" not in msg
    assert url.endswith("/api/health")


def test_egress_budget_defaults_to_15s_and_attempts_stay_bounded(monkeypatch):
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_BUDGET", raising=False)
    assert cw._egress_probe_budget_seconds() == 15.0
    sb = _Sandbox(["http_code=000\ncurl: (28) Connection timed out\n rc=28"])
    asyncio.run(cw._probe_sandbox_egress(sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert len(sb.calls) == 3
    import re as _re
    for cmd in sb.calls:
        _m = _re.search(r"-m (\d+) ", cmd)
        assert _m and 1 <= int(_m.group(1)) <= 15


def test_egress_probe_redacts_private_ip_and_internal_host_in_curl_output():
    sb = _Sandbox([
        "http_code=000\ncurl: (28) Failed to connect to 192.168.0.59 port 8080: "
        "Connection timed out\nCould not resolve host: api.node.local\n rc=28",
    ])
    ok, msg, _url, _kind = asyncio.run(cw._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert ok is False
    assert "192.168.0.59" not in msg
    assert "api.node.local" not in msg
    out = cw._build_egress_failure_result(
        msg, "http://x:8080/api/health", sandbox_id="sbx-1",
        ctx={"candidate_index": 0, "probe_kind": "transient"})
    body = json.dumps(out, ensure_ascii=False)
    assert "192.168.0.59" not in body
    assert "api.node.local" not in body
    assert "redacted-host" in body
    assert "to redacted-host" in msg and "toredacted" not in msg


def test_probe_redact_text_keeps_ports_and_curl_keywords():
    assert cw._probe_redact_text("Resolving timed out 10.1.2.3:53") == (
        "Resolving timed out redacted-host:53")
    assert cw._probe_redact_text("host=api.internal:8443") == (
        "host=redacted-host:8443")
    assert cw._probe_redact_text(
        "curl: (7) Failed to connect to 192.168.0.59 port 443") == (
        "curl: (7) Failed to connect to redacted-host port 443")
    assert cw._probe_redact_text("Could not resolve host: api.node.local") == (
        "Could not resolve host: redacted-host")
    # Single-label internal hosts which look like English words must still
    # be redacted; only curl prose ("Resolving timed out ...") is skipped.
    assert cw._probe_redact_text("could not resolve host: timed") == (
        "could not resolve host: redacted-host")
    assert cw._probe_redact_text("host=redis:6379") == (
        "host=redacted-host:6379")
    assert cw._probe_redact_text("connected to out:6379") == (
        "connected to redacted-host:6379")
    assert cw._probe_redact_text("Failed to connect to port port 80") == (
        "Failed to connect to redacted-host port 80")
    assert cw._probe_redact_text("Resolving redis:53") == (
        "Resolving redacted-host:53")


def test_egress_probe_deadline_starts_after_sandbox_prepare(monkeypatch):
    import types
    clock = {"t": 1000.0}
    monkeypatch.setattr(cw, "time", types.SimpleNamespace(monotonic=lambda: clock["t"]))
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_BUDGET", raising=False)
    budget = cw._EgressProbeBudget(cw._egress_probe_budget_seconds())

    # 候选一建箱耗时不计入探测预算
    clock["t"] += 30.0
    started = clock["t"]
    sb1 = _Sandbox(["http_code=000\ncurl: (28) Connection timed out\n rc=28"])
    asyncio.run(cw._probe_sandbox_egress(
        sb1, {"GRAPE_SERVER_URL": "http://x:8080"}, deadline=budget.deadline()))
    assert "-m 15 " in sb1.calls[0]
    clock["t"] += 6.0
    budget.account(started)
    assert budget.remaining() == 9.0

    # 候选二建箱耗时同样不计入，且只能用到剩下的 9s 预算
    clock["t"] += 20.0
    sb2 = _Sandbox(["http_code=000\ncurl: (28) Connection timed out\n rc=28"])
    asyncio.run(cw._probe_sandbox_egress(
        sb2, {"GRAPE_SERVER_URL": "http://x:8080"}, deadline=budget.deadline()))
    assert "-m 9 " in sb2.calls[0]


def test_egress_probe_endpoint_display_redacts_internal_host_suffixes():
    for host in ("api.node.svc", "api.node.lan", "api.node.localdomain",
                 "api.node.home.arpa", "api.node.cluster.local"):
        shown = cw._probe_endpoint_display(f"http://{host}:8080/api/health")
        assert host not in shown and shown.startswith("redacted-host:8080")
    assert cw._probe_endpoint_display(
        "http://93.184.216.34:8080/api/health") == "93.184.216.34:8080/api/health"


def test_egress_failure_result_carries_frames_diagnostics_and_redaction():
    out = cw._build_egress_failure_result(
        "grape API 不可达: HTTP 000 (curl rc=28) attempts=3 elapsed_ms=8123",
        "http://user:secret@127.0.0.1:8080/api/health?token=abc",
        sandbox_id="sbx-1", ctx={"candidate_index": 1})
    assert out["_error"] == "egress_blocked"
    assert out["sandbox_id"] == "sbx-1"
    assert out["_error_code"] == "EGRESS_BLOCKED"
    assert out["error_frames"] and out["diagnostics"]
    diag = out["diagnostics"][0]
    assert diag["error_code"] == "EGRESS_BLOCKED"
    assert diag["attempts"] == 3
    assert diag["retries"] == 2
    assert diag["elapsed_ms"] == 8123
    assert diag["error_type"] == "timeout"
    assert diag["candidate_index"] == 1
    assert diag["candidate"]
    assert "127.0.0.1" not in json.dumps(out, ensure_ascii=False)
    assert "secret" not in json.dumps(out, ensure_ascii=False)
    assert "token" not in json.dumps(out, ensure_ascii=False)
    assert "/api/health" in diag["endpoint"]


def test_egress_probe_budget_exhausted_fails_closed_with_detail(monkeypatch):
    import types
    clock = {"t": 0.0}

    def _mono():
        clock["t"] += 0.6
        return clock["t"]

    monkeypatch.setattr(cw, "time", types.SimpleNamespace(monotonic=_mono))
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BUDGET", "1")
    sb = _Sandbox(["http_code=000\ncurl: (28) Connection timed out\n rc=28"])
    res = asyncio.run(cw._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    ok, msg, _url, _kind = res
    assert ok is False
    assert "budget_exhausted=true" in msg
    assert res.meta["budget_exhausted"] is True
    assert res.meta["attempts"] == 1


def test_egress_probe_deadline_exhausted_reports_zero_attempts_and_capped_wait(monkeypatch):
    import time as _time
    calls = []

    class _TimedSandbox:
        def run_command(self, cmd, timeout=None):
            calls.append(timeout)
            return _Handle("http_code=000\ncurl: (28) Connection timed out\n rc=28")

    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", "0")
    res = asyncio.run(cw._probe_sandbox_egress(
        _TimedSandbox(), {"GRAPE_SERVER_URL": "http://x:8080"},
        deadline=_time.monotonic() - 0.1))
    ok, msg, _url, _kind = res
    assert ok is False
    assert calls == []
    assert "attempts=0" in msg
    assert res.meta["attempts"] == 0
    out = cw._build_egress_failure_result(
        msg, "http://x:8080/api/health", sandbox_id="sbx-0",
        ctx={"candidate_index": 0, "probe_meta": res.meta, "probe_kind": _kind})
    assert out["diagnostics"][0]["attempts"] == 0
    assert out["diagnostics"][0]["retries"] == 0

    calls.clear()
    deadline = _time.monotonic() + 0.5
    asyncio.run(cw._probe_sandbox_egress(
        _TimedSandbox(), {"GRAPE_SERVER_URL": "http://x:8080"}, deadline=deadline))
    assert calls and all(t <= 0.6 for t in calls)


def test_business_probe_timeout_is_not_cached_but_connect_error_is_short_cached(monkeypatch):
    monkeypatch.delenv("GRAPE_BUSINESS_API_PROBE_SHORT_NEGATIVE_TTL", raising=False)
    pb._clear_business_probe_cache()
    calls = []
    try:
        monkeypatch.setattr(pb, "_remember_probe_result",
                            lambda *a, **k: calls.append((a, k)))
        monkeypatch.setattr(pb, "_BUSINESS_PROBE_RETRY_BACKOFFS", ())
        timeout_detail = {
            "base": "https://api.example.test",
            "stages": [{"stage": "health", "ok": False, "error_type": "timeout",
                        "elapsed_ms": 3000.0, "status": 0}],
            "elapsed_ms": 3000.0,
        }
        monkeypatch.setattr(pb, "_run_business_probe_attempt",
                            lambda base, budget: (False, timeout_detail))
        assert pb._probe_business_api("https://api.example.test") is False
        assert calls == [], "timeout must not enter negative cache"

        mixed_detail = {
            "base": "https://api.example.test",
            "stages": [
                {"stage": "health", "ok": False, "error_type": "timeout",
                 "elapsed_ms": 3000.0, "status": 0},
                {"stage": "issues", "ok": False, "error_type": "budget_exhausted",
                 "elapsed_ms": 0.0, "status": 0, "skipped": False},
            ],
            "elapsed_ms": 3000.0,
        }
        monkeypatch.setattr(pb, "_run_business_probe_attempt",
                            lambda base, budget: (False, mixed_detail))
        assert pb._probe_business_api("https://api.example.test") is False
        assert calls == [], "mixed timeout+budget_exhausted must not enter negative cache"

        connect_detail = {
            "base": "https://api.example.test",
            "stages": [{"stage": "health", "ok": False, "error_type": "connect_error",
                        "elapsed_ms": 100.0, "status": 0}],
            "elapsed_ms": 100.0,
        }
        monkeypatch.setattr(pb, "_run_business_probe_attempt",
                            lambda base, budget: (False, connect_detail))
        assert pb._probe_business_api("https://api.example.test") is False
        assert len(calls) == 1
        assert calls[0][1].get("ttl", 0) <= 5.0
    finally:
        pb._clear_business_probe_cache()


def test_failure_layer_classification_and_anomaly_detection():
    from src.domains.runtime.engine.failure_layers import (
        ANOMALY_EGRESS_BLOCKED_NO_DETAIL,
        ANOMALY_NONE,
        ANOMALY_UNKNOWN_TERMINATION_MISREPORT,
        classify_task_failure_layer,
        detect_failure_anomaly,
    )
    from src.domains.runtime.agents.failure_info import build_failure_info

    assert classify_task_failure_layer("EGRESS_BLOCKED", "") == "egress"
    assert classify_task_failure_layer("", "silent timeout after 600s") == "executor_timeout"
    assert classify_task_failure_layer("LLM_WAF_BLOCKED", "") == "model_waf"
    assert classify_task_failure_layer(
        "", "x", [{"error_code": "SERVER_URL_DEGRADED"}]) == "dispatch_probe"
    assert detect_failure_anomaly(
        "egress", "EGRESS_BLOCKED", "egress_blocked",
        [{"error_code": "EGRESS_BLOCKED", "message": "egress_blocked"}]
    ) == ANOMALY_EGRESS_BLOCKED_NO_DETAIL
    assert detect_failure_anomaly(
        "egress", "EGRESS_BLOCKED", "egress_blocked",
        [{"error_code": "EGRESS_BLOCKED", "endpoint": "h/api/health", "attempts": 2}]
    ) == ANOMALY_NONE
    assert detect_failure_anomaly(
        "executor_timeout", "", "unknown_termination silent timeout", []
    ) == ANOMALY_UNKNOWN_TERMINATION_MISREPORT
    info = build_failure_info(
        error_code="EGRESS_BLOCKED", message="egress_blocked", phase="workspace",
        error_type="EgressBlocked")
    assert info.get("failure_layer") == "egress"


def test_fail_task_persists_incoming_egress_frames_and_layer(monkeypatch):
    from types import SimpleNamespace
    from src.domains.runtime.engine import service

    captured = {}
    monkeypatch.setattr(service, "_format_failure_error", lambda err: (str(err), None))
    monkeypatch.setattr(service, "_task_errors_json", lambda tid: [])
    monkeypatch.setattr(service, "update_task_status", lambda *a, **k: captured.update(k))
    monkeypatch.setattr(service, "_note_capacity_failure", lambda *a, **k: None)
    state = SimpleNamespace(
        task_id="t1", error="egress_blocked at dispatch", exit_code=-1,
        error_code="EGRESS_BLOCKED",
        task_errors=[{"error_code": "EGRESS_BLOCKED", "message": "egress_blocked",
                      "endpoint": "obs.example.com/api/health",
                      "attempts": 3, "elapsed_ms": 4200}],
        archived_hint=None, upstream_hint=None, term_rd=None,
        terminal_status="failed", result_show="", task={})
    service._fail_task_errors_and_status_update(state)
    errs = json.loads(captured["errors"])
    assert any(isinstance(e, dict) and e.get("failure_layer") == "egress" for e in errs)
    assert any(isinstance(e, dict) and e.get("attempts") == 3
               and e.get("endpoint") == "obs.example.com/api/health" for e in errs)

def test_business_probe_last_detail_expires_and_returns_by_ttl(monkeypatch):
    pb._clear_business_probe_cache()
    base = "https://api.example.test"
    clock = {"now": 100.0}

    def _attempt(_b, _budget):
        return False, {"base": base, "stages": [{"stage": "health", "ok": False, "error_type": "timeout"}]}

    monkeypatch.setattr(pb.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(pb, "_run_business_probe_attempt", _attempt)
    monkeypatch.setattr(pb, "_BUSINESS_PROBE_RETRY_BACKOFFS", ())
    try:
        assert pb._probe_business_api(base) is False
        assert pb._probe_detail(base)["stages"][0]["error_type"] == "timeout"
        clock["now"] += pb._business_probe_ttl() + 10.0
        assert pb._probe_detail(base) == {}
        assert base not in pb._business_probe_last_detail
    finally:
        pb._clear_business_probe_cache()


def test_business_probe_detail_prefers_newer_timeout_detail(monkeypatch):
    pb._clear_business_probe_cache()
    base = "https://api.example.test"
    clock = {"now": 100.0}
    old_detail = {"stages": [{"stage": "health", "ok": False, "error_type": "http_502"}]}
    new_detail = {"stages": [{"stage": "health", "ok": False, "error_type": "timeout"}]}

    def _attempt(_b, _budget):
        return False, new_detail

    monkeypatch.setattr(pb.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(pb, "_run_business_probe_attempt", _attempt)
    monkeypatch.setattr(pb, "_BUSINESS_PROBE_RETRY_BACKOFFS", ())
    try:
        pb._remember_probe_result(base, False, old_detail, ttl=600.0)
        clock["now"] += 900.0
        assert pb._probe_business_api(base) is False
        assert pb._probe_detail(base)["stages"][0]["error_type"] == "timeout"
    finally:
        pb._clear_business_probe_cache()
