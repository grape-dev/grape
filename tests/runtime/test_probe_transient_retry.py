import logging

import pytest

from src.domains.runtime.engine import cloud_worker
from src.domains.runtime.agents.sandbox.backends.cloud_base import (
    ProbeEngineTimeout, ProbeEngineTransient)


def test_probe_attempts_retry_with_a_new_attempt_until_success():
    calls = []
    sleeps = []

    def attempt():
        calls.append(len(calls) + 1)
        if len(calls) < 3:
            raise ProbeEngineTransient("transient")
        return ["engine"]

    result = cloud_worker.run_probe_attempts(
        attempt, max_attempts=3, backoffs=[0.5, 0.5], sleep_fn=sleeps.append)
    assert result == ["engine"]
    assert calls == [1, 2, 3]
    assert sleeps == [0.5, 0.5]


def test_probe_attempts_raise_after_total_budget_is_exhausted():
    calls = []
    sleeps = []

    def attempt():
        calls.append(1)
        raise ProbeEngineTimeout("timeout")

    with pytest.raises(ProbeEngineTimeout):
        cloud_worker.run_probe_attempts(
            attempt, max_attempts=3, backoffs=[0.5, 0.5], sleep_fn=sleeps.append)
    assert len(calls) == 3
    assert sleeps == [0.5, 0.5]


def test_probe_attempts_include_resource_busy_in_same_budget():
    calls = []

    def attempt():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("130597 resource busy")
        return [{"engine": "hermes"}]

    result = cloud_worker.run_probe_attempts(
        attempt, max_attempts=3, backoffs=[0.5, 0.5], sleep_fn=lambda _s: None)
    assert result == [{"engine": "hermes"}]
    assert len(calls) == 2


def test_probe_attempts_do_not_retry_cleanup_failure():
    calls = []

    def attempt():
        calls.append(1)
        raise cloud_worker.ProbeCleanupFailed("cleanup failed")

    with pytest.raises(cloud_worker.ProbeCleanupFailed):
        cloud_worker.run_probe_attempts(
            attempt, max_attempts=3, backoffs=[0.5, 0.5], sleep_fn=lambda _s: None)
    assert len(calls) == 1


def test_probe_attempts_do_not_retry_definitive_empty_result():
    calls = []

    def attempt():
        calls.append(1)
        return []

    assert cloud_worker.run_probe_attempts(
        attempt, max_attempts=3, backoffs=[0.5, 0.5], sleep_fn=lambda _s: None) == []
    assert len(calls) == 1


def test_auto_probe_attempts_cap_is_three(monkeypatch):
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "10")
    assert cloud_worker._auto_probe_max_attempts() == 3
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "1")
    assert cloud_worker._auto_probe_max_attempts() == 1
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "bad")
    assert cloud_worker._auto_probe_max_attempts() == 3


def test_probe_transient_backoffs_use_registered_default(monkeypatch):
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", raising=False)
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", raising=False)
    assert cloud_worker._probe_transient_backoffs(cloud_worker._auto_probe_max_attempts()) == [0.5, 0.5]
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", "2000")
    assert cloud_worker._probe_transient_backoffs(3) == [2.0, 2.0]


class _AlwaysAlive:
    def __init__(self):
        self.kills = 0

    def is_running(self):
        return True

    def kill(self):
        self.kills += 1
        return False


def test_cleanup_waits_then_times_out_after_bounded_kills():
    inst = _AlwaysAlive()
    now = [0.0]

    def clock():
        return now[0]

    def sleep(sec):
        now[0] += sec

    ok = cloud_worker.wait_probe_cleanup(
        inst, label="test", kill_attempts=2, timeout_sec=3, poll_sec=1,
        sleep_fn=sleep, clock_fn=clock)
    assert ok is False
    assert inst.kills == 2
    assert now[0] >= 3


def test_cleanup_does_not_trust_stopped_state_without_kill_success():
    class _Inst:
        def is_running(self):
            return False

        def kill(self):
            return False

    now = [0.0]

    def clock():
        return now[0]

    def sleep(sec):
        now[0] += sec

    assert cloud_worker.wait_probe_cleanup(
        _Inst(), label="test", kill_attempts=2, timeout_sec=3, poll_sec=1,
        sleep_fn=sleep, clock_fn=clock) is False


