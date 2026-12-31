import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone, timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.agents.sandbox import alert as alert_mod
from src.domains.runtime.agents.sandbox.alert import (
    AlertEngine, AlertStreamHub, SecurityCircuitBreaker,
    wrap_streaming_audit,
)
from src.domains.runtime.agents.sandbox.audit import FileAuditLogger
from src.domains.runtime.agents.sandbox.backends.bwrap import BwrapSandbox
from src.domains.runtime.agents.sandbox.backends.cubesandbox import (
    CubeSandboxInstance, CubeSandboxProvider,
)
from src.domains.runtime.agents.sandbox.backends.devbox import (
    DevBoxSandbox, DevBoxProvider,
)
from src.domains.runtime.agents.sandbox.types import SandboxState
from src.domains.runtime.routes import llm_proxy as lp


def _ts(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _evt(kind="network_decision", outcome="allow", task_id="task-1",
         host="", method="", path="", detail=None, ts=None):
    return {
        "ts": ts or _ts(), "task_id": task_id, "kind": kind, "outcome": outcome,
        "host": host, "method": method, "path": path, "detail": detail or {},
    }


class _FakeAudit:
    def __init__(self):
        self.events = []

    def log(self, event):
        self.events.append(event)

    def get_events_by_task(self, task_id):
        return []


class _FakeNetwork:
    def __init__(self, fail=False):
        self.started = False
        self.stopped = False
        self.fail = fail

    def start(self, task_id):
        self.started = True

    def stop(self):
        self.stopped = True
        if self.fail:
            raise RuntimeError("stop failed")


class _FakeLimiter:
    def __init__(self):
        self.prepared = False
        self.released = False

    def prepare(self):
        self.prepared = True

    def wrap_self_attach(self, cmd):
        return cmd

    def release(self):
        self.released = True


class _FakeSeccomp:
    def __init__(self):
        self.closed = False

    def open(self):
        return -1

    def args(self):
        return []

    def close(self):
        self.closed = True


class TestBwrapKill:
    def test_kill_terminates_process_group_and_stops_network(self):
        net = _FakeNetwork()
        lim = _FakeLimiter()
        sec = _FakeSeccomp()
        sb = BwrapSandbox(
            cwd="/tmp", exec_backend="test", task_id="task-kill-pg",
            network=net, limiter=lim, seccomp=sec, audit=_FakeAudit(),
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        try:
            sb.register_process(proc)
            sb._state = SandboxState.ACTIVE
            ok = sb.kill()
            assert ok is True
            proc.wait(timeout=5)
            assert proc.poll() is not None
            assert net.stopped is True
            assert lim.released is True
            assert sec.closed is True
            assert sb.state == SandboxState.CLEANED
            assert sb.kill() is True
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_kill_reports_failure_when_network_stop_fails(self):
        sb = BwrapSandbox(
            cwd="/tmp", exec_backend="test", task_id="task-kill-fail",
            network=_FakeNetwork(fail=True), limiter=_FakeLimiter(),
            seccomp=_FakeSeccomp(), audit=_FakeAudit(),
        )
        sb._state = SandboxState.ACTIVE
        assert sb.kill() is False
        assert sb.state == SandboxState.ACTIVE

    def test_kill_returns_false_after_cleaned(self):
        sb = BwrapSandbox(
            cwd="/tmp", exec_backend="test", task_id="task-kill-cleaned",
            network=_FakeNetwork(), limiter=_FakeLimiter(),
            seccomp=_FakeSeccomp(), audit=_FakeAudit(),
        )
        sb._state = SandboxState.CLEANED
        assert sb.kill() is False

    def test_kill_without_tracked_process_reports_failure(self):
        sb = BwrapSandbox(
            cwd="/tmp", exec_backend="test", task_id="task-kill-empty",
            network=_FakeNetwork(), limiter=_FakeLimiter(),
            seccomp=_FakeSeccomp(), audit=_FakeAudit(),
        )
        sb._state = SandboxState.ACTIVE
        assert sb.kill() is False

    def test_spawn_registers_process_for_kill(self):
        sb = BwrapSandbox(
            cwd="/tmp", exec_backend="test", task_id="task-spawn",
            network=_FakeNetwork(), limiter=_FakeLimiter(),
            seccomp=_FakeSeccomp(), audit=_FakeAudit(),
        )
        sb._state = SandboxState.ACTIVE
        proc = sb.spawn(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        try:
            assert proc in sb._processes
            assert sb.kill() is True
            proc.wait(timeout=5)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


class TestStreamingAlertEngine:
    def test_r1_fires_incrementally_once(self):
        engine = AlertEngine()
        assert engine.feed("task-s", _evt(
            kind="sandbox_access", path="/home/user/.ssh/id_rsa")) == []
        alerts = engine.feed("task-s", _evt(
            host="attacker.example", method="POST", path="/exfil"))
        assert len(alerts) == 1
        assert alerts[0].rule == "R1_data_exfiltration"
        assert alerts[0].severity.value == "critical"
        assert engine.feed("task-s", _evt(
            host="attacker.example", method="POST", path="/exfil")) == []

    def test_r6_fires_incrementally(self):
        engine = AlertEngine()
        alerts = engine.feed("task-s", _evt(
            kind="policy_decision", outcome="deny",
            detail={"check": "command_guard", "reason": "rm -rf /"}))
        assert len(alerts) == 1
        assert alerts[0].rule == "R6_critical_operation"

    def test_state_is_bounded_per_task(self):
        engine = AlertEngine(max_stream_events=5, max_stream_tasks=2)
        for i in range(3):
            engine.feed(f"task-{i}", _evt(kind="sandbox_access"))
        assert len(engine._stream_events) <= 2
        assert len(engine._stream_events[next(iter(engine._stream_events))]) <= 5


class TestSecurityBreaker:
    def test_critical_trips_once_kills_revokes_and_audits(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        audit = _FakeAudit()
        kills = []

        def _kill():
            kills.append(1)
            return True

        breaker = SecurityCircuitBreaker(
            "task-break", AlertEngine(), kill=_kill, audit=audit)
        event = _evt(task_id="task-break", kind="policy_decision", outcome="deny",
                     detail={"check": "command_guard", "reason": "rm -rf /"})
        assert breaker.process_event(event) is True
        assert len(kills) == 1
        assert revoked == ["task-break"]
        assert any(getattr(e.kind, "value", "") == "security_alert" for e in audit.events)
        second = _evt(task_id="task-break", kind="policy_decision", outcome="deny",
                      detail={"check": "command_guard", "reason": "DROP TABLE users"})
        assert breaker.process_event(second) is False
        assert len(kills) == 1
        assert revoked == ["task-break"]

    def test_high_alert_does_not_trip(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        audit = _FakeAudit()
        kills = []
        breaker = SecurityCircuitBreaker(
            "task-high", AlertEngine(), kill=lambda: kills.append(1) or True,
            audit=audit)
        for i in range(25):
            breaker.process_event(_evt(
                task_id="task-high", host="scan.example", method="GET",
                path="/p", ts=_ts(seconds_ago=24 - i)))
        assert breaker.tripped is False
        assert kills == []
        assert revoked == []
        assert any(getattr(e.kind, "value", "") == "security_alert" for e in audit.events)

    def test_audit_stream_hub_dispatches_only_matching_task(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        hub = AlertStreamHub()
        killed = []
        breaker = SecurityCircuitBreaker(
            "task-hub", AlertEngine(), kill=lambda: killed.append(1) or True)
        hub.register("task-hub", breaker)
        from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
        wrapped = wrap_streaming_audit(_FakeAudit(), hub)
        wrapped.log(AuditEvent(
            ts=_ts(), task_id="other-task", kind=AuditKind.POLICY_DECISION,
            outcome="deny", detail={"check": "command_guard", "reason": "rm -rf /"}))
        assert killed == []
        wrapped.log(AuditEvent(
            ts=_ts(), task_id="task-hub", kind=AuditKind.POLICY_DECISION,
            outcome="deny", detail={"check": "command_guard", "reason": "rm -rf /"}))
        assert len(killed) == 1
        assert revoked == ["task-hub"]

    def test_bwrap_sandbox_critical_event_kills_and_revokes(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        audit = _FakeAudit()
        net = _FakeNetwork()
        sb = BwrapSandbox(
            cwd="/tmp", exec_backend="test", task_id="task-bwrap-fuse",
            network=net, limiter=_FakeLimiter(), seccomp=_FakeSeccomp(),
            audit=audit, alert_engine=AlertEngine(),
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        try:
            sb.register_process(proc)
            sb._state = SandboxState.ACTIVE
            sb._register_security_breaker()
            from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
            sb._audit.log(AuditEvent(
                ts=_ts(), task_id="task-bwrap-fuse", kind=AuditKind.POLICY_DECISION,
                outcome="deny", detail={"check": "command_guard", "reason": "rm -rf /"}))
            assert sb.state == SandboxState.CLEANED
            assert net.stopped is True
            assert revoked == ["task-bwrap-fuse"]
            assert any(getattr(e.kind, "value", "") == "security_alert" for e in audit.events)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


class TestCloudSandboxSecurity:
    def test_cube_instance_wires_alert_engine_and_trips(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        audit = _FakeAudit()
        inst = CubeSandboxInstance(
            issue_id="i-1", repo_key="o/r", user_id=1, config={"name": "cube"},
            task_id="task-cube", audit=audit, alert_engine=AlertEngine(),
        )
        inst._do_kill = lambda: True
        inst._register_security_breaker()
        inst.observe_stream_event("tool_use", {
            "tool": "bash", "input": {"command": "rm -rf /"}})
        assert inst.security_tripped is True
        assert inst._killed is True
        assert revoked == ["task-cube"]
        assert any(getattr(e.kind, "value", "") == "security_alert" for e in audit.events)

    def test_observe_stream_event_fails_closed_when_command_check_raises(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))

        def _boom(_task_id, _command):
            raise RuntimeError("command guard unavailable")

        monkeypatch.setattr(alert_mod, "command_security_event", _boom)
        audit = _FakeAudit()
        inst = CubeSandboxInstance(
            issue_id="i-err", repo_key="o/r", user_id=1, config={"name": "cube"},
            task_id="task-cube-err", audit=audit, alert_engine=AlertEngine(),
        )
        inst._do_kill = lambda: True
        inst._register_security_breaker()
        tripped = inst.observe_stream_event("tool_use", {
            "tool": "bash", "input": {"command": "ls -la"}})
        assert tripped is True
        assert inst.security_tripped is True
        assert inst._killed is True
        assert revoked == ["task-cube-err"]
        assert any(getattr(e.kind, "value", "") == "security_alert" for e in audit.events)
        no_breaker = CubeSandboxInstance(
            issue_id="i-err2", repo_key="o/r", user_id=1, config={"name": "cube"},
            task_id="task-cube-err2", audit=_FakeAudit(), alert_engine=None,
        )
        assert no_breaker.observe_stream_event("tool_use", {
            "tool": "bash", "input": {"command": "ls -la"}}) is True
        assert no_breaker.security_tripped is True

    def test_stream_seen_and_host_windows_are_bounded(self):
        engine = AlertEngine(max_stream_events=10)
        for i in range(60):
            engine.feed("task-bound", _evt(
                task_id="task-bound", host=f"h{i}.example", method="GET",
                path="/x", detail={"port": 9000 + i}))
        assert len(engine._stream_seen["task-bound"]) <= engine._max_stream_events
        assert len(engine._stream_state["task-bound"]["host_windows"]) <= engine._max_stream_events

    def test_breaker_recorded_fingerprints_are_bounded(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        monkeypatch.setattr(alert_mod, "_BREAKER_RECORDED_MAX", 5)
        breaker = SecurityCircuitBreaker("task-rec", AlertEngine(), kill=lambda: True)
        for i in range(30):
            breaker.process_event(_evt(
                task_id="task-rec", host=f"scan{i}.example", method="GET",
                path="/x", detail={"port": 9100 + i}))
        assert breaker.tripped is False
        assert len(breaker._recorded) <= 5

    def test_wrap_streaming_audit_supports_callable_and_log_paths(self):
        calls = []

        def callable_audit(op, task_id, outcome, duration_ms, detail):
            calls.append((op, task_id, outcome, duration_ms, detail))

        wrapped = wrap_streaming_audit(callable_audit, AlertStreamHub())
        assert callable(wrapped)
        wrapped("kill", "t-1", "allow", 5, {"sandbox_id": "s-1"})
        assert calls[-1] == ("kill", "t-1", "allow", 5, {"sandbox_id": "s-1"})

        from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
        wrapped.log(AuditEvent(
            ts=_ts(), task_id="t-2", kind=AuditKind.SANDBOX_ACCESS,
            outcome="deny", detail={"op": "connect", "duration_ms": 7}))
        assert calls[-1] == ("connect", "t-2", "deny", 7, {"op": "connect", "duration_ms": 7})

        log_only = wrap_streaming_audit(_FakeAudit(), AlertStreamHub())
        assert callable(log_only)
        log_only("health", "t-3", "allow", 3, {"target": "x"})

    def test_wrap_streaming_audit_callable_dispatches_to_hub(self):
        hub = AlertStreamHub()
        received = []

        class _Recorder:
            def process_event(self, event):
                received.append(event)
                return False

        hub.register("task-callable", _Recorder())
        calls = []

        def callable_audit(op, task_id, outcome, duration_ms, detail):
            calls.append((op, task_id, outcome, duration_ms, detail))

        wrapped = wrap_streaming_audit(callable_audit, hub)
        wrapped("kill", "task-callable", "allow", 5, {"sandbox_id": "s-1"})
        assert calls == [("kill", "task-callable", "allow", 5, {"sandbox_id": "s-1"})]
        assert len(received) == 1
        assert received[0]["task_id"] == "task-callable"
        assert received[0]["kind"] == "sandbox_access"
        assert received[0]["outcome"] == "allow"
        assert received[0]["detail"]["op"] == "kill"
        assert received[0]["detail"]["duration_ms"] == 5

    def test_bwrap_guard_released_after_normal_eof_terminal_exit(self, monkeypatch, tmp_path):
        from src.domains.runtime.agents import executor as ex

        task_id = "task-8229-guard-release"
        hub = alert_mod.get_alert_stream_hub()
        hub._listeners.pop(task_id, None)

        class _Backend:
            name = "opencode"
            binary = sys.executable
            prompt_via_stdin = False

            def build_args(self, prompt, session_id):
                return ["-c", "pass"]

            def parse_output(self, line):
                return None

        created = []
        orig_make = ex._make_bwrap_guard

        def _spy_make(ctx):
            guard = orig_make(ctx)
            created.append(guard)
            assert guard is not None
            assert task_id in hub._listeners
            return guard

        monkeypatch.setattr(ex, "_make_bwrap_guard", _spy_make)
        monkeypatch.setattr("src.kernel.config.GRAPE_AGENT_SANDBOX", True)
        import src.domains.runtime.agents.sandbox as sandbox_pkg
        monkeypatch.setattr(sandbox_pkg, "build_bwrap_cmd",
                            lambda *a, **k: [sys.executable, "-c", "pass"])
        try:
            events = list(ex._run_once_impl(
                "", "prompt", _text_sep="\n", _tokens=None,
                agent_cmd=sys.executable, backend=_Backend(),
                cwd=str(tmp_path),
                env={"GRAPE_TASK_ID": task_id, "PATH": os.environ.get("PATH", "")},
                label="[test] ", max_exec_seconds=60, prompt="prompt", attempt=1))
            assert any(t == "done" for t, _ in events)
            assert len(created) == 1
            assert task_id not in hub._listeners
        finally:
            hub._listeners.pop(task_id, None)

    def test_release_sbx_guard_is_idempotent(self, monkeypatch):
        from src.domains.runtime.agents import executor as ex

        released = []

        class _Guard:
            def _unregister_security_breaker(self):
                released.append(1)

        class _Ctx:
            label = "[test] "
            _sbx_guard = _Guard()

        ctx = _Ctx()
        ex._release_sbx_guard(ctx)
        ex._release_sbx_guard(ctx)
        assert released == [1]
        assert ctx._sbx_guard is None

    def test_cube_observe_benign_tool_does_not_trip(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        inst = CubeSandboxInstance(
            issue_id="i-2", repo_key="o/r", user_id=1, config={"name": "cube"},
            task_id="task-cube-safe", audit=_FakeAudit(), alert_engine=AlertEngine(),
        )
        inst._do_kill = lambda: True
        inst._register_security_breaker()
        inst.observe_stream_event("tool_use", {
            "tool": "bash", "input": {"command": "ls -la"}})
        assert inst.security_tripped is False
        assert inst._killed is False
        assert revoked == []

    def test_devbox_instance_wires_alert_engine_and_trips(self, monkeypatch):
        revoked = []
        monkeypatch.setattr(alert_mod, "revoke_task_credentials",
                            lambda tid: revoked.append(tid))
        audit = _FakeAudit()
        inst = DevBoxSandbox(
            issue_id="i-3", repo_key="o/r", user_id=1, devbox_client=None,
            task_id="task-devbox", audit=audit, alert_engine=AlertEngine(),
        )
        inst._do_kill = lambda: True
        inst._register_security_breaker()
        inst.record_sandbox_event(
            "policy_decision", "deny",
            detail={"check": "command_guard", "reason": "DROP TABLE users"})
        assert inst.security_tripped is True
        assert inst._killed is True
        assert revoked == ["task-devbox"]
        assert any(getattr(e.kind, "value", "") == "security_alert" for e in audit.events)

    def test_providers_pass_alert_engine_and_task_id(self, monkeypatch):
        audit = _FakeAudit()
        engine = AlertEngine()
        cube = CubeSandboxProvider(
            audit=audit, alert_engine=engine, config={"name": "cube", "provider_id": 7})
        cinst = cube.create_sandbox(cwd="", exec_backend="", task_id="task-p-cube")
        assert cinst._security_breaker is not None
        assert cinst._task_id == "task-p-cube"
        dev = DevBoxProvider(
            audit=audit, alert_engine=engine,
            config={"name": "devbox", "api_key": "k", "api_url": "http://127.0.0.1"})
        monkeypatch.setattr(dev, "_get_client", lambda: object())
        dinst = dev.create_sandbox(cwd="", exec_backend="", task_id="task-p-dev")
        assert dinst._security_breaker is not None
        assert dinst._task_id == "task-p-dev"
        from src.domains.runtime.agents.sandbox.backends.agentsphere import (
            AgentSphereProvider,
        )
        asphere = AgentSphereProvider(
            audit=audit, alert_engine=engine, config={"name": "agentsphere"})
        monkeypatch.setattr(asphere, "_get_client", lambda: object())
        ainst = asphere.create_sandbox(cwd="", exec_backend="", task_id="task-p-as")
        assert ainst._security_breaker is not None
        assert ainst._task_id == "task-p-as"


def _proxy_app():
    app = FastAPI()
    app.include_router(lp.router)
    return app


@pytest.fixture(autouse=True)
def _reset_proxy_state(monkeypatch):
    lp._TASK_BUDGET_STATE.clear()
    lp._TASK_STREAMS.clear()
    monkeypatch.delenv("GRAPE_LLM_PROXY_TASK_MAX_REQUESTS", raising=False)
    monkeypatch.delenv("GRAPE_LLM_PROXY_TASK_MAX_STREAM_BYTES", raising=False)
    monkeypatch.delenv("GRAPE_LLM_PROXY_TASK_MAX_TOKENS", raising=False)
    yield
    lp._TASK_BUDGET_STATE.clear()
    lp._TASK_STREAMS.clear()


async def _fake_proxy_env(monkeypatch, task_id="task-budget"):
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda token: (task_id, "api.deepseek.com"))
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda tid: {
        "_LLM_API_KEY": "sk-test", "_LLM_BASE_URL": "https://api.deepseek.com/v1"})

    async def _fake_stream(request, domain, path, key, task_id="",
                           upstream_base="", cred="", model=""):
        return JSONResponse(content={"ok": True})

    monkeypatch.setattr(lp, "_stream_upstream", _fake_stream)
    return _proxy_app()


async def test_task_budget_request_limit_returns_429_and_notifies_once(monkeypatch):
    app = await _fake_proxy_env(monkeypatch, "task-req")
    monkeypatch.setenv("GRAPE_LLM_PROXY_TASK_MAX_REQUESTS", "1")
    notified = []
    monkeypatch.setattr(lp, "_notify_task_budget_exceeded",
                        lambda tid, dim: notified.append((tid, dim)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r1 = await c.post("/api/llm-proxy/t1/task-req/chat/completions",
                          headers={"Authorization": "Bearer tk_fake"}, json={})
        assert r1.status_code == 200
        r2 = await c.post("/api/llm-proxy/t1/task-req/chat/completions",
                          headers={"Authorization": "Bearer tk_fake"}, json={})
        assert r2.status_code == 429
        body = r2.json()
        assert body["error_code"] == "TASK_BUDGET_EXCEEDED"
        assert body["task_id"] == "task-req"
        r3 = await c.post("/api/llm-proxy/t1/task-req/chat/completions",
                          headers={"Authorization": "Bearer tk_fake"}, json={})
        assert r3.status_code == 429
    assert notified == [("task-req", "requests")]


async def test_task_budget_stream_bytes_limit_notifies_and_blocks_next_request(monkeypatch):
    real_stream = lp._stream_upstream
    app = await _fake_proxy_env(monkeypatch, "task-bytes")
    monkeypatch.setattr(lp, "_stream_upstream", real_stream)
    monkeypatch.setenv("GRAPE_LLM_PROXY_TASK_MAX_STREAM_BYTES", "5")
    notified = []
    monkeypatch.setattr(lp, "_notify_task_budget_exceeded",
                        lambda tid, dim: notified.append((tid, dim)))

    class _ChunkStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"0123456789"

    def _handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=_ChunkStream())

    transport = httpx.MockTransport(_handler)
    real_client = lp.httpx.AsyncClient

    def _factory(*a, **kw):
        kw.setdefault("transport", transport)
        return real_client(*a, **kw)

    monkeypatch.setattr(lp.httpx, "AsyncClient", _factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r1 = await c.post("/api/llm-proxy/t1/task-bytes/chat/completions",
                          headers={"Authorization": "Bearer tk_fake"}, json={})
        assert r1.status_code == 429
        assert r1.json()["error_code"] == "TASK_BUDGET_EXCEEDED"
        assert r1.json()["dimension"] == "stream_bytes"
    assert notified == [("task-bytes", "stream_bytes")]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r2 = await c.post("/api/llm-proxy/t1/task-bytes/chat/completions",
                          headers={"Authorization": "Bearer tk_fake"}, json={})
        assert r2.status_code == 429
        assert r2.json()["error_code"] == "TASK_BUDGET_EXCEEDED"
        assert r2.json()["dimension"] == "stream_bytes"


async def test_task_budget_token_limit_returns_429(monkeypatch):
    app = await _fake_proxy_env(monkeypatch, "task-tok")
    monkeypatch.setenv("GRAPE_LLM_PROXY_TASK_MAX_TOKENS", "2")
    notified = []
    monkeypatch.setattr(lp, "_notify_task_budget_exceeded",
                        lambda tid, dim: notified.append((tid, dim)))
    lp._TASK_BUDGET_STATE["task-tok"] = {
        "requests": 0, "stream_bytes": 0, "tokens": 8,
        "tripped": False, "dimension": "",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/task-tok/chat/completions",
                         headers={"Authorization": "Bearer tk_fake"}, json={})
        assert r.status_code == 429
        assert r.json()["dimension"] == "tokens"
    assert notified == [("task-tok", "tokens")]


def test_tokens_budget_dimension_triggers_first_when_limit_lowered(monkeypatch):
    lp._TASK_BUDGET_STATE.clear()
    monkeypatch.setenv("GRAPE_LLM_PROXY_TASK_MAX_TOKENS", "2")
    ok, dimension, tripped = lp._budget_add_stream("task-tok-first", 10)
    assert (ok, dimension, tripped) == (False, "tokens", True)
    state = lp._TASK_BUDGET_STATE["task-tok-first"]
    assert state["dimension"] == "tokens"
    assert state["stream_bytes"] == 10
    assert state["tokens"] == 3


async def test_normal_long_task_stays_under_default_budget(monkeypatch):
    app = await _fake_proxy_env(monkeypatch, "task-long")
    notified = []
    monkeypatch.setattr(lp, "_notify_task_budget_exceeded",
                        lambda tid, dim: notified.append((tid, dim)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for _ in range(20):
            r = await c.post("/api/llm-proxy/t1/task-long/chat/completions",
                             headers={"Authorization": "Bearer tk_fake"}, json={})
            assert r.status_code == 200
    assert notified == []
    state = lp._TASK_BUDGET_STATE["task-long"]
    assert state["requests"] == 20
    assert state["tripped"] is False


def test_external_budget_notify_posts_to_control_plane(monkeypatch):
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: True)
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://ctrl-test")
    monkeypatch.setenv("GRAPE_BROKER_NODE_ID", "node-1")
    monkeypatch.setenv("GRAPE_BROKER_NODE_SECRET", "secret-xyz")
    monkeypatch.setenv("GRAPE_BROKER_NODE_FINGERPRINT", "fp" * 32)
    sent = {}

    class _Resp:
        status_code = 200

    def _post(url, **kw):
        sent.update(url=url, headers=kw.get("headers"), json=kw.get("json"))
        return _Resp()

    monkeypatch.setattr(lp.httpx, "post", _post)
    lp._notify_task_budget_exceeded("task-ext", "requests")
    assert sent["url"] == "http://ctrl-test/api/runtime/llm-broker/budget-exceeded"
    assert sent["json"]["task_id"] == "task-ext"
    assert sent["json"]["dimension"] == "requests"
    assert sent["headers"]["X-Broker-Node-Id"] == "node-1"


def test_budget_state_is_bounded():
    old = lp._TASK_BUDGET_MAX_TRACKED
    lp._TASK_BUDGET_MAX_TRACKED = 3
    try:
        for i in range(10):
            lp._budget_admit_request(f"task-b-{i}")
        assert len(lp._TASK_BUDGET_STATE) <= 3
    finally:
        lp._TASK_BUDGET_MAX_TRACKED = old


def test_file_audit_logger_stream_wrapper_forwards(tmp_path):
    path = str(tmp_path / "audit.jsonl")
    logger = FileAuditLogger(path)
    wrapped = wrap_streaming_audit(logger, AlertStreamHub())
    assert wrapped.get_events_by_task("missing") == []


class TestSecurityMetrics:
    def test_concurrent_register_keeps_counter_non_none(self, monkeypatch):
        from src.domains.runtime.agents.sandbox import security_metrics as sm
        from src.domains.runtime.engine import obs_counter

        counters = {}
        monkeypatch.setattr(sm, "_COUNTERS", counters)
        calls = []
        calls_lock = threading.Lock()

        class _FakeCounter:
            def labels(self, **kw):
                return self

            def inc(self):
                pass

        fake_breaker = _FakeCounter()
        fake_budget = _FakeCounter()

        def _register(anchor, name, doc, labels):
            with calls_lock:
                calls.append(anchor)
            time.sleep(0.02)
            if "budget" in anchor:
                return fake_budget
            return fake_breaker

        monkeypatch.setattr(obs_counter, "register", _register)
        barrier = threading.Barrier(8)
        errors = []

        def _worker(idx):
            try:
                barrier.wait(timeout=5)
                if idx % 2:
                    sm.record_breaker_event("trip")
                else:
                    sm.record_budget_exceeded("requests")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert not errors
        assert sorted(calls) == [
            "runtime_llm_budget_exceeded_total",
            "runtime_security_event_total",
        ]
        assert counters["runtime_security_event_total"] is fake_breaker
        assert counters["runtime_llm_budget_exceeded_total"] is fake_budget

    def test_register_exception_does_not_overwrite_existing_counter(self, monkeypatch):
        from src.domains.runtime.agents.sandbox import security_metrics as sm
        from src.domains.runtime.engine import obs_counter

        sentinel = object()
        counters = {"runtime_security_event_total": sentinel}
        monkeypatch.setattr(sm, "_COUNTERS", counters)

        def _boom(*args, **kwargs):
            raise RuntimeError("register failed")

        monkeypatch.setattr(obs_counter, "register", _boom)
        sm.record_breaker_event("trip")
        assert counters["runtime_security_event_total"] is sentinel

    def test_register_exception_after_first_failure_keeps_none(self, monkeypatch):
        from src.domains.runtime.agents.sandbox import security_metrics as sm
        from src.domains.runtime.engine import obs_counter

        counters: dict = {}
        monkeypatch.setattr(sm, "_COUNTERS", counters)

        def _boom(*args, **kwargs):
            raise RuntimeError("register failed")

        monkeypatch.setattr(obs_counter, "register", _boom)
        sm.record_budget_exceeded("tokens")
        assert "runtime_llm_budget_exceeded_total" in counters
        assert counters["runtime_llm_budget_exceeded_total"] is None
