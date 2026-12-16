"""Issue #6709：nginx-gateway OTLP TRACE exporter 导出失败治理的配置契约。

三类失败（连接重置 / 请求体不可重放 / collector 不可达）必须：
- exporter 收敛到本机 Alloy（127.0.0.1:4318），由 Alloy 统一重试/批处理；
- 从 nginx error.log 派生 `nginx_gateway_otlp_export_errors_total{reason}` 与
  `nginx_gateway_otlp_dropped_spans_total`；
- alarming + dashboard + 文档给出可执行排障/降级/恢复口径；
- 下发脚本幂等、`nginx -t` 失败可回滚，且未装 ngx_otel_module 的构建不被误改。

seam（配置契约）：直接断言仓库内可部署产物（nginx 片段 / alloy / 告警 / 看板 /
安装脚本），任意一侧改名或规则漂移即变红。
"""
import json
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

OTEL_CONF = os.path.join(ROOT, "deploy", "nginx-grape-otel.conf")
INSTALLER = os.path.join(ROOT, "deploy", "install-nginx-grape-gateway.sh")
ALLOY = os.path.join(ROOT, "deploy", "alloy-config.alloy")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
LOKI_RULES = os.path.join(ROOT, "deploy", "loki-rules.yml")
DASHBOARD = os.path.join(ROOT, "deploy", "grafana", "dashboards", "grape-nginx-otlp.json")
README = os.path.join(ROOT, "deploy", "README.md")

REASONS = {"connection_reset", "body_not_replayable", "collector_unreachable"}
EXPORT_METRIC = "nginx_gateway_otlp_export_errors_total"
DROPPED_METRIC = "nginx_gateway_otlp_dropped_spans_total"


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _yaml_rules(path):
    pytest.importorskip("yaml")
    import yaml
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return {r["alert"]: r for g in data["groups"] for r in g.get("rules", [])}


def _alloy_blocks(text, kind):
    """按花括号配平切出 `kind "..." { ... }` 块（用于语义断言而非子串匹配）。"""
    out = []
    for m in re.finditer(kind + r"\s+\"[^\"]*\"\s*\{", text):
        i = m.end() - 1
        depth = 0
        for k in range(i, len(text)):
            if text[k] == "{":
                depth += 1
            elif text[k] == "}":
                depth -= 1
                if depth == 0:
                    out.append(text[m.start():k + 1])
                    break
    return out


class TestNginxOtelConfig:
    def test_exporter_targets_local_alloy_otlp(self):
        conf = _read(OTEL_CONF)
        assert "otel_exporter" in conf
        assert re.search(r"endpoint\s+127\.0\.0\.1:4318;", conf), "必须改指本机 Alloy OTLP/HTTP"
        assert "otel_service_name grape-nginx-gateway;" in conf

    def test_batch_is_small_and_short_interval(self):
        conf = _read(OTEL_CONF)
        assert re.search(r"interval\s+5s;", conf)
        assert re.search(r"batch_size\s+256;", conf)
        assert re.search(r"batch_count\s+2;", conf)

    def test_trace_and_context_enabled(self):
        conf = _read(OTEL_CONF)
        assert "otel_trace on;" in conf
        assert "otel_trace_context propagate;" in conf


class TestInstallScript:
    def test_script_is_bash_valid(self):
        assert subprocess.run(["bash", "-n", INSTALLER], capture_output=True).returncode == 0

    def test_otel_snippet_installed_before_nginx_test_guard(self):
        script = _read(INSTALLER)
        assert "nginx-grape-otel.conf" in script
        assert "NGINX_OTEL_MODULE" in script
        assert "nginx_supports_otel" in script
        copy_at = script.index('install_file "$HERE/$OTEL_CONF"')
        guard_at = script.index('"$NGINX_CMD" -t')
        assert copy_at < guard_at, "otel 片段必须在 nginx -t 守卫之前下发，失败才能回滚"

    def test_module_detection_avoids_breaking_plain_builds(self):
        script = _read(INSTALLER)
        assert '"$NGINX_CMD" -V' in script, "用 nginx -V 探测构建是否带 otel 模块"
        assert re.search(r"\*otel\*|\*opentelemetry\*", script), "build 字符串里匹配 otel"
        assert "load_module" in script, "模块也可能通过 load_module 动态加载"
        assert "pipefail" in script and "SIGPIPE" in script, "必须规避 pipefail 下 nginx -V | grep -q 的误判"


