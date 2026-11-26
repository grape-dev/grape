"""Issue #3751：`deploy/alerts.yml` 的 GrapeRuntimeCredentialRejectByReason 与代码侧口径一致性。

两条告警通道必须同语义：应用内按 (指纹, IP) 每维一条事件（`alerts.SEED_RULES`），
Prometheus 侧按 reason 粗粒度速率（低基数）。反向也钉死：种子规则的 `seed_source`
必须在 alerts.yml 里真实存在（可追溯）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
RULE = "runtime_credential_rejected_repeat"
ALERT = "GrapeRuntimeCredentialRejectByReason"


def _alerts():
    pytest.importorskip("yaml")
    import yaml
    with open(ALERTS, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _rules():
    return {r["alert"]: r for g in _alerts()["groups"] for r in g["rules"]}


class TestPrometheusRule:
    def test_rule_present_with_warning_severity(self):
        rule = _rules()[ALERT]
        assert rule["labels"]["severity"] == "warning"
        assert rule["for"] == "5m"

    def test_expr_consumes_the_counter_by_reason_only(self):
        expr = _rules()[ALERT]["expr"]
        assert "grape_runtime_credential_reject_by_reason_total" in expr, expr
        assert "sum by (reason)" in expr, "只按 reason 聚合：指纹/IP 标签会被随机 token 打爆基数"
        assert "token_fp" not in expr and "ip" not in expr.split("grape_", 1)[1], \
            "Prometheus 侧不得引入指纹/IP 维度（基数风险）"
        assert "> 5" in expr, "阈值与种子规则一致（5 次/10 分钟，覆盖现场 8–9 次/10min）"

    def test_annotation_uses_emitted_log_fields(self):
        raw = open(ALERTS, encoding="utf-8").read()
        start = raw.index("Issue #3751：runtime 凭据拒绝速率")
        end = raw.find("\n      - alert:", raw.index(ALERT, start))
        block = raw[start:] if end < 0 else raw[start:end]
        for field in ("fp=", "ip=", "method=", "path=", "cred_id=", "status=", "reason="):
            assert field in block, f"告警指引里的 grep 字段 {field} 必须与 route 实际日志同口径"
        assert "grape_t_obs_runtime_credential_rejects" in block

    def test_counter_is_registered_in_observability(self):
        pytest.importorskip("prometheus_client")
        from prometheus_client import generate_latest
        from src.domains.insight.observability import RUNTIME_CREDENTIAL_REJECTED_TOTAL, registry
        RUNTIME_CREDENTIAL_REJECTED_TOTAL.labels(reason="not_found").inc()
        body = generate_latest(registry).decode()
        assert "grape_runtime_credential_reject_by_reason_total{" in body
        assert 'reason="not_found"' in body


class TestSeedTraceability:
    def test_seed_source_exists_in_alerts_yml(self):
        from src.domains.insight.observability import alerts as al
        rule = next(r for r in al.SEED_RULES if r["name"] == RULE)
        assert rule["seed_source"] == ALERT
        assert rule["seed_source"] in _rules(), rule["seed_source"]

    def test_threshold_and_window_match(self):
        from src.domains.insight.observability import alerts as al
        seed = next(r for r in al.SEED_RULES if r["name"] == RULE)
        assert seed["threshold"] == 5
        assert seed["window_sec"] == 600
        assert al.RUNTIME_CRED_REJECT_WINDOW_SEC == seed["window_sec"]
        assert al.RUNTIME_CRED_REJECT_PRESENCE_SEC > seed["window_sec"], \
            "存在期必须 > 统计窗口，否则停掉后永远收不了口"