import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_metric_module_registers_and_counts():
    pytest.importorskip("prometheus_client")
    from prometheus_client import CollectorRegistry
    from src.kernel import credential_health_metrics as m

    m.reset_for_tests()
    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False

    m.record("gitcode", "expired")
    m.record("gitcode", "expired")
    m.record("github", "denied")
    m.record("gitcode", "ok")

    samples = {}
    for metric in reg.collect():
        if metric.name == "grape_credential_health":
            for s in metric.samples:
                if s.name.endswith("_total"):
                    samples[tuple(sorted(s.labels.items()))] = s.value
    assert samples[(("health", "expired"), ("provider", "gitcode"))] == 2.0
    assert samples[(("health", "denied"), ("provider", "github"))] == 1.0
    assert samples[(("health", "ok"), ("provider", "gitcode"))] == 1.0


def test_labels_are_bounded_enums_only():
    from src.kernel import credential_health_metrics as m

    assert m._norm_provider("") == "other"
    assert m._norm_provider("x" * 40) == "other"
    assert m._norm_provider("非ascii") == "other"
    assert m._norm_health("bogus") == "other"
    assert set(m.HEALTHS) >= {"ok", "expired", "denied"}


def test_record_health_metric_forwards_and_never_raises(monkeypatch):
    from src.kernel import credential_health_metrics as m
    from src.domains.mgmt.user import credential_health as ch

    calls = []
    monkeypatch.setattr(m, "record", lambda p, h: calls.append((p, h)))
    ch._record_health_metric("gitcode", "expired")
    assert calls == [("gitcode", "expired")]

    def _boom(*_a, **_k):
        raise RuntimeError("metrics down")

    monkeypatch.setattr(m, "record", _boom)
    ch._record_health_metric("gitcode", "expired")


def test_alert_rule_parses_and_targets_metric():
    data = yaml.safe_load((ROOT / "deploy/alerts.yml").read_text(encoding="utf-8"))
    rules = [r for g in data.get("groups", []) for r in g.get("rules", [])]
    rule = next((r for r in rules if r.get("alert") == "GrapeCredentialHealthDegraded"), None)
    assert rule is not None, "deploy/alerts.yml 缺 GrapeCredentialHealthDegraded"
    assert "grape_credential_health_total" in rule["expr"]
    assert "expired" in rule["expr"] and "denied" in rule["expr"]
    assert rule.get("for") == "5m"
    text = (ROOT / "deploy/alerts.yml").read_text(encoding="utf-8")
    assert "<undecided" in text
    obs = (ROOT / "src/domains/insight/observability/__init__.py").read_text(encoding="utf-8")
    assert "_install_credential_health_metrics(registry)" in obs


def test_domain_valid_is_folded_to_ok():
    from prometheus_client import CollectorRegistry
    from src.kernel import credential_health_metrics as m

    m.reset_for_tests()
    reg = CollectorRegistry()
    assert m.install(reg)
    m.record("gitcode", "valid")
    samples = {}
    for metric in reg.collect():
        if metric.name == "grape_credential_health":
            for s in metric.samples:
                if s.name.endswith("_total"):
                    samples.update(s.labels)
                    assert s.labels.get("health") != "other", f"valid 落到 other: {s.labels}"
    assert any(k == "health" for k in (samples or {}))
