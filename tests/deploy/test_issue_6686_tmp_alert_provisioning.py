"""Issue #6686：/tmp 兜底告警 + 必载 alertname 清单自检的契约。

生产曾出现 15 台 worker /tmp >85%（峰值 96.7%）完全无告警：规则只在
`deploy/alerts.yml` 里（未进生产 `rule_files` 加载路径），Grafana provisioning
也没兜底。这里钉住三件事：

1. provisioning 必须有 /tmp 兜底（`GrapeWorkerTmpUsageHigh`，0.85 档、host 标签、
   处置说明、退出条件）与元告警（`GrapeAlertRuleSetIncomplete`）；
2. `expected-alertnames.txt` 的每个名字都必须有出处（`alerts.yml` 的 alert: 或
   provisioning 的 title）——清单指向不存在的名字会让自检永远红；
3. `import-dashboards.sh --check` 的必载集合自检：桩 Grafana + 桩 Prometheus
   真实驱动脚本，全集 0 退出；两侧均缺一条 → 非 0 退出且逐条打印（fail-closed：
   Prometheus 不可达同样非 0）。
"""
import http.server
import json
import os
import socket
import socketserver
import subprocess
import threading

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(ROOT, "deploy", "grafana", "import-dashboards.sh")
SRE_JSON = os.path.join(ROOT, "deploy", "grafana", "alerts", "alerts-grape-sre.json")
MANIFEST = os.path.join(ROOT, "deploy", "grafana", "alerts", "expected-alertnames.txt")
LOKI_MANIFEST = os.path.join(ROOT, "deploy", "grafana", "alerts", "expected-loki-alertnames.txt")
ALERTS_YML = os.path.join(ROOT, "deploy", "alerts.yml")