def test_cleanup_accepts_fallback_kill_confirmation():
    class _Inst:
        def __init__(self):
            self.alive = True

        def is_running(self):
            return self.alive

        def kill(self):
            return False

    inst = _Inst()

    def fallback():
        inst.alive = False
        return True

    assert cloud_worker.wait_probe_cleanup(
        inst, label="test", kill_attempts=2, timeout_sec=3, poll_sec=1,
        fallback_kill=fallback, sleep_fn=lambda _s: None,
        clock_fn=lambda: 0.0) is True


def test_cleanup_does_not_confirm_unverifiable_liveness(caplog):
    class _Inst:
        _killed = True

        def is_running(self):
            raise RuntimeError("status endpoint unavailable")

        def kill(self):
            return True

    with caplog.at_level(logging.WARNING):
        assert cloud_worker.wait_probe_cleanup(
            _Inst(), label="test", kill_attempts=1, timeout_sec=3, poll_sec=1,
            sleep_fn=lambda _s: None, clock_fn=lambda: 0.0) is False
    assert "liveness check failed" in caplog.text
    assert "cleanup unverifiable" in caplog.text


def test_cleanup_treats_none_liveness_as_unverifiable():
    class _Inst:
        _killed = True

        def is_running(self):
            return None

        def kill(self):
            return True

    assert cloud_worker.wait_probe_cleanup(
        _Inst(), label="test", kill_attempts=1, timeout_sec=3, poll_sec=1,
        sleep_fn=lambda _s: None, clock_fn=lambda: 0.0) is False


def test_probe_engines_or_raise_raises_on_inconclusive_empty():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import probe_engines_or_raise

    class _Adapter:
        def _probe_engines_shell(self, inst, meta):
            meta["inconclusive"] = True
            meta["errors"] = ["hermes: ACP deep check failed"]
            return []

    with pytest.raises(ProbeEngineTransient, match="ACP deep check failed"):
        probe_engines_or_raise(_Adapter(), object())


def test_probe_engines_or_raise_returns_definitive_empty():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import probe_engines_or_raise

    class _Adapter:
        def _probe_engines_shell(self, inst, meta):
            meta["inconclusive"] = False
            return []

    assert probe_engines_or_raise(_Adapter(), object()) == []


def test_probe_engines_or_raise_rejects_partial_inconclusive_result():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import probe_engines_or_raise

    class _Adapter:
        def _probe_engines_shell(self, inst, meta):
            meta["inconclusive"] = True
            meta["errors"] = ["hermes: ACP deep check failed"]
            return [{"engine": "opencode", "version": "1", "source": "shell"}]

    with pytest.raises(ProbeEngineTransient, match="partial engines: opencode"):
        probe_engines_or_raise(_Adapter(), object())


def test_real_probe_partial_acp_failure_is_inconclusive(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import cloud_base

    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST",
                        ("hermes", "opencode"))
    monkeypatch.setattr(
        cloud_base.E2BAdapterBase, "_box_acp_deep_check",
        staticmethod(lambda name: name == "hermes"))

    class _Sandbox:
        def run_cmd(self, cmd, timeout=60):
            if "--version" in cmd:
                return (0, "hermes 1.0" if "hermes" in cmd else "opencode 1.0")
            return (0, "0")

    adapter = cloud_base.E2BAdapterBase()
    meta = {}
    out = adapter._probe_engines_shell(_Sandbox(), meta)
    assert [e["engine"] for e in out] == ["opencode"]
    assert meta["inconclusive"] is True
    with pytest.raises(ProbeEngineTransient, match="partial engines: opencode"):
        cloud_base.probe_engines_or_raise(adapter, _Sandbox())


