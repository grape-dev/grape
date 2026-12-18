"""Issue #7415：日志类故障告警（405 认领断链 / 1054 schema 漂移 / release guard fail-open）。

三类故障只有日志、没有指标可挂，仓内原先没有任何规则能触发它们。这里钉住四件事：

1. `deploy/loki-rules.yml` 的三条规则存在，分组/severity/for/阈值与 spec 一致；
2. 4xx-protocol 口径只认 `405|422` 且 path 限 `/api/runtime/`、`/api/tasks/`
   —— 普通客户端 4xx（400/401/403/404）不得计入；
3. `expected-loki-alertnames.txt` 登记的名字在 Loki 规则里都有出处，且
   `import-dashboards.sh --check` 真的去问 Loki ruler（缺名 / 不可达 fail-closed）
   —— Loki 规则不在 Prometheus `/api/v1/rules` 与 Grafana provisioning 的并集里；
4. `db_lock` 背景慢持有只有一处阈值真源，不因本单多出第二条规则。
"""
import http.server
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LOKI_RULES = ROOT / "deploy" / "loki-rules.yml"
README = ROOT / "deploy" / "README.md"
GRAFANA_README = ROOT / "deploy" / "grafana" / "README.md"
SCRIPT = ROOT / "deploy" / "grafana" / "import-dashboards.sh"
MANIFEST = ROOT / "deploy" / "grafana" / "alerts" / "expected-loki-alertnames.txt"
PROM_MANIFEST = ROOT / "deploy" / "grafana" / "alerts" / "expected-alertnames.txt"
SRE_JSON = ROOT / "deploy" / "grafana" / "alerts" / "alerts-grape-sre.json"

ALERTS = {
    "GrapeRuntimeClaim4xxHigh": "grape-gateway",
    "GrapeDbSchemaDrift1054Logs": "grape-lifecycle",
    "GrapeReleaseGuardFailOpenLogs": "grape-lifecycle",
}


def _loki_groups():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(LOKI_RULES.read_text(encoding="utf-8"))
    return {g["name"]: g.get("rules", []) for g in doc.get("groups", [])}


def _loki_rule(name):
    for rules in _loki_groups().values():
        for rule in rules:
            if rule.get("alert") == name:
                return rule
    pytest.fail(f"deploy/loki-rules.yml 缺少规则 {name}")


def _group_of(name):
    for group, rules in _loki_groups().items():
        if any(r.get("alert") == name for r in rules):
            return group
    pytest.fail(f"deploy/loki-rules.yml 缺少规则 {name}")


def _manifest_names(path):
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


# ---------------------------------------------------------------------------
# 规则契约
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(ALERTS))
def test_three_log_alerts_live_in_expected_group(name):
    rule = _loki_rule(name)
    assert _group_of(name) == ALERTS[name]
    assert rule["for"], "缺 for：日志规则无持续时长会立刻 firing"
    assert rule["labels"]["severity"] in {"warning", "critical"}
    assert rule["labels"]["severity"] == (
        "critical" if name == "GrapeRuntimeClaim4xxHigh" else "warning"
    )


def test_claim_rule_matches_only_protocol_4xx_on_claim_paths():
    """普通客户端 4xx 不得计入：status 选择子只有 405/422，path 只覆盖两个入口前缀。"""
    expr = _loki_rule("GrapeRuntimeClaim4xxHigh")["expr"]
    assert 'job="nginx-access"' in expr, "口径应是 nginx access.log（app 指标结构性看不到 4xx）"

    status = re.search(r'status=~"([^"]*)"', expr)
    assert status, "缺少 status 标签选择子（行过滤会把 bytes=405 / UA 里的 405 算进来）"
    assert set(status.group(1).split("|")) == {"405", "422"}

    path = re.search(r'path=~"([^"]*)"', expr)
    assert path, "缺少 path 标签选择子（认领断链只在 /api/runtime/、/api/tasks/）"
    assert set(path.group(1).split("|")) == {"/api/runtime/.*", "/api/tasks/.*"}

    for ordinary in ("400", "401", "403", "404"):
        assert ordinary not in status.group(1).split("|")