class TestAlloyPipeline:
    def test_error_pipeline_created(self):
        conf = _read(ALLOY)
        assert 'loki.process "nginx_otlp_errors"' in conf
        assert "forward_to = [loki.process.nginx_otlp_errors.receiver]" in conf

    def test_export_errors_by_reason(self):
        conf = _read(ALLOY)
        assert EXPORT_METRIC in conf
        for reason in REASONS:
            assert f'reason = "{reason}"' in conf, reason

    def test_dropped_spans_counts_batch_size(self):
        conf = _read(ALLOY)
        assert DROPPED_METRIC in conf
        assert 'source      = "otlp_dropped_spans"' in conf
        assert 'action      = "add"' in conf

    def test_counters_without_source_use_match_all(self):
        conf = _read(ALLOY)
        for block in _alloy_blocks(conf, "metric.counter"):
            name = re.search(r'name\s*=\s*"([^"]+)"', block)
            assert name, block
            if name.group(1) not in (EXPORT_METRIC, DROPPED_METRIC):
                continue
            if EXPORT_METRIC in block:
                assert re.search(r"match_all\s*=\s*true", block), block
                assert "source" not in block


class TestAlerts:
    def test_export_error_and_dropped_rules_present(self):
        rules = _yaml_rules(ALERTS)
        assert "GrapeNginxGatewayOtlpExportErrors" in rules
        assert "GrapeNginxGatewayOtlpDroppedSpans" in rules
        assert "GrapeNginxGatewayOtlpCollectorUnreachable" in rules

    def test_exprs_consume_the_emitted_metrics(self):
        rules = _yaml_rules(ALERTS)
        assert EXPORT_METRIC in rules["GrapeNginxGatewayOtlpExportErrors"]["expr"]
        assert "by (reason)" in rules["GrapeNginxGatewayOtlpExportErrors"]["expr"]
        assert DROPPED_METRIC in rules["GrapeNginxGatewayOtlpDroppedSpans"]["expr"]
        critical = rules["GrapeNginxGatewayOtlpCollectorUnreachable"]
        assert 'reason="collector_unreachable"' in critical["expr"]
        assert critical["labels"]["severity"] == "critical"

    def test_reasons_are_documented_in_annotations(self):
        text = json.dumps(_yaml_rules(ALERTS), ensure_ascii=False)
        for reason in REASONS:
            assert reason in text, reason


class TestLokiRules:
    def test_three_reason_log_alerts(self):
        rules = _yaml_rules(LOKI_RULES)
        for name in (
            "GrapeNginxGatewayOtlpExportErrorLogs",
            "GrapeNginxGatewayOtlpBodyNotReplayableLogs",
            "GrapeNginxGatewayOtlpConnectionResetLogs",
            "GrapeNginxGatewayOtlpCollectorUnreachableLogs",
        ):
            assert name in rules, name
            assert 'job="nginx-error"' in rules[name]["expr"]
        assert "rewind" in rules["GrapeNginxGatewayOtlpBodyNotReplayableLogs"]["expr"]
        assert "Connection reset" in rules["GrapeNginxGatewayOtlpConnectionResetLogs"]["expr"]
        assert "Connection refused" in rules["GrapeNginxGatewayOtlpCollectorUnreachableLogs"]["expr"]


class TestDashboardAndDocs:
    def test_dashboard_references_metrics_and_logs(self):
        dash = json.loads(_read(DASHBOARD))
        assert dash["uid"] == "grape-nginx-otlp"
        assert dash.get("panels")
        body = json.dumps(dash, ensure_ascii=False)
        assert EXPORT_METRIC in body
        assert DROPPED_METRIC in body
        assert "nginx-error" in body
        assert "reason" in body

    def test_readme_documents_degrade_and_recovery(self):
        readme = _read(README)
        assert "Issue #6709" in readme
        assert "127.0.0.1:4318" in readme
        for reason in REASONS:
            assert reason in readme, reason
        assert "降级" in readme and "恢复" in readme
        assert "nginx -t" in readme and "回滚" in readme
        assert "1 小时" in readme or "1h" in readme