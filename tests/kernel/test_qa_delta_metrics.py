"""Unit tests for installable inter-round QA PR delta Prometheus collectors."""
from prometheus_client import CollectorRegistry, generate_latest

from src.kernel import qa_delta_metrics as qm


def test_noop_without_installed_registry(monkeypatch):
    monkeypatch.setattr(qm, "_INSTALLS", [])
    qm.observe_evaluate("same_base_exact_tree", 0.025)
    qm.observe_dispatch("attached")


def test_install_idempotent_bounded_labels_and_histogram():
    reg = CollectorRegistry()
    try:
        assert qm.install(reg) is True
        assert qm.install(reg) is False

        qm.observe_evaluate("same_base_exact_tree", 0.02)
        qm.observe_evaluate("git_timeout", 3.1)
        qm.observe_evaluate("unbounded_repo_name", float("nan"))
        qm.observe_dispatch("attached")
        qm.observe_dispatch("unexpected_status")

        assert reg.get_sample_value(
            f"{qm.EVALUATE_TOTAL_METRIC}", {"reason": "same_base_exact_tree"}
        ) == 1.0
        assert reg.get_sample_value(
            f"{qm.EVALUATE_TOTAL_METRIC}", {"reason": "git_timeout"}
        ) == 1.0
        assert reg.get_sample_value(
            f"{qm.EVALUATE_TOTAL_METRIC}", {"reason": "other"}
        ) == 1.0
        assert reg.get_sample_value(
            f"{qm.EVALUATE_DURATION_METRIC}_count", {"outcome": "ok"}
        ) == 1.0
        assert reg.get_sample_value(
            f"{qm.EVALUATE_DURATION_METRIC}_count", {"outcome": "timeout"}
        ) == 1.0
        assert reg.get_sample_value(
            f"{qm.EVALUATE_DURATION_METRIC}_count", {"outcome": "error"}
        ) is None
        assert reg.get_sample_value(
            f"{qm.DISPATCH_TOTAL_METRIC}", {"outcome": "attached"}
        ) == 1.0
        assert reg.get_sample_value(
            f"{qm.DISPATCH_TOTAL_METRIC}", {"outcome": "other"}
        ) == 1.0
    finally:
        assert qm.uninstall(reg) is True


def test_observability_registry_registers_qa_delta_collectors():
    from src.domains.insight import observability

    qm.observe_evaluate("patch_content_changed", 0.03)
    qm.observe_dispatch("skipped")
    body = generate_latest(observability.registry).decode("utf-8")
    assert qm.EVALUATE_TOTAL_METRIC in body
    assert qm.EVALUATE_DURATION_METRIC in body
    assert qm.DISPATCH_TOTAL_METRIC in body