def test_claim_rule_threshold_and_hold():
    rule = _loki_rule("GrapeRuntimeClaim4xxHigh")
    assert "> 60" in rule["expr"] and "[10m]" in rule["expr"]
    assert rule["for"] == "10m"


def test_schema_drift_rule_aggregates_per_host():
    """30+ 实例重复记录同一漂移：`sum(...)` 会把实例数当倍数稀释阈值。"""
    rule = _loki_rule("GrapeDbSchemaDrift1054Logs")
    expr = rule["expr"]
    assert expr.strip().startswith("sum by (host)"), expr
    assert '|= "Unknown column"' in expr and '|= "1054"' in expr
    assert 'job=~"grape-.*"' in expr
    assert "> 20" in expr and "[10m]" in expr
    assert rule["for"] == "10m"


def test_release_guard_rule_matches_real_log_line_with_short_window():
    """窗口 10m：修复后最多 10m 自动恢复，不因窗口残留反复 firing。"""
    rule = _loki_rule("GrapeReleaseGuardFailOpenLogs")
    expr = rule["expr"]
    assert '|= "release guard: task issue lookup fail-open"' in expr
    assert "[10m]" in expr and "> 0" in expr
    assert "30m" not in expr
    assert rule["for"] == "5m"


# ---------------------------------------------------------------------------
# 必载清单 + 自检脚本
# ---------------------------------------------------------------------------

def test_loki_manifest_lists_exactly_the_new_rules():
    names = _manifest_names(MANIFEST)
    assert set(names) == set(ALERTS), f"清单与规则不一致：{names}"
    assert len(names) == len(set(names)), "清单出现重复名字"
    text = MANIFEST.read_text(encoding="utf-8")
    assert "import-dashboards.sh" in text and "--check" in text, (
        "清单必须写明消费方式，否则维护者不知道改它会影响自检"
    )


def test_loki_manifest_names_all_have_origin():
    """指向规则文件里不存在的名字 = 自检永远红（告警疲劳）。"""
    declared = {r.get("alert") for rules in _loki_groups().values() for r in rules}
    dangling = [n for n in _manifest_names(MANIFEST) if n not in declared]
    assert not dangling, f"清单名字在 loki-rules.yml 找不到出处：{dangling}"


def test_script_queries_loki_ruler_separately_from_prometheus_and_grafana():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "expected-loki-alertnames.txt" in text, "自检未接入 Loki 清单"
    assert "/prometheus/api/v1/rules" in text, "自检未查询 Loki ruler"
    assert 'LOKI_URL="${LOKI_URL:-http://127.0.0.1:3100}"' in text
    assert "X-Scope-OrgID" in text, "多租户 ruler 需要 LOKI_ORG_ID → X-Scope-OrgID"


def test_db_lock_slow_hold_has_single_threshold_source():
    """同现象同阈值两处 = 重复告警，阈值只准改一处。"""
    db_lock_rules = [
        r["alert"]
        for rules in _loki_groups().values()
        for r in rules
        if "db_lock" in (r.get("expr") or "")
    ]
    assert db_lock_rules == ["GrapeDbLockBackgroundSlowHoldLogs"]

    readme = README.read_text(encoding="utf-8")
    assert "唯一真源" in readme and "GrapeDbLockBackgroundSlowHoldLogs" in readme


def test_readme_documents_silence_expiry_for_claim_rule():
    """405 上线即长期 firing：静音必须带到期条件，否则等于永久静音。"""
    readme = README.read_text(encoding="utf-8")
    assert "GrapeRuntimeClaim4xxHigh" in readme
    assert "silence" in readme and "到期条件" in readme
    assert "#7000" in readme and "#6624" in readme


def _section(text, start, end):
    i = text.index(start)
    return text[i: text.index(end, i)]