def test_sandbox_not_found_is_inconclusive(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import cloud_base

    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", ("hermes",))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: False))

    class _Sandbox:
        def run_cmd(self, cmd, timeout=60):
            return (1, "sandbox was not found")

    adapter = cloud_base.E2BAdapterBase()
    meta = {}
    assert adapter._probe_engines_shell(_Sandbox(), meta) == []
    assert meta["inconclusive"] is True
    with pytest.raises(ProbeEngineTransient):
        cloud_base.probe_engines_or_raise(adapter, _Sandbox())


@pytest.mark.parametrize("output", [
    "hermes: not found",
    "bash: hermes: command not found",
    "sh: hermes: no such file or directory",
])
def test_engine_binary_missing_is_still_definitive(monkeypatch, output):
    from src.domains.runtime.agents.sandbox.backends import cloud_base

    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", ("hermes",))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: False))

    class _Sandbox:
        def run_cmd(self, cmd, timeout=60):
            return (1, output)

    meta = {}
    assert cloud_base.E2BAdapterBase()._probe_engines_shell(_Sandbox(), meta) == []
    assert meta["inconclusive"] is False


def test_engine_binary_missing_rc127_empty_is_definitive(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import cloud_base

    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", ("hermes",))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: False))

    class _Sandbox:
        def run_cmd(self, cmd, timeout=60):
            return (127, "")

    meta = {}
    assert cloud_base.E2BAdapterBase()._probe_engines_shell(_Sandbox(), meta) == []
    assert meta["inconclusive"] is False


class _FakeInst:
    def __init__(self, adapter, index):
        self.adapter = adapter
        self.index = index
        self._sid = f"sid-{index}"
        self._killed = False

    @property
    def sandbox_id(self):
        if getattr(self.adapter, "bad_sid", False):
            raise RuntimeError("sid unavailable")
        return self._sid

    def __enter__(self):
        if getattr(self.adapter, "enter_error", None) is not None:
            raise self.adapter.enter_error
        return self

    def __exit__(self, *exc):
        self.kill()

    def kill(self):
        self._killed = True
        return True

    def is_running(self):
        return not self._killed


class _FakeProvider:
    def __init__(self, adapter):
        self.adapter = adapter

    def create_sandbox(self, **kwargs):
        self.adapter.created.append(kwargs)
        if getattr(self.adapter, "create_error", None) is not None:
            raise self.adapter.create_error
        return _FakeInst(self.adapter, len(self.adapter.created))


class _FakeAdapter:
    def __init__(self, results):
        self.results = results
        self.created = []
        self.create_error: Exception | None = None
        self.enter_error: Exception | None = None

    def build_provider(self, **kwargs):
        return _FakeProvider(self)

    def _probe_engines_shell(self, inst, meta):
        result = self.results[inst.index - 1]
        if result == "busy":
            raise RuntimeError("130597 resource busy")
        if result == "inconclusive":
            meta["inconclusive"] = True
            meta["errors"] = ["hermes: ACP deep check failed"]
            return []
        if result == "partial":
            meta["inconclusive"] = True
            meta["errors"] = ["hermes: ACP deep check failed"]
            return [{"engine": "opencode", "version": "1", "source": "shell"}]
        return result

    def kill_sandbox(self, pcfg, sid):
        return True


def test_run_probe_template_retries_an_inconclusive_empty_result():
    adapter = _FakeAdapter(["inconclusive", [{"engine": "hermes"}]])
    result = cloud_worker.run_probe_template(
        adapter, {"name": "p"}, "tpl-1", device="device-0000000", label="tpl-1",
        max_attempts=3, backoffs=[0.5], leak_watch=set(), sleep_fn=lambda _s: None)
    assert result == [{"engine": "hermes"}]
    assert len(adapter.created) == 2
    assert adapter.created[0]["template_id"] == "tpl-1"


def test_run_probe_template_retries_partial_inconclusive_result():
    adapter = _FakeAdapter(["partial", [{"engine": "hermes"}, {"engine": "opencode"}]])
    result = cloud_worker.run_probe_template(
        adapter, {"name": "p"}, "tpl-1", device="device-0000000", label="tpl-1",
        max_attempts=3, backoffs=[0.5], leak_watch=set(), sleep_fn=lambda _s: None)
    assert [e["engine"] for e in result] == ["hermes", "opencode"]
    assert len(adapter.created) == 2


def test_run_probe_template_raises_after_total_budget():
    adapter = _FakeAdapter(["inconclusive", "inconclusive", "inconclusive"])
    with pytest.raises(ProbeEngineTransient):
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000", label="tpl-1",
            max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=lambda _s: None)
    assert len(adapter.created) == 3


def test_run_probe_template_stops_on_cleanup_failure(monkeypatch):
    monkeypatch.setattr(cloud_worker, "wait_probe_cleanup", lambda *a, **k: False)
    adapter = _FakeAdapter(["inconclusive", [{"engine": "hermes"}]])
    with pytest.raises(cloud_worker.ProbeCleanupFailed):
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000", label="tpl-1",
            max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=lambda _s: None)
    assert len(adapter.created) == 1


