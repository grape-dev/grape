from prometheus_client import CollectorRegistry

from src.kernel import runtime_obs_metrics as metrics


def test_install_returns_true():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    metrics.reset_for_tests()


def test_install_idempotent():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    assert metrics.install(reg) is True
    metrics.reset_for_tests()


def test_delivery_mode_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_delivery_mode("code_pr", "resolved")
        assert reg.get_sample_value(
            "grape_runtime_delivery_mode_resolved_total",
            {"mode": "code_pr", "outcome": "resolved"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_task_verdict_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_task_verdict("blocked", "declared")
        assert reg.get_sample_value(
            "grape_runtime_task_verdict_total",
            {"verdict": "blocked", "outcome": "declared"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_task_verdict_not_blocked():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_task_verdict("", "not_blocked")
        assert reg.get_sample_value(
            "grape_runtime_task_verdict_total",
            {"verdict": "", "outcome": "not_blocked"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_vcs_cache_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_vcs_cache("issue_readback", "hit")
        assert reg.get_sample_value(
            "grape_runtime_vcs_readback_cache_total",
            {"cache": "issue_readback", "outcome": "hit"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_vcs_deadline_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_vcs_deadline("ok")
        assert reg.get_sample_value(
            "grape_runtime_vcs_readback_deadline_total",
            {"outcome": "ok"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_vcs_duration_observed():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.observe_vcs_readback_duration(0.5)
        samples = list(reg.collect())
        found = any(
            s.name == "grape_runtime_vcs_readback_duration_seconds"
            for s in samples
        )
        assert found
    finally:
        metrics.reset_for_tests()


def test_broadcast_admission_recorded():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_broadcast_admission("admit", "ok")
        assert reg.get_sample_value(
            "grape_runtime_broadcast_admission_total",
            {"outcome": "admit", "reason": "ok"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_unknown_delivery_mode_maps_to_unknown():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_delivery_mode("nonexistent_mode", "resolved")
        assert reg.get_sample_value(
            "grape_runtime_delivery_mode_resolved_total",
            {"mode": "unknown", "outcome": "resolved"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_unknown_verdict_maps_to_unknown():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_task_verdict("nonexistent_verdict", "declared")
        assert reg.get_sample_value(
            "grape_runtime_task_verdict_total",
            {"verdict": "unknown", "outcome": "declared"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_unknown_broadcast_reason_maps_to_unknown():
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record_broadcast_admission("reject", "nonexistent_reason")
        assert reg.get_sample_value(
            "grape_runtime_broadcast_admission_total",
            {"outcome": "reject", "reason": "unknown"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_reset_for_tests_clears_state():
    reg1 = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg1) is True
    metrics.record_delivery_mode("code_pr", "resolved")
    metrics.reset_for_tests()
    reg2 = CollectorRegistry()
    assert metrics.install(reg2) is True
    try:
        assert reg2.get_sample_value(
            "grape_runtime_delivery_mode_resolved_total",
            {"mode": "code_pr", "outcome": "resolved"}) is None
    finally:
        metrics.reset_for_tests()