def test_readme_ruler_provisioning_matches_local_storage_layout(tmp_path):
    """local storage 的 ruler 只扫 <directory>/<tenant>/，且 Loki 没有
    /prometheus/api/v1/rules/reload 端点——按字面执行必须能加载。"""
    yaml = pytest.importorskip("yaml")
    deploy = _section(
        README.read_text(encoding="utf-8"),
        "## 日志类故障告警", "## 网关发布窗口",
    )
    assert "/prometheus/api/v1/rules/reload" not in deploy, (
        "Loki ruler 无此端点（curl 必 404），文档不得教人调用"
    )
    assert "<tenant>/grape.yml" in deploy, (
        "local storage 缺 tenant 子目录不会被扫描，根目录 grape.yml 不加载"
    )

    # 按 README「方式一」原样执行：/loki/api/v1/rules/{ns} 只收单个规则组
    # {name, interval, rules} 且 Content-Type: application/yaml，整份 loki-rules.yml
    # 顶层是 groups: 列表，直接 POST 会被 ruler 拒收（规则不加载）。
    snippet = next(
        (b for b in re.findall(r"```bash\n(.*?)```", deploy, flags=re.S)
         if "/loki/api/v1/rules" in b),
        None,
    )
    assert snippet, "README 缺少 ruler API 下发示例"

    received = []

    class _Ruler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
            length = int(self.headers.get("Content-Length", 0))
            received.append({
                "path": self.path,
                "content_type": self.headers.get("Content-Type", ""),
                "org": self.headers.get("X-Scope-OrgID", ""),
                "body": self.rfile.read(length),
            })
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, fmt, *args):  # noqa: A002 - 与基类签名一致
            pass

    srv, port = _serve(_Ruler)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # 文档示例用 python3；包装当前解释器以保留 venv（yaml）环境
    wrapper = bin_dir / "python3"
    wrapper.write_text(f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        "LOKI_URL": f"http://127.0.0.1:{port}",
        "LOKI_ORG_ID": "grape-test",
    })
    try:
        proc = subprocess.run(
            ["bash", "-e", "-c", snippet], capture_output=True, text=True,
            env=env, timeout=60,
        )
    finally:
        srv.shutdown()
        srv.server_close()
    assert proc.returncode == 0, f"README 下发示例执行失败：\n{proc.stdout}\n{proc.stderr}"

    groups = {g["name"]: g for g in yaml.safe_load(
        LOKI_RULES.read_text(encoding="utf-8"))["groups"]}
    assert len(received) == len(groups), (
        f"应按组拆分逐个 POST（{len(groups)} 个组），实际发出 {len(received)} 个请求"
    )
    posted = []
    for req in received:
        assert req["path"] == "/loki/api/v1/rules/grape", req["path"]
        assert req["content_type"].startswith("application/yaml"), req["content_type"]
        assert req["org"] == "grape-test", req["org"]
        body = yaml.safe_load(req["body"])
        assert isinstance(body, dict) and "groups" not in body, (
            "请求体顶层必须是单个规则组 {name, rules}，不能是整份文件的 groups: 列表"
        )
        assert "name" in body and "rules" in body, body.keys()
        assert body["name"] in groups, body["name"]
        assert [r["alert"] for r in body["rules"]] == [
            r["alert"] for r in groups[body["name"]]["rules"]
        ]
        posted.append(body["name"])
    assert set(posted) == set(groups)


def test_loki_rules_header_comment_names_real_storage_keys():
    header = LOKI_RULES.read_text(encoding="utf-8").split("groups:", 1)[0]
    assert "directory:" in header, "规则存储目录键是 storage.local.directory"
    assert "rule_path: /loki/rules" not in header, (
        "rule_path 是 ruler 临时目录，放在 storage.local 下会误导拷贝路径"
    )
    assert "<tenant>" in header, "local storage 按 <directory>/<tenant>/ 扫描"


def test_check_docs_cover_loki_ruler_env():
    """--check 对 Loki ruler 硬依赖（不可达即非 0），文档示例必须带 LOKI_URL。"""
    text = GRAFANA_README.read_text(encoding="utf-8")
    assert "LOKI_URL" in text and "LOKI_ORG_ID" in text
    assert "expected-loki-alertnames.txt" in text
    section = _section(
        README.read_text(encoding="utf-8"),
        "## 生产启用 alerts.yml", "## 日志类故障告警",
    )
    assert "LOKI_URL" in section, "#6686 自检示例缺 Loki 地址即必红"


