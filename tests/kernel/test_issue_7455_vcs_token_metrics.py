import pytest


def test_metric_module_registers_and_counts_by_channel_and_status():
    pytest.importorskip("prometheus_client")
    from prometheus_client import CollectorRegistry

    from src.kernel import vcs_token_metrics as m

    m.reset_for_tests()
    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False

    m.record_auth_failure("cli_session", 401)
    m.record_auth_failure("askpass_short", 401)
    m.record_auth_failure("askpass_short", 403)
    m.record_auth_failure("legacy_env", 401)
    m.record_auth_failure("unknown", 500)

    samples = {}
    for metric in reg.collect():
        if metric.name == "grape_vcs_token_auth_failures":
            for s in metric.samples:
                if s.name.endswith("_total"):
                    samples[tuple(sorted(s.labels.items()))] = s.value
    assert samples[(("channel", "cli_session"), ("status", "401"))] == 1.0
    assert samples[(("channel", "askpass_short"), ("status", "401"))] == 1.0
    assert samples[(("channel", "askpass_short"), ("status", "403"))] == 1.0
    assert samples[(("channel", "legacy_env"), ("status", "401"))] == 1.0
    assert samples[(("channel", "other"), ("status", "other"))] == 1.0
    assert set(m.CHANNELS) == {"cli_session", "askpass_short", "legacy_env"}
    assert set(m.STATUSES) == {"401", "403"}


def test_legacy_snapshot_counts_without_prometheus_install():
    # Worker package never calls install() and has no /metrics; the heartbeat still needs
    # the legacy_env totals, so the in-process counter must advance without a registry.
    from src.kernel import vcs_token_metrics as m

    m.reset_for_tests()
    m.record_auth_failure_safe("legacy_env", 401)
    m.record_auth_failure_safe("legacy_env", 401)
    m.record_auth_failure_safe("legacy_env", 403)
    m.record_auth_failure_safe("cli_session", 401)
    assert m.legacy_snapshot() == {
        "vcs_legacy_auth_failures_401": 2,
        "vcs_legacy_auth_failures_403": 1,
    }
