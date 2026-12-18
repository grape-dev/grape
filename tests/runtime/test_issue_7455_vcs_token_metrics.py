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


def test_metric_is_installed_by_observability_registry():
    obs_src = open("src/domains/insight/observability/__init__.py", encoding="utf-8").read()
    assert "_install_vcs_token_metrics(registry)" in obs_src