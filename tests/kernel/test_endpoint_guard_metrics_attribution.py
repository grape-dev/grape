from prometheus_client import CollectorRegistry

from src.kernel import endpoint_guard_metrics as metrics


def test_chat_analyze_image_feature_is_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record("chat_analyze_image", "download", "blocked", "host_not_allowed")
        assert reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "chat_analyze_image", "operation": "download",
            "outcome": "blocked", "reason": "host_not_allowed"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_invalid_image_reason_is_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record("chat_analyze_image", "download", "failed", "invalid_image")
        assert reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "chat_analyze_image", "operation": "download",
            "outcome": "failed", "reason": "invalid_image"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_unknown_feature_not_misattributed():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record("nonexistent_feature", "download", "blocked", "network_error")
        val = reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "attachment_materialize", "operation": "download",
            "outcome": "blocked", "reason": "network_error"})
        assert val is None or val == 0.0
        assert reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "unknown", "operation": "download",
            "outcome": "blocked", "reason": "network_error"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_unknown_reason_not_misattributed():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record("chat_analyze_image", "download", "failed", "nonexistent_reason")
        val = reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "chat_analyze_image", "operation": "download",
            "outcome": "failed", "reason": "network_error"})
        assert val is None or val == 0.0
        assert reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "chat_analyze_image", "operation": "download",
            "outcome": "failed", "reason": "unknown"}) == 1.0
    finally:
        metrics.reset_for_tests()
