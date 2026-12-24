from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize("rel", [
    ".env.example",
    "deploy/docker-compose.yml",
    "deploy/systemd/grape-worker-server.service",
    "scripts/grape-systemd-run.sh",
    "scripts/start-worker.sh",
])
def test_deploy_surface_declares_relay_target(rel):
    assert "OTLP_RELAY_TARGET" in _read(rel), f"{rel} 未声明 OTLP_RELAY_TARGET"


def test_compose_sets_relay_target_for_worker_server():
    text = _read("deploy/docker-compose.yml")
    block = text.split("  grape-worker-server:", 1)[1].split("  grape-insight-server:", 1)[0]
    assert "OTLP_RELAY_TARGET" in block


def test_alerts_rule_for_relay_503():
    text = _read("deploy/alerts.yml")
    assert "GrapeTraceRelayRejected" in text
    compact = "".join(text.split())
    assert 'grape_trace_relay_requests_total{status="503"}' in compact.replace("'", '"')
    rule = text.split("GrapeTraceRelayRejected", 1)[1][:600]
    assert "for: 5m" in rule
    assert "OTLP_RELAY_TARGET" in rule, "告警文案需指明 OTLP_RELAY_TARGET 未配置"