# ---------------------------------------------------------------------------
# 端到端：桩 Grafana + 桩 Prometheus + 桩 Loki ruler 驱动 --check
# ---------------------------------------------------------------------------

def _serve(handler_cls):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = _Server(("127.0.0.1", port), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def _handler(prom_names, grafana_titles, loki_names):
    class _FakeAPI(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
            path = self.path.split("?")[0]
            if path == "/api/v1/rules":
                payload = {"status": "success", "data": {"groups": [
                    {"name": "grape-business", "rules": [
                        {"type": "alert", "name": n, "state": "inactive"} for n in prom_names
                    ]},
                ]}}
            elif path == "/prometheus/api/v1/rules":
                payload = {"status": "success", "data": {"groups": [
                    {"name": "grape-gateway", "rules": [
                        {"name": n, "state": "inactive"} for n in loki_names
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
                payload = [{"folderUID": "", "title": t, "uid": f"ru-{i}"}
                           for i, t in enumerate(grafana_titles)]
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

        def log_message(self, fmt, *args):  # noqa: A002 - 与基类签名一致
            pass

    return _FakeAPI


def _run_check(grafana_port, prom_port, loki_port, timeout=60):
    env = dict(os.environ)
    env.update({
        "GRAFANA_URL": f"http://127.0.0.1:{grafana_port}",
        "GRAFANA_AUTH": "admin:admin",
        "PROM_URL": f"http://127.0.0.1:{prom_port}",
        "LOKI_URL": f"http://127.0.0.1:{loki_port}",
    })
    return subprocess.run(
        ["bash", str(SCRIPT), "--check"], capture_output=True, text=True,
        env=env, timeout=timeout,
    )


def _prom_side_names():
    return _manifest_names(PROM_MANIFEST)


def _grafana_side_titles():
    return [r["title"] for r in json.loads(SRE_JSON.read_text(encoding="utf-8"))["rules"]]


def test_check_passes_when_loki_rules_are_loaded():
    names = _manifest_names(MANIFEST)
    grafana, gport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), names))
    prom, pport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), names))
    loki, lport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), names))
    try:
        proc = _run_check(gport, pport, lport)
    finally:
        for srv in (grafana, prom, loki):
            srv.shutdown()
            srv.server_close()
    assert proc.returncode == 0, f"三名可见仍非 0 退出：\n{proc.stdout}\n{proc.stderr}"
    assert "Loki 清单自检 OK" in proc.stdout


def test_check_fails_and_names_the_missing_loki_rule():
    names = _manifest_names(MANIFEST)
    missing = "GrapeReleaseGuardFailOpenLogs"
    loaded = [n for n in names if n != missing]
    grafana, gport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), loaded))
    prom, pport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), loaded))
    loki, lport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), loaded))
    try:
        proc = _run_check(gport, pport, lport)
    finally:
        for srv in (grafana, prom, loki):
            srv.shutdown()
            srv.server_close()
    assert proc.returncode != 0, f"ruler 缺 {missing} 仍以 0 退出：\n{proc.stdout}"
    assert missing in proc.stdout, "缺失项未逐条打印"


def test_check_fails_closed_when_loki_ruler_unreachable():
    """不可达 = 无法证明已加载，必须非 0（与 Prometheus 不可达同一口径）。"""
    names = _manifest_names(MANIFEST)
    grafana, gport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), names))
    prom, pport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), names))
    loki, lport = _serve(_handler(_prom_side_names(), _grafana_side_titles(), names))
    loki.shutdown()
    loki.server_close()
    try:
        proc = _run_check(gport, pport, lport)
    finally:
        for srv in (grafana, prom):
            srv.shutdown()
            srv.server_close()
    assert proc.returncode != 0, (
        f"Loki ruler 不可达仍以 0 退出（无法证明清单完整）：\n{proc.stdout}"
    )
    assert "不可达" in proc.stderr