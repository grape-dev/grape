"""Issue #3878：`deploy/alerts.yml` 的 GrapeRuntimeCredentialRejected 与指标标签同源。

PR #2192 第二轮复审 Required：告警表达式写的是 `sum by (ip, hash8, diag)`，而实现侧
（`src/domains/runtime/routes/runtime.py::_cred_metric_labels`）为压基数已把标签归一为
`ip_bucket`/`hash_bucket`/`diag`。Prometheus 对序列上不存在的分组标签是**直接丢弃**
（不报错），于是聚合退化成「每个 diag 一个全局桶」——全平台任意来源（任意 IP、任意
凭据）10 分钟累计 ≥5 次就告警，且 annotation 的 `{{ $labels.ip }}`/`{{ $labels.hash8 }}`
渲染为空，按凭据定位的能力静默失效。

本用例把「规则分组标签 / 指标名 / annotation 引用字段 / 阈值窗口」四件事钉在代码侧真值
上（先例：tests/deploy/test_issue_3750_alerts_yml.py），后续任何一侧改名都会变红。
"""
import os
import re
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
RULE = "GrapeRuntimeCredentialRejected"
# 代码侧归一标签的契约（`_cred_metric_labels` 的返回值顺序 + Counter 的 labelnames）。
NORMALIZED_LABELS = {"ip_bucket", "hash_bucket", "diag"}
# 归一前的原始标签：一旦出现在 sum by(...) 里就会导致分组被丢弃（本轮回归形态）。
RAW_LABELS = {"ip", "hash8", "hash_bucket_", "prefix"}


def _alerts():
    pytest.importorskip("yaml")
    import yaml
    with open(ALERTS, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _rules():
    return {r["alert"]: r for g in _alerts()["groups"] for r in g["rules"]}


def _agg_labels(expr: str) -> set:
    """`sum by (a, b, c) (...)` → {"a","b","c"}；没有 sum by 时返回空集。"""
    m = re.search(r"sum\s+by\s*\(([^)]*)\)", expr)
    assert m, f"告警表达式缺少 sum by(...) 分组：{expr}"
    return {x.strip() for x in m.group(1).split(",") if x.strip()}


def _annotation_labels(rule: dict) -> set:
    """annotation 里引用的 `$labels.X` 字段集合。"""
    text = " ".join(str(v) for v in (rule.get("annotations") or {}).values())
    return set(re.findall(r"\$labels\.([A-Za-z_][A-Za-z0-9_]*)", text))


def _metric_contract():
    """代码侧真值：(指标名, 标签名集合)。

    取值优先走 insight observability 的共享 registry——pytest.ini 的 `pythonpath = src`
    会同时允许 `src.domains...` 与 `domains...` 两种 import 路径，模块对象可能被加载两次
    （第二次 `Counter(...)` 撞 DuplicateTimeseries、模块内缓存为 None），但 registry 里
    只有首个实例的 collector，是真正的「代码注册了什么」的真值。
    """
    pytest.importorskip("prometheus_client")
    from src.domains.insight.observability import registry as _obs_registry
    from src.domains.runtime.routes import runtime as rt

    rt._cred_reject_metrics()  # 触发惰性接线（重复 import 时返回 None，但 collector 已在 registry）
    collectors = getattr(_obs_registry, "_names_to_collectors", {})
    collector = (collectors.get("grape_runtime_credential_rejected_total")
                 or collectors.get("grape_runtime_credential_rejected"))
    assert collector is not None, "grape_runtime_credential_rejected 未在任何路径注册"
    return f"{collector._name}_total", set(collector._labelnames)


def _rule_block() -> str:
    """规则上方注释块（Issue 锚点 → alert 名之间）。"""
    raw = open(ALERTS, encoding="utf-8").read()
    start = raw.index("Issue #3878：被撤权")
    end = raw.index(RULE, start)
    return raw[start:end]


class TestAggregationLabelsAreSameSource:
    def test_group_labels_equal_the_registered_counter_labels(self):
        """真值取自代码里注册的 Counter：告警分组标签必须与它集合相等。"""
        _name, code_labels = _metric_contract()
        assert code_labels == NORMALIZED_LABELS, code_labels
        expr = _rules()[RULE]["expr"]
        assert _agg_labels(expr) == code_labels, (
            f"sum by(...) 必须与指标标签同名同源：rule={_agg_labels(expr)} code={code_labels}")

    def test_grouping_uses_no_raw_high_cardinality_label(self):
        """原始 ip/hash8 不得出现在分组里（不存在的标签会被丢弃 → 全局桶）。"""
        grouped = _agg_labels(_rules()[RULE]["expr"])
        assert not (grouped & RAW_LABELS), grouped
        assert grouped == NORMALIZED_LABELS, grouped

    def test_metric_name_is_the_exposed_counter_total(self):
        """表达式消费的指标名 = 代码注册的 Counter（+ `_total` 后缀）。"""
        expected, _labels = _metric_contract()
        expr = _rules()[RULE]["expr"]
        assert expected == "grape_runtime_credential_rejected_total", expected
        assert expected in expr, f"表达式必须消费 {expected}：{expr}"

    def test_route_emits_exactly_the_labels_the_rule_groups_by(self):
        """代码侧实际产出的标签值 → 键名与该规则分组一致（能 .labels(**) 直接喂）。"""
        pytest.importorskip("prometheus_client")
        from src.domains.runtime.routes import runtime as rt

        ipb, hb, diag = rt._cred_metric_labels("203.0.113.9", "aabbccdd", "revoked")
        assert ipb == "203.0.113.0/24", ipb
        assert hb == "aa", hb
        assert diag in ("revoked", "unknown", "other"), diag
        grouped = _agg_labels(_rules()[RULE]["expr"])
        # 归一路径产出的三个键必须正好覆盖分组标签（多一个 = 分组丢标签，少一个 = 规则漂移）
        assert {"ip_bucket", "hash_bucket", "diag"} == grouped


class TestAnnotationsAndGuidance:
    def test_annotations_only_reference_existing_labels(self):
        """`{{ $labels.X }}` 引用的字段必须在指标上存在，否则触发时渲染为空。"""
        rule = _rules()[RULE]
        used = _annotation_labels(rule)
        assert used, "annotation 应带定位字段"
        assert used <= NORMALIZED_LABELS, f"annotation 引用了不存在的标签：{used - NORMALIZED_LABELS}"
        assert used & {"ip_bucket", "hash_bucket"}, "annotation 至少要能区分来源与凭据桶"

    def test_rule_comment_documents_the_normalized_labels(self):
        """注释是运维第一手指引：必须写明归一标签名，且不得残留旧的 ip/hash8 口径。"""
        block = _rule_block()
        assert "ip_bucket" in block and "hash_bucket" in block, block
        assert "labels: ip/hash8/diag" not in block, "注释仍写原始标签口径（与实现不符）"
        assert "sum by (ip, hash8, diag)" not in block

    def test_threshold_and_window_match_code_defaults(self):
        """阈值/窗口与代码默认（5 次 / 600s）一致；服务端覆盖 env 时需同步改 expr。"""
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
        """Issue #3878 锚点存在且紧邻本规则（注释块非空）。"""
        assert _rule_block().strip()