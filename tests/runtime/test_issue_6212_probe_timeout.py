from __future__ import annotations

import logging

import pytest


class _StubSandbox:

    def __init__(self, on_version=None, on_handshake=None):
        self.on_version = on_version or (lambda cmd: (0, "v1.0.0"))
        self.on_handshake = on_handshake or (lambda cmd: (0, "0"))
        self.version_timeouts = []

    def run_cmd(self, cmd, timeout=60):
        if "--version" in cmd:
            self.version_timeouts.append(timeout)
            return self.on_version(cmd)
        return self.on_handshake(cmd)


def _adapter(monkeypatch, engine="probe-engine"):
    from src.domains.runtime.agents.sandbox.backends import cloud_base
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", (engine,))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: False))
    return cloud_base, cloud_base.E2BAdapterBase()


def test_version_probe_timeout_is_30s(monkeypatch):
    cloud_base, adapter = _adapter(monkeypatch)
    sb = _StubSandbox()
    out = adapter._probe_engines_shell(sb, {})
    assert sb.version_timeouts == [30], f"expected 30s probe, got {sb.version_timeouts}"
    assert out and out[0]["engine"] == "probe-engine"


def test_version_timeout_raises_probe_engine_timeout_with_warning(monkeypatch, caplog):
    cloud_base, adapter = _adapter(monkeypatch)

    def _timed_out(cmd):
        raise TimeoutError("simulated cold start: version probe timed out")

    sb = _StubSandbox(on_version=_timed_out)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(cloud_base.ProbeEngineTimeout):
            adapter._probe_engines_shell(sb, {})
    msg = caplog.text.lower()
    assert "probe-engine" in msg
    assert "timeout" in msg or "timed out" in msg
    assert "cold start" in msg
    assert "retry with a fresh sandbox" in msg


def test_non_timeout_exception_warns_and_skips_engine(monkeypatch, caplog):
    cloud_base, adapter = _adapter(monkeypatch)

    def _broken(cmd):
        raise RuntimeError("broken pipe")

    sb = _StubSandbox(on_version=_broken)
    with caplog.at_level(logging.WARNING):
        out = adapter._probe_engines_shell(sb, {})
    assert out == []
    assert "broken pipe" in caplog.text


def test_acp_deep_check_failure_warns_and_omits_engine(monkeypatch, caplog):
    from src.domains.runtime.agents.sandbox.backends import cloud_base
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", ("hermes",))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: True))
    adapter = cloud_base.E2BAdapterBase()
    sb = _StubSandbox(on_handshake=lambda cmd: (0, "0"))
    with caplog.at_level(logging.WARNING):
        out = adapter._probe_engines_shell(sb, {})
    assert out == [], "ACP-unusable engine must not be registered"
    assert "ACP deep check failed" in caplog.text
    assert "hermes" in caplog.text


def test_timeout_classification_not_by_message_substring():
    import errno as _errno
    from src.domains.runtime.agents.sandbox.backends import cloud_base
    cls = cloud_base.E2BAdapterBase

    assert cls._is_probe_timeout(RuntimeError("timed out after 30s")) is False
    class SdkTimeoutError(Exception):
        pass
    assert cls._is_probe_timeout(SdkTimeoutError("boom")) is True
    assert cls._is_probe_timeout(OSError(_errno.ETIMEDOUT, "cold start")) is True
    try:
        try:
            raise TimeoutError("inner")
        except TimeoutError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as outer:
        assert cls._is_probe_timeout(outer) is True


def test_normal_empty_probe_still_returns_empty_list(monkeypatch):
    cloud_base, adapter = _adapter(monkeypatch)
    sb = _StubSandbox(on_version=lambda cmd: (1, "command not found"))
    assert adapter._probe_engines_shell(sb, {}) == []




def test_probe_timeout_is_a_failure_not_an_empty_success():
    from src.domains.runtime.agents.sandbox.backends import cloud_base

    exc = cloud_base.ProbeEngineTimeout("hermes version probe timed out")
    assert isinstance(exc, Exception)
    assert "130597" not in str(exc)


def test_acp_deep_check_failure_marks_meta_inconclusive(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import cloud_base
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", ("hermes",))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: True))
    adapter = cloud_base.E2BAdapterBase()
    sb = _StubSandbox(on_handshake=lambda cmd: (0, "0"))
    meta = {}
    out = adapter._probe_engines_shell(sb, meta=meta)
    assert out == []
    assert meta["inconclusive"] is True
    assert any("ACP deep check failed" in e for e in meta["errors"])


def test_version_transport_error_marks_meta_inconclusive(monkeypatch):
    cloud_base, adapter = _adapter(monkeypatch, engine="hermes")

    def _broken(cmd):
        raise RuntimeError(
            "peer closed connection without sending complete message body "
            "(incomplete chunked read)")

    sb = _StubSandbox(on_version=_broken)
    meta = {}
    out = adapter._probe_engines_shell(sb, meta=meta)
    assert out == []
    assert meta["inconclusive"] is True
    assert any("peer closed connection" in e for e in meta["errors"])


def test_definitive_missing_engine_is_not_inconclusive(monkeypatch):
    cloud_base, adapter = _adapter(monkeypatch, engine="hermes")
    sb = _StubSandbox(on_version=lambda cmd: (1, "command not found"))
    meta = {}
    out = adapter._probe_engines_shell(sb, meta=meta)
    assert out == []
    assert meta["inconclusive"] is False
    assert meta["errors"] == []