def test_run_probe_template_logs_and_preserves_sandbox_id_read_failure(
        monkeypatch, caplog):
    monkeypatch.setattr(cloud_worker, "wait_probe_cleanup", lambda *a, **k: False)
    adapter = _FakeAdapter([[]])
    adapter.bad_sid = True
    with caplog.at_level(logging.WARNING):
        with pytest.raises(cloud_worker.ProbeCleanupFailed) as ei:
            cloud_worker.run_probe_template(
                adapter, {"name": "p"}, "tpl-1", device="device-0000000",
                label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
                sleep_fn=lambda _s: None)
    assert "sandbox_id read failed" in caplog.text
    assert "template tpl-1" in caplog.text
    assert "sandbox_id read failed" in str(ei.value)


def test_run_probe_template_logs_when_leak_watch_add_fails(caplog):
    class _BrokenLeakWatch:
        def add(self, sid):
            raise RuntimeError("watch unavailable")

    adapter = _FakeAdapter([[]])
    with caplog.at_level(logging.WARNING):
        result = cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5],
            leak_watch=_BrokenLeakWatch(), sleep_fn=lambda _s: None)
    assert result == []
    assert "leak_watch.add failed" in caplog.text
    assert "sid-1" in caplog.text


def test_run_probe_template_creation_failure_is_retryable_without_cleanup(monkeypatch):
    def _no_cleanup(*_a, **_k):
        raise AssertionError("cleanup must not run for a sandbox that was never created")

    monkeypatch.setattr(cloud_worker, "wait_probe_cleanup", _no_cleanup)
    adapter = _FakeAdapter([[]])
    adapter.create_error = RuntimeError("HTTP 502 creating sandbox")
    sleeps = []
    with pytest.raises(ProbeEngineTransient) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert "HTTP 502 creating sandbox" in str(ei.value)
    assert len(adapter.created) == 3
    assert sleeps == [0.5, 0.5]


def test_run_probe_template_enter_failure_skips_cleanup_and_retries(monkeypatch):
    def _no_cleanup(*_a, **_k):
        raise AssertionError("cleanup must not run when __enter__ failed before creating")

    monkeypatch.setattr(cloud_worker, "wait_probe_cleanup", _no_cleanup)
    adapter = _FakeAdapter([[]])
    adapter.enter_error = RuntimeError("HTTP 502 creating sandbox")
    sleeps = []
    with pytest.raises(ProbeEngineTransient) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert "HTTP 502 creating sandbox" in str(ei.value)
    assert len(adapter.created) == 3
    assert sleeps == [0.5, 0.5]


def test_run_probe_template_permanent_creation_failure_is_not_retried(monkeypatch):
    monkeypatch.setattr(
        cloud_worker, "wait_probe_cleanup",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("cleanup must not run for a sandbox that was never created")))
    adapter = _FakeAdapter([[]])
    adapter.create_error = RuntimeError("HTTP 403 template forbidden")
    sleeps = []
    with pytest.raises(RuntimeError) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert isinstance(ei.value, cloud_worker.ProbeCreationFailed)
    assert str(ei.value) == "HTTP 403 template forbidden"
    assert len(adapter.created) == 1
    assert sleeps == []


def test_run_probe_template_accepts_partial_after_retry_budget_marked():
    adapter = _FakeAdapter(["partial", "partial", "partial"])
    sleeps = []
    result = cloud_worker.run_probe_template(
        adapter, {"name": "p"}, "tpl-1", device="device-0000000",
        label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
        sleep_fn=sleeps.append)
    assert len(adapter.created) == 3
    assert [e["engine"] for e in result] == ["opencode"]
    assert all(e.get("inconclusive") is True for e in result)
    assert sleeps == [0.5, 0.5]


def test_run_probe_template_resource_busy_keeps_dedicated_backoff(monkeypatch, caplog):
    monkeypatch.delenv("PROBE_RESOURCE_RETRIES", raising=False)
    adapter = _FakeAdapter(["busy", "busy", "busy", "busy"])
    sleeps = []
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError) as ei:
            cloud_worker.run_probe_template(
                adapter, {"name": "p"}, "tpl-1", device="device-0000000",
                label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
                sleep_fn=sleeps.append)
    assert "130597" in str(ei.value)
    assert len(adapter.created) == 4
    assert sleeps == [3, 8, 15]
    assert "resource-busy (130597) probe failure" in caplog.text
    assert "3/8/15" in caplog.text

    monkeypatch.setenv("PROBE_RESOURCE_RETRIES", "0")
    adapter = _FakeAdapter(["busy"])
    sleeps = []
    with pytest.raises(RuntimeError):
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert len(adapter.created) == 1
    assert sleeps == []


