"""Issue #4458：三类告警/查询规则可加载（bg 慢持有 / webhook 5xx / 退出配对缺失）。"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ALERTS = ROOT / "deploy" / "alerts.yml"
LOKI = ROOT / "deploy" / "loki-rules.yml"


def _rules(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    out = {}
    for group in doc.get("groups", []):
        for rule in group.get("rules", []):
            if rule.get("alert"):
                out[rule["alert"]] = rule
    return out


def test_alerts_yaml_has_three_issue_4458_rules():
    rules = _rules(ALERTS)
    assert "GrapeDbLockBackgroundHoldExceeded" in rules
    assert "GrapeWebhookGitcode5xx" in rules
    assert "GrapeServiceExitPairingMissing" in rules


def test_bg_hold_rule_targets_bg_owners_and_hold_max_metric():
    rule = _rules(ALERTS)["GrapeDbLockBackgroundHoldExceeded"]
    assert "grape_db_lock_hold_max_exceeded_total" in rule["expr"]
    assert 'owner=~"bg:.*"' in rule["expr"]
    assert rule["labels"]["severity"] == "warning"


def test_webhook_5xx_rule_targets_gitcode_route():
    rule = _rules(ALERTS)["GrapeWebhookGitcode5xx"]
    assert 'route="/webhook/gitcode"' in rule["expr"]
    assert rule["labels"]["severity"] == "critical"


def test_pairing_rule_uses_lifecycle_counter():
    rule = _rules(ALERTS)["GrapeServiceExitPairingMissing"]
    assert "grape_service_lifecycle_events_total" in rule["expr"]
    assert "start" in rule["expr"] and "exit" in rule["expr"]


def test_loki_ruleset_has_lifecycle_queries():
    rules = _rules(LOKI)
    assert "GrapeServiceExitPairingMissingLogs" in rules
    assert "GrapeWebhookGitcode5xxLogs" in rules
    assert "GrapeDbLockBackgroundSlowHoldLogs" in rules
    assert "service_exit" in rules["GrapeServiceExitPairingMissingLogs"]["expr"]