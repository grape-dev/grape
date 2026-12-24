import os
import re
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
RULE = "GrapeRuntimeCredentialRejected"
NORMALIZED_LABELS = {"ip_bucket", "hash_bucket", "diag"}
RAW_LABELS = {"ip", "hash8", "hash_bucket_", "prefix"}


def _alerts():
    pytest.importorskip("yaml")
    import yaml
    with open(ALERTS, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _rules():
    return {r["alert"]: r for g in _alerts()["groups"] for r in g["rules"]}


def _agg_labels(expr: str) -> set:
    m = re.search(r"sum\s+by\s*\(([^)]*)\)", expr)
    assert m, f"告警表达式缺少 sum by(...) 分组：{expr}"
    return {x.strip() for x in m.group(1).split(",") if x.strip()}


def _annotation_labels(rule: dict) -> set:
    text = " ".join(str(v) for v in (rule.get("annotations") or {}).values())
    return set(re.findall(r"\$labels\.([A-Za-z_][A-Za-z0-9_]*)", text))


def _metric_contract():
    pytest.importorskip("prometheus_client")
    from src.domains.insight.observability import registry as _obs_registry
    from src.domains.runtime.routes import runtime as rt

    rt._cred_reject_metrics()
    collectors = getattr(_obs_registry, "_names_to_collectors", {})
    collector = (collectors.get("grape_runtime_credential_rejected_total")
                 or collectors.get("grape_runtime_credential_rejected"))
    assert collector is not None, "grape_runtime_credential_rejected 未在任何路径注册"
    return f"{collector._name}_total", set(collector._labelnames)


def _rule_block() -> str:
    raw = open(ALERTS, encoding="utf-8").read()
    start = raw.index("Issue #3878：被撤权")
    end = raw.index(RULE, start)
    return raw[start:end]


class TestAggregationLabelsAreSameSource:
    def test_group_labels_equal_the_registered_counter_labels(self):
        _name, code_labels = _metric_contract()
        assert code_labels == NORMALIZED_LABELS, code_labels
        expr = _rules()[RULE]["expr"]
        assert _agg_labels(expr) == code_labels, (
            f"sum by(...) 必须与指标标签同名同源：rule={_agg_labels(expr)} code={code_labels}")

    def test_grouping_uses_no_raw_high_cardinality_label(self):
        grouped = _agg_labels(_rules()[RULE]["expr"])
        assert not (grouped & RAW_LABELS), grouped
        assert grouped == NORMALIZED_LABELS, grouped

    def test_metric_name_is_the_exposed_counter_total(self):
        expected, _labels = _metric_contract()
        expr = _rules()[RULE]["expr"]
        assert expected == "grape_runtime_credential_rejected_total", expected
        assert expected in expr, f"表达式必须消费 {expected}：{expr}"

    def test_route_emits_exactly_the_labels_the_rule_groups_by(self):
        pytest.importorskip("prometheus_client")
        from src.domains.runtime.routes import runtime as rt

        ipb, hb, diag = rt._cred_metric_labels("203.0.113.9", "aabbccdd", "revoked")
        assert ipb == "203.0.113.0/24", ipb
        assert hb == "aa", hb
        assert diag in ("revoked", "unknown", "other"), diag
        grouped = _agg_labels(_rules()[RULE]["expr"])
        assert {"ip_bucket", "hash_bucket", "diag"} == grouped


class TestAnnotationsAndGuidance:
    def test_annotations_only_reference_existing_labels(self):
        rule = _rules()[RULE]
        used = _annotation_labels(rule)
        assert used, "annotation 应带定位字段"
        assert used <= NORMALIZED_LABELS, f"annotation 引用了不存在的标签：{used - NORMALIZED_LABELS}"
        assert used & {"ip_bucket", "hash_bucket"}, "annotation 至少要能区分来源与凭据桶"

    def test_rule_comment_documents_the_normalized_labels(self):
        block = _rule_block()
        assert "ip_bucket" in block and "hash_bucket" in block, block
        assert "labels: ip/hash8/diag" not in block, "注释仍写原始标签口径（与实现不符）"
        assert "sum by (ip, hash8, diag)" not in block

    def test_threshold_and_window_match_code_defaults(self):
        from src.domains.runtime.routes import runtime as rt

        expr = _rules()[RULE]["expr"]
        threshold = rt._cred_reject_threshold()
        window_min = int(rt._cred_reject_window() // 60)
        assert f">= {threshold}" in expr, f"阈值漂移：code={threshold} expr={expr}"
        assert f"[{window_min}m]" in expr, f"窗口漂移：code={window_min}m expr={expr}"
        assert _rules()[RULE]["for"] == "5m"


class TestRuleShape:
    def test_rule_present_with_warning_severity(self):
        rule = _rules()[RULE]
        assert rule["labels"]["severity"] == "warning"
        assert rule["for"] == "5m"

    def test_rule_is_reachable_from_issue_anchor(self):
        assert _rule_block().strip()