def test_run_probe_template_does_not_reuse_stale_partial_from_previous_attempt():
    adapter = _FakeAdapter(["partial", "inconclusive", "inconclusive"])
    sleeps = []
    with pytest.raises(ProbeEngineTransient):
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert len(adapter.created) == 3
    assert sleeps == [0.5, 0.5]


@pytest.mark.parametrize("message", [
    "HTTP 502 creating sandbox",
    "HTTP/1.1 503 Service Unavailable",
    "HTTP error 504",
    "HTTP 5xx from proxy",
    "status=429",
    "status_code: 500",
    "status code 408",
    "status 425",
])
def test_run_probe_template_retries_explicit_transient_creation_status(message):
    adapter = _FakeAdapter([[]])
    adapter.create_error = RuntimeError(message)
    sleeps = []
    with pytest.raises(ProbeEngineTransient) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert message in str(ei.value)
    assert len(adapter.created) == 3
    assert sleeps == [0.5, 0.5]


@pytest.mark.parametrize("message", [
    "template-500 not found",
    "template 502 forbidden",
    "request failed after 503 ms",
    "HTTP 403 for template 500",
    "sandbox sid-503 missing",
])
def test_run_probe_template_does_not_retry_bare_status_digits(message):
    adapter = _FakeAdapter([[]])
    adapter.create_error = RuntimeError(message)
    sleeps = []
    with pytest.raises(cloud_worker.ProbeCreationFailed) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert str(ei.value) == message
    assert isinstance(ei.value.__cause__, RuntimeError)
    assert len(adapter.created) == 1
    assert sleeps == []


def test_run_probe_template_permanent_status_wins_over_generic_text():
    adapter = _FakeAdapter([[]])
    adapter.create_error = RuntimeError(
        "HTTP 403 template forbidden: quota exceeded timeout request_id 500")
    sleeps = []
    with pytest.raises(cloud_worker.ProbeCreationFailed) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert str(ei.value).startswith("HTTP 403")
    assert len(adapter.created) == 1
    assert sleeps == []


def test_run_probe_template_retries_typed_network_and_chain_creation_errors():
    class _StatusError(Exception):
        status_code = 503

    def _chained():
        try:
            try:
                raise ConnectionResetError()
            except ConnectionError as _inner:
                raise RuntimeError("opaque outer") from _inner
        except RuntimeError as _outer:
            return _outer

    def _deep_chain():
        _exc: BaseException = ConnectionResetError()
        for _ in range(12):
            try:
                raise RuntimeError("opaque layer") from _exc
            except RuntimeError as _outer:
                _exc = _outer
        return _exc

    factories = [
        lambda: ConnectionError(),
        lambda: TimeoutError(),
        lambda: RuntimeError("Name or service not known"),
        lambda: _StatusError("opaque"),
        _chained,
        _deep_chain,
    ]
    for _factory in factories:
        adapter = _FakeAdapter([[]])
        adapter.create_error = _factory()
        sleeps = []
        with pytest.raises(ProbeEngineTransient):
            cloud_worker.run_probe_template(
                adapter, {"name": "p"}, "tpl-1", device="device-0000000",
                label="tpl-1", max_attempts=3, backoffs=[0.5],
                leak_watch=set(), sleep_fn=sleeps.append)
        assert len(adapter.created) == 3
        assert sleeps == [0.5, 0.5]


def test_manual_probe_failure_result_maps_create_cleanup_and_ledger():
    assert cloud_worker._probe_job_failure_result(
        cloud_worker.ProbeCreationFailed("HTTP 403 template forbidden"),
        "HTTP 403 template forbidden") == {
            "non_retryable": True, "create_failed": True}
    assert cloud_worker._probe_job_failure_result(
        cloud_worker.ProbeCleanupFailed("cleanup failed"), "cleanup failed") == {
            "non_retryable": True, "cleanup_failed": True}
    assert cloud_worker._probe_job_failure_result(
        RuntimeError("probe ledger missing"), "probe ledger missing x") == {
            "ledger_missing": True}
    assert cloud_worker._probe_job_failure_result(
        ProbeEngineTimeout("timeout"), "timeout") is None