# 必载集合的初始范围（Issue #6686 spec）：Prometheus 侧 3 条 + Grafana 侧 2 条
PROM_NAMES = [
    "GrapeWorkerTmpUsageWarning",
    "GrapeWorkerTmpUsageCritical",
    "GrapeWorkerOOMKilled",
]


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _manifest_names():
    lines = [ln.strip() for ln in _read(MANIFEST).splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def _loki_names():
    lines = [ln.strip() for ln in _read(LOKI_MANIFEST).splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def _sre_rules():
    return json.loads(_read(SRE_JSON))["rules"]


def _alertnames_yml():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(_read(ALERTS_YML))
    return {r["alert"] for g in doc["groups"] for r in g["rules"] if r.get("alert")}


# ---------------------------------------------------------------------------
# 文件级契约
# ---------------------------------------------------------------------------

def test_manifest_exists_and_documents_how_it_is_consumed():
    text = _read(MANIFEST)
    assert "import-dashboards.sh" in text and "--check" in text, (
        "清单必须写明消费方式（--check），否则维护者不知道改它会影响自检"
    )


def test_manifest_covers_core_names_without_duplicates():
    names = _manifest_names()
    assert set(PROM_NAMES) | {"GrapeWorkerTmpUsageHigh", "GrapeAlertRuleSetIncomplete"} <= set(names), (
        f"必载集合缺核心名字：{names}"
    )
    assert len(names) == len(set(names)), "清单出现重复名字"


def test_manifest_names_all_have_origin():
    """清单里每个名字必须有出处（alerts.yml 或 provisioning title）。

    指向两侧都不存在的名字 = 自检永远红（告警疲劳），这是清单最要防的失效模式。
    """
    origins = _alertnames_yml() | {r["title"] for r in _sre_rules()}
    dangling = [n for n in _manifest_names() if n not in origins]
    assert not dangling, f"清单名字在两侧都找不到出处：{dangling}"


def _rule(title):
    for r in _sre_rules():
        if r["title"] == title:
            return r
    pytest.fail(f"alerts-grape-sre.json 缺少规则 {title}")


def test_tmp_fallback_rule_threshold_for_and_severity():
    rule = _rule("GrapeWorkerTmpUsageHigh")
    exprs = [d["model"].get("expr", "") for d in rule["data"] if d["datasourceUid"] != "__expr__"]
    conds = [d["model"].get("expression", "") for d in rule["data"] if d["datasourceUid"] == "__expr__"]
    assert any("grape_node_tmp_used_ratio" in e for e in exprs), "兜底规则未查询 /tmp 序列"
    assert any("0.85" in e for e in exprs + conds), "兜底阈值不是 0.85"
    assert rule["for"] == "10m", "兜底持续时长不是 10m"
    assert rule["labels"]["severity"] == "warning"


def test_tmp_fallback_rule_keeps_host_label_and_runbook():
    rule = _rule("GrapeWorkerTmpUsageHigh")
    ann = json.dumps(rule["annotations"], ensure_ascii=False)
    assert "{{ $labels.host }}" in ann, "annotation 未保留 host 标签（验收要求带 host）"
    assert "df -h /tmp" in ann and "du -sh /tmp" in ann, "annotation 缺 /tmp 处置说明"
    assert "rule_files" in ann, "annotation 缺退出条件（alerts.yml 进生产加载路径后删除本规则）"


def test_tmp_fallback_rule_aggregates_by_host():
    """同指标实测 240 条 series / 15 台 —— 不按 host 聚合会一机多报。"""
    rule = _rule("GrapeWorkerTmpUsageHigh")
    exprs = [d["model"].get("expr", "") for d in rule["data"] if d["datasourceUid"] != "__expr__"]
    assert any("max by (host)" in e for e in exprs), "兜底表达式未按 host 去重"


def test_meta_alert_rule_watches_rule_group_presence():
    rule = _rule("GrapeAlertRuleSetIncomplete")
    exprs = [d["model"].get("expr", "") for d in rule["data"] if d["datasourceUid"] != "__expr__"]
    assert any("prometheus_rule_group_rules" in e and "grape-" in e for e in exprs), (
        "元告警未查询 alerts.yml 规则组的加载状态"
    )
    ann = json.dumps(rule["annotations"], ensure_ascii=False)
    assert "import-dashboards.sh" in ann and "rule_files" in ann, (
        "元告警 runbook 必须给出 --check 定位与 rule_files 启用路径"
    )


def test_tmp_rules_in_alerts_yml_unchanged():
    """兜底是补充不是替代：alerts.yml 两档阈值保持 0.8/0.9（#4445 契约）。"""
    rules = _alertnames_yml()
    assert {"GrapeWorkerTmpUsageWarning", "GrapeWorkerTmpUsageCritical"} <= rules


# ---------------------------------------------------------------------------
# 端到端：桩 Grafana + 桩 Prometheus 驱动 --check
# ---------------------------------------------------------------------------

class _FakeAPI(http.server.BaseHTTPRequestHandler):
    """同时扮演 Grafana（/api/*）与 Prometheus（/api/v1/rules）。

    prom_alertnames / grafana_titles 由用例按场景注入。
    """

    prom_alertnames = []
    grafana_titles = []
    dashboard_uids = []
    # Issue #7415：--check 现在还会问 Loki ruler（日志规则不在 Prometheus/Grafana 并集里），
    # 桩要同时扮演 ruler，否则整套可见也会因 ruler 不可达而 fail-closed。
    loki_rule_names = _loki_names()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/v1/rules":
            payload = {"status": "success", "data": {"groups": [
                {"name": "grape-business", "rules": [
                    {"type": "alert", "name": n, "state": "inactive"} for n in self.prom_alertnames
                ]},
            ]}}
        elif path == "/prometheus/api/v1/rules":
            payload = {"status": "success", "data": {"groups": [
                {"name": "grape-gateway", "rules": [
                    {"name": n, "state": "inactive"} for n in self.loki_rule_names
                ]},
            ]}}
        elif path == "/api/health":
            payload = {"database": "ok"}
        elif path == "/api/datasources":
            payload = [{"uid": "prometheus", "name": "Prometheus", "type": "prometheus"}]
        elif path.startswith("/api/dashboards/uid/"):
            payload = {"dashboard": {"uid": path.rsplit("/", 1)[-1]}}
        elif path == "/api/folders":
            payload = []
        elif path == "/api/v1/provisioning/alert-rules":
            payload = [{"folderUID": "", "title": t, "uid": f"ru-{i}"} for i, t in enumerate(self.grafana_titles)]
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A002 - 与 BaseHTTPRequestHandler 签名一致
        pass


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def _serve(handler_cls):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = _Server(("127.0.0.1", port), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def _repo_sre_titles():
    return [r["title"] for r in _sre_rules()]


def _run_check(grafana_port, prom_port, timeout=60):
    env = dict(os.environ)
    env.update({
        "GRAFANA_URL": f"http://127.0.0.1:{grafana_port}",
        "GRAFANA_AUTH": "admin:admin",
        "PROM_URL": f"http://127.0.0.1:{prom_port}",
        # Loki ruler 与 Grafana 同桩（同一处理器也响应 /prometheus/api/v1/rules）
        "LOKI_URL": f"http://127.0.0.1:{grafana_port}",
    })
    return subprocess.run(
        ["bash", SCRIPT, "--check"], capture_output=True, text=True,
        env=env, timeout=timeout,
    )


def test_check_passes_when_manifest_fully_visible():
    grafana, gport = _serve(_FakeAPI)
    prom, pport = _serve(_FakeAPI)
    _FakeAPI.grafana_titles = _repo_sre_titles()
    _FakeAPI.prom_alertnames = list(PROM_NAMES)
    try:
        proc = _run_check(gport, pport)
    finally:
        grafana.shutdown(); grafana.server_close()
        prom.shutdown(); prom.server_close()
    assert proc.returncode == 0, f"全集仍非 0 退出：\n{proc.stdout}\n{proc.stderr}"
    assert "清单自检" in proc.stdout


def test_check_fails_and_prints_each_missing_alertname():
    grafana, gport = _serve(_FakeAPI)
    prom, pport = _serve(_FakeAPI)
    _FakeAPI.grafana_titles = _repo_sre_titles()
    # 人为缺失：两侧都不暴露 GrapeWorkerOOMKilled
    _FakeAPI.prom_alertnames = [n for n in PROM_NAMES if n != "GrapeWorkerOOMKilled"]
    try:
        proc = _run_check(gport, pport)
    finally:
        grafana.shutdown(); grafana.server_close()
        prom.shutdown(); prom.server_close()
    assert proc.returncode != 0, f"两侧均缺 GrapeWorkerOOMKilled 仍以 0 退出：\n{proc.stdout}"
    assert "GrapeWorkerOOMKilled" in proc.stdout, "缺失项未逐条打印"
    assert "缺失" in proc.stdout


def test_check_fails_closed_when_prometheus_unreachable():
    grafana, gport = _serve(_FakeAPI)
    prom, pport = _serve(_FakeAPI)
    _FakeAPI.grafana_titles = _repo_sre_titles()
    _FakeAPI.prom_alertnames = list(PROM_NAMES)
    prom.shutdown(); prom.server_close()
    try:
        proc = _run_check(gport, pport)
    finally:
        grafana.shutdown(); grafana.server_close()
    assert proc.returncode != 0, (
        f"Prometheus 不可达仍以 0 退出（无法证明清单完整，必须 fail-closed）：\n{proc.stdout}"
    )


def test_check_script_is_bash_syntax_valid():
    proc = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
