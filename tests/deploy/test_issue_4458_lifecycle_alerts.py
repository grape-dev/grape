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


def test_pairing_rule_is_boot_scoped_and_ignores_running_processes():
    rule = _rules(ALERTS)["GrapeServiceExitPairingMissing"]
    expr = rule["expr"]
    assert "grape_service_lifecycle_unpaired_boots_total" in expr
    assert "grape_service_lifecycle_events_total" not in expr, \
        "运行中的进程不参与配对比较，否则长期误报"
    assert 'event="start"' not in expr and 'event="exit"' not in expr
    assert rule["labels"]["severity"] == "warning"


def test_pairing_rule_counts_orphan_boots_not_start_exit_gap():
    rule = _rules(ALERTS)["GrapeServiceExitPairingMissing"]
    expr = rule["expr"]
    assert expr.strip().startswith("sum by (service)"), expr
    assert "increase(" in expr and "[1h]" in expr and "> 0" in expr
    assert "unpaired" in rule["annotations"]["description"]


def test_loki_ruleset_has_lifecycle_queries():
    rules = _rules(LOKI)
    assert "GrapeServiceExitPairingMissingLogs" in rules
    assert "GrapeWebhookGitcode5xxLogs" in rules
    assert "GrapeDbLockBackgroundSlowHoldLogs" in rules
    pairing = rules["GrapeServiceExitPairingMissingLogs"]["expr"]
    assert "unpaired_previous_boot" in pairing
    assert "count_over_time" in pairing
    assert "kernel ports bound" not in pairing