def test_run_probe_template_broken_state_assumes_created_and_cleans_up(
        monkeypatch, caplog):
    class _BrokenInst(_FakeInst):
        @property
        def _sandbox_id(self):
            raise RuntimeError("attribute access failed")

    class _BrokenProvider(_FakeProvider):
        def create_sandbox(self, **kwargs):
            self.adapter.created.append(kwargs)
            return _BrokenInst(self.adapter, len(self.adapter.created))

    class _BrokenAdapter(_FakeAdapter):
        def build_provider(self, **kwargs):
            return _BrokenProvider(self)

    cleaned = []
    monkeypatch.setattr(
        cloud_worker, "wait_probe_cleanup",
        lambda *a, **k: cleaned.append(1) or True)
    adapter = _BrokenAdapter([[]])
    adapter.enter_error = RuntimeError("HTTP 502 creating sandbox")
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError) as ei:
            cloud_worker.run_probe_template(
                adapter, {"name": "p"}, "tpl-1", device="device-0000000",
                label="tpl-1", max_attempts=3, backoffs=[0.5],
                leak_watch=set(), sleep_fn=lambda _s: None)
    assert str(ei.value) == "HTTP 502 creating sandbox"
    assert len(adapter.created) == 1
    assert cleaned == [1]
    assert "assuming created for cleanup" in caplog.text
    assert "attribute access failed" in caplog.text


def test_probe_attempts_cap_combined_transient_and_resource_busy_attempts():
    calls = []
    sleeps = []
    failures = [
        RuntimeError("130597 resource busy"),
        ProbeEngineTimeout("timeout"),
        RuntimeError("130597 resource busy"),
        ProbeEngineTimeout("timeout"),
    ]

    def attempt():
        calls.append(1)
        raise failures[len(calls) - 1]

    with pytest.raises(ProbeEngineTimeout):
        cloud_worker.run_probe_attempts(
            attempt, max_attempts=3, backoffs=[0.5, 0.5], sleep_fn=sleeps.append,
            resource_max_attempts=4, resource_backoffs=[3, 8, 15])
    assert len(calls) == 4
    assert sleeps == [3, 0.5, 8]


@pytest.mark.parametrize(("raw", "expected_attempts", "expected_sleeps"), [
    ("2", 3, [3, 8]),
    ("bad", 4, [3, 8, 15]),
    ("-1", 4, [3, 8, 15]),
    ("10", 4, [3, 8, 15]),
])
def test_run_probe_template_resource_busy_env_controls_retry_budget(
        monkeypatch, raw, expected_attempts, expected_sleeps):
    monkeypatch.setenv("PROBE_RESOURCE_RETRIES", raw)
    adapter = _FakeAdapter(["busy"] * 4)
    sleeps = []
    with pytest.raises(RuntimeError) as ei:
        cloud_worker.run_probe_template(
            adapter, {"name": "p"}, "tpl-1", device="device-0000000",
            label="tpl-1", max_attempts=3, backoffs=[0.5], leak_watch=set(),
            sleep_fn=sleeps.append)
    assert "130597" in str(ei.value)
    assert len(adapter.created) == expected_attempts
    assert sleeps == expected_sleeps


def test_manual_probe_accepts_partial_marked_inconclusive():
    adapter = _FakeAdapter(["partial"])
    inst = _FakeInst(adapter, 1)
    result = cloud_worker._probe_engines_accept_partial(adapter, inst, "probe job j1")
    assert [e["engine"] for e in result] == ["opencode"]
    assert result[0]["inconclusive"] is True


def test_shared_probe_requires_explicit_meta_argument():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import E2BAdapterBase

    with pytest.raises(TypeError):
        E2BAdapterBase()._probe_engines_shell(object())


def test_probe_cache_rejects_legacy_empty_entry_and_trusts_current_schema():
    legacy_empty = {"engines": [], "probed_at": "2026-12-31T00:00:00+00:00", "ok": True}
    assert cloud_worker._probe_cache_entry_hit(legacy_empty) is False
    assert cloud_worker._probe_cache_entry_hit(
        {"engines": ["hermes"], "probed_at": "2026-12-31T00:00:00+00:00", "ok": True}) is True
    fresh_empty = cloud_worker._probe_cache_entry([], "2026-12-31T00:00:00+00:00")
    assert fresh_empty["engines"] == []
    assert fresh_empty["schema"] == cloud_worker._PROBE_CACHE_SCHEMA
    assert cloud_worker._probe_cache_entry_hit(fresh_empty) is True
