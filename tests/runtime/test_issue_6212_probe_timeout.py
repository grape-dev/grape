"""Issue #6212 — sandbox engine probe cold-start timeout must not be cached away.

Regression anchors for F1-F3:
1. `--version` probe timeout is 30s (was 15s), so a 12-15s cold start no longer
   falls off the edge.
2. Engine-level timeout raises ``ProbeEngineTimeout`` (distinct from not-found)
   and emits a WARNING carrying engine name + elapsed + suspected cold start;
   ACP deep-check failure also logs a WARNING instead of a silent ``continue``.
3. The worker orchestration treats that exception as a probe failure: the
   template does NOT enter the result list, does NOT get an ``ok=true``
   negative-cache entry, IS counted in the failure count (so the existing
   retry loop re-probes next round), and still kills the probe sandbox.
"""
from __future__ import annotations

import logging

import pytest


class _StubSandbox:
    """Minimal sandbox exposing only ``run_cmd`` (as ``_probe_engines_shell`` needs)."""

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
    """F1. Cold start measured 12-15s; 15s timeout used to drop the engine."""
    cloud_base, adapter = _adapter(monkeypatch)
    sb = _StubSandbox()
    out = adapter._probe_engines_shell(sb)
    assert sb.version_timeouts == [30], f"expected 30s probe, got {sb.version_timeouts}"
    assert out and out[0]["engine"] == "probe-engine"


def test_version_timeout_raises_probe_engine_timeout_with_warning(monkeypatch, caplog):
    """F2/F3. Timeout is not silently folded into 'engine absent'."""
    cloud_base, adapter = _adapter(monkeypatch)

    def _timed_out(cmd):
        raise TimeoutError("simulated cold start: version probe timed out")

    sb = _StubSandbox(on_version=_timed_out)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(cloud_base.ProbeEngineTimeout):
            adapter._probe_engines_shell(sb)
    # an empty result would be written as ok=true negative cache; we raised instead
    msg = caplog.text.lower()
    assert "probe-engine" in msg
    assert "timeout" in msg or "timed out" in msg
    assert "cold start" in msg
    assert "re-probe next round" in msg


def test_non_timeout_exception_warns_and_skips_engine(monkeypatch, caplog):
    """F2. Ordinary probe failures warn (no silent continue) but do not fail batch."""
    cloud_base, adapter = _adapter(monkeypatch)

    def _broken(cmd):
        raise RuntimeError("broken pipe")

    sb = _StubSandbox(on_version=_broken)
    with caplog.at_level(logging.WARNING):
        out = adapter._probe_engines_shell(sb)
    assert out == []
    assert "broken pipe" in caplog.text


def test_acp_deep_check_failure_warns_and_omits_engine(monkeypatch, caplog):
    """F2. A usable --version but unusable ACP must be visible in logs."""
    from src.domains.runtime.agents.sandbox.backends import cloud_base
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_PROBE_WHITELIST", ("hermes",))
    monkeypatch.setattr(cloud_base.E2BAdapterBase, "_box_acp_deep_check",
                        staticmethod(lambda name: True))
    adapter = cloud_base.E2BAdapterBase()
    sb = _StubSandbox(on_handshake=lambda cmd: (0, "0"))   # grep -c jsonrpc -> 0
    with caplog.at_level(logging.WARNING):
        out = adapter._probe_engines_shell(sb)
    assert out == [], "ACP-unusable engine must not be registered"
    assert "ACP deep check failed" in caplog.text
    assert "hermes" in caplog.text


def test_timeout_classification_not_by_message_substring():
    """F2 REQ-D16. Classification must use structured signals, never message text."""
    import errno as _errno
    from src.domains.runtime.agents.sandbox.backends import cloud_base
    cls = cloud_base.E2BAdapterBase

    # message says "timed out" but the type is generic -> NOT classified as timeout
    assert cls._is_probe_timeout(RuntimeError("timed out after 30s")) is False
    # structured type family -> timeout, regardless of message wording
    class SdkTimeoutError(Exception):
        pass
    assert cls._is_probe_timeout(SdkTimeoutError("boom")) is True
    # errno.ETIMEDOUT -> timeout
    assert cls._is_probe_timeout(OSError(_errno.ETIMEDOUT, "cold start")) is True
    # timeout wrapped as cause/context is still recognised
    try:
        try:
            raise TimeoutError("inner")
        except TimeoutError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as outer:
        assert cls._is_probe_timeout(outer) is True


def test_normal_empty_probe_still_returns_empty_list(monkeypatch):
    """Guard: 'all not-found' stays a SUCCESS path (worker writes ok=true cache)."""
    cloud_base, adapter = _adapter(monkeypatch)
    sb = _StubSandbox(on_version=lambda cmd: (1, "command not found"))
    assert adapter._probe_engines_shell(sb) == []


# ── F3 orchestration contract ────────────────────────────────────────────────
# 编排侧（cloud_worker._probe_templates_engines 闭包）不可在单测里直接驱动；
# 它依赖的是异常契约，而契约本身在这里断言。帧装配细节由运行时/E2E 套件覆盖。


def test_probe_timeout_is_a_failure_not_an_empty_success():
    """超时抛出的异常必须是 Exception 子类（编排层的 `except Exception` 才会计数
    失败而不是当成「无引擎的成功」写 ok=true 负缓存），且不带 130597 资源忙标记
    （不该触发批内退避重试）。"""
    from src.domains.runtime.agents.sandbox.backends import cloud_base

    exc = cloud_base.ProbeEngineTimeout("hermes version probe timed out")
    assert isinstance(exc, Exception)
    assert "130597" not in str(exc)
