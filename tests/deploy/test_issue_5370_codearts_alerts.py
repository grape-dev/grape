from pathlib import Path

import yaml

ALERTS = Path(__file__).resolve().parents[2] / "deploy" / "alerts.yml"


def _rules() -> dict:
    doc = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))
    out = {}
    for group in doc.get("groups", []):
        for rule in group.get("rules", []):
            if rule.get("alert"):
                out[rule["alert"]] = rule
    return out


def test_residual_alert_uses_heartbeat_derived_node_series():
    rules = _rules()
    rule = rules["GrapeCodeartsTasksResidualHigh"]
    assert "grape_node_codearts_tasks_residual_dirs" in rule["expr"]
    assert "grape_node_codearts_tasks_residual_bytes" in rule["expr"]
    assert "> 50" in rule["expr"]
    assert "(20 * 1024 * 1024 * 1024)" in rule["expr"]
    assert rule["labels"]["severity"] == "warning"


def test_annotations_render_with_prometheus_builtin_templates_only():
    rule = _rules()["GrapeCodeartsTasksResidualHigh"]
    forbidden = ("default ", "toYaml", "b64enc", "required ")
    for field in ("summary", "description"):
        tpl = str(rule["annotations"].get(field, ""))
        for fn in forbidden:
            assert fn not in tpl, f"{field} 使用了非法模板函数 {fn.strip()!r}"
