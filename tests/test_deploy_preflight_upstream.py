from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_preflight.py"

sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("deploy_preflight", SCRIPT)
assert _spec is not None and _spec.loader is not None
dp = importlib.util.module_from_spec(_spec)
sys.modules["deploy_preflight"] = dp
_spec.loader.exec_module(dp)

from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL

LEDGER_DDL = (
    "CREATE TABLE IF NOT EXISTS grape_t_schema_migrations ("
    " version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT,"
    " duration_ms INTEGER, checksum TEXT)"
)

CORRECT_CONF = """
upstream grape_mgmt { server 127.0.0.1:38081; }
upstream grape_event { server 127.0.0.1:38082; }
upstream grape_worker { server 127.0.0.1:38083; }
upstream grape_insight { server 127.0.0.1:38084; }

server {
    listen 38080;
    location = /openapi.json { proxy_pass http://grape_mgmt; }
    location /api/runtime/ { proxy_pass http://grape_worker; }
    location /api/runtime/install { proxy_pass http://grape_worker; }
    location /api/tasks/ { proxy_pass http://grape_worker; }
    location /api/runs/ { proxy_pass http://grape_worker; }
    location ~ ^/api/chat/(send|submit)$ { proxy_pass http://grape_worker; }
    location /webhook/ { proxy_pass http://grape_event; }
    location = /api/pipeline/handoff { proxy_pass http://grape_event; }
    location /api/a2a { proxy_pass http://grape_event; }
    location /api/dashboard/ { proxy_pass http://grape_insight; }
    location /api/obs/ { proxy_pass http://grape_insight; }
    location /api/search/ { proxy_pass http://grape_insight; }
    location /api/latency/ { proxy_pass http://grape_insight; }
    location / { proxy_pass http://grape_mgmt; }
}
"""


def _seed_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(PLATFORM_OBJECT_DDL)
    conn.execute("CREATE TABLE IF NOT EXISTS grape_t_repo_credentials ("
                 " id TEXT, repo_key TEXT, cred_type TEXT, value TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT, value TEXT)")
    conn.execute(LEDGER_DDL)
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at, duration_ms, checksum)"
        " VALUES ('202611170030','create-platform-object-tables','safe','2026-11-16 18:47:01',2,'')")
    conn.commit()
    conn.close()
    return path


def _run_cli(path: Path, flag: str, conf_path: Path, *, json_out: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("GRAPE_PROCESS_ROLE", "DEVOPS_DB_NAME", "GRAPE_NGINX_CONF")
           and not k.startswith("GRAPE_DSN_") and k != "GRAPE_DOMAIN_LIB"}
    env["GRAPE_PROCESS_ROLE"] = "mgmt"
    env["DEVOPS_DB_BACKEND"] = "sqlite"
    cmd = [sys.executable, str(SCRIPT), "--db-path", str(path), flag, str(conf_path),
           "--warn-only"]
    if json_out:
        cmd.append("--json")
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)


def _upstream_check(stdout: str) -> dict:
    data = json.loads(stdout)
    checks = [c for c in data["checks"] if c["check"] == "nginx_upstream_role"]
    assert len(checks) == 1, data
    return checks[0]


def test_runtime_upstream_on_worker_port_passes():
    c = dp.check_upstream_role(CORRECT_CONF)
    assert c.ok, c.detail
    assert "38083" in c.detail
    assert "缺 location" not in c.detail


def test_runtime_upstream_8181_residue_fails():
    conf = """
    upstream grape_worker { server 127.0.0.1:8181; }
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert not c.ok
    assert "8181" in c.detail
    assert "38083" in c.detail
    assert "/api/runtime" in c.detail


def test_business_port_8181_elsewhere_still_passes():
    conf = """
    upstream grape_worker { server 127.0.0.1:38083; }
    upstream grape_business { server 127.0.0.1:8181; }
    server {
        location /api/runtime/ { proxy_pass http://grape_worker; }
        location = /api/health { proxy_pass http://grape_business; }
        location / { proxy_pass http://grape_business; }
    }
    """
    c = dp.check_upstream_role(conf)
    assert c.ok, c.detail


def test_unresolvable_upstream_fails():
    conf = """
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert not c.ok
    assert "无法解析" in c.detail
    assert "grape_worker" in c.detail


def test_no_config_is_skip_not_fail():
    c = dp.check_upstream_role("")
    assert c.ok
    assert "skip" in c.detail


def test_ports_override_supports_legacy_8083():
    conf = """
    upstream grape_worker { server 127.0.0.1:8083; }
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    assert not dp.check_upstream_role(conf).ok
    ports = dp.parse_ports("worker=8083")
    c = dp.check_upstream_role(conf, ports=ports)
    assert c.ok, c.detail
    assert "8083" in c.detail


def test_nginx_conf_and_nginx_dump_are_equivalent(tmp_path):
    db = _seed_db(tmp_path / "ok.db")
    conf = tmp_path / "grape.conf"
    conf.write_text(CORRECT_CONF, encoding="utf-8")
    dump = tmp_path / "nginx-T.txt"
    dump.write_text(
        "# configuration file /etc/nginx/conf.d/grape.conf:\n"
        + CORRECT_CONF
        + "\n# configuration file /etc/nginx/nginx.conf:\n"
        "nginx: configuration file /etc/nginx/nginx.conf test is successful\n",
        encoding="utf-8",
    )

    r_conf = _run_cli(db, "--nginx-conf", conf)
    r_dump = _run_cli(db, "--nginx-dump", dump)
    assert r_conf.returncode == 0, r_conf.stdout + r_conf.stderr
    assert r_dump.returncode == 0, r_dump.stdout + r_dump.stderr
    c_conf = _upstream_check(r_conf.stdout)
    c_dump = _upstream_check(r_dump.stdout)
    assert c_conf["ok"] is True and c_dump["ok"] is True
    assert (c_conf["detail"].replace(f"conf:{conf}", "<src>")
            == c_dump["detail"].replace(f"dump:{dump}", "<src>"))


def test_repo_gateway_configs_are_aligned_with_fact_source():
    for name in (
        "nginx-grape-cluster.conf",
        "nginx-grape-four-process.conf",
        "nginx-grape-compose.conf",
    ):
        text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
        c = dp.check_upstream_role(text)
        assert c.ok, f"{name}: {c.detail}"

    compose = (ROOT / "deploy" / "nginx-grape-compose.conf").read_text(encoding="utf-8")
    c = dp.check_upstream_role(compose)
    assert "worker" in c.detail
    assert dp.check_upstream_role(compose, ports={"worker": 9999}).ok


def test_deprecated_three_process_conf_passes_only_with_legacy_ports():
    text = (ROOT / "deploy" / "nginx-grape.conf").read_text(encoding="utf-8")
    assert not dp.check_upstream_role(text).ok
    c = dp.check_upstream_role(
        text, ports=dp.parse_ports("mgmt=38080,event=38081,worker=38082,insight=38083"))
    assert c.ok, c.detail


def test_auto_detection_scans_all_conf_d_files(monkeypatch, tmp_path):
    gzip_conf = tmp_path / "grape-gzip.conf"
    gzip_conf.write_text("gzip_vary on;\ngzip_types application/json;\n", encoding="utf-8")
    gateway = tmp_path / "grape.conf"
    gateway.write_text(
        "upstream grape_worker { server 127.0.0.1:8181; }\n"
        "server { location /api/runtime/ { proxy_pass http://grape_worker; } }\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        dp.glob, "glob", lambda pattern: [str(gzip_conf), str(gateway)])

    sources = dp.load_nginx_sources()
    assert [s.label for s in sources] == [f"conf:{gzip_conf}", f"conf:{gateway}"]
    assert [s.gateway for s in sources] == [False, True]

    text, label = dp.load_nginx_text()
    assert "8181" in (text or "")
    assert "grape-gzip.conf" in label and "grape.conf" in label

    c = dp.check_upstream_role_sources(sources)
    assert not c.ok
    assert str(gateway) in c.detail
    assert "8181" in c.detail and "38083" in c.detail
    assert "grape-gzip.conf" in c.detail


def test_gateway_file_without_runtime_location_warns_not_silent_pass():
    conf = "server { location / { proxy_pass http://127.0.0.1:38080; } }"
    c = dp.check_upstream_role(conf, source="conf:/etc/nginx/conf.d/grape.conf")
    assert c.ok
    assert "未发现 /api/runtime*" in c.detail
    assert "grape.conf" in c.detail


def test_runtime_location_without_proxy_pass_warns_not_silent_pass():
    conf = """
    upstream grape_worker { server 127.0.0.1:38083; }
    server { location /api/runtime/ { return 404; } }
    """
    c = dp.check_upstream_role(conf, source="conf:/etc/nginx/conf.d/grape.conf")
    assert c.ok
    assert "WARN" in c.detail
    assert "无 proxy_pass" in c.detail
    assert "grape.conf" in c.detail


def test_runtime_upstream_unix_socket_warns_not_silent_pass():
    conf = """
    upstream grape_worker { server unix:/run/grape-worker.sock; }
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert c.ok
    assert "WARN" in c.detail
    assert "无可解析 server" in c.detail


def test_runtime_upstream_server_without_port_warns_not_silent_pass():
    conf = """
    upstream grape_worker { server 127.0.0.1 max_fails=3; }
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert c.ok
    assert "WARN" in c.detail
    assert "无可解析 server" in c.detail


def test_parse_ports_rejects_invalid_values():
    for spec in ("worker=abc", "bogus=1", "worker=70000"):
        with pytest.raises(ValueError):
            dp.parse_ports(spec)


def test_cli_invalid_ports_exits_2():
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--ports", "worker=abc"],
        capture_output=True, text=True, timeout=60)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "端口非整数" in r.stderr or "端口非整数" in r.stdout


def test_static_systemd_units_align_with_port_fact_source():
    expected = {
        "grape-server.service": "mgmt",
        "grape-event-server.service": "event",
        "grape-worker-server.service": "worker",
        "grape-insight-server.service": "insight",
    }
    for name, role in expected.items():
        text = (ROOT / "deploy" / "systemd" / name).read_text(encoding="utf-8")
        fact = str(dp.UPSTREAM_ROLE_PORT[role])
        for line in text.splitlines():
            if "GRAPE_PORT=" in line or "GRAPE_WORKER_PORT=" in line or "--port " in line:
                used = set(re.findall(r"380\d{2}", line))
                assert used == {fact}, f"{name}: {line!r} 端口 {used} != 事实源 {fact}"


def test_readme_worker_port_table_matches_fact_source():
    worker_port = str(dp.UPSTREAM_ROLE_PORT["worker"])
    text = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    table = text[text.index("### 拓扑与 worker 端口对应关系"):]
    four_proc_row = next(line for line in table.splitlines()
                         if "nginx-grape-four-process.conf" in line and "|" in line)
    assert worker_port in four_proc_row, four_proc_row
    assert "38082" not in four_proc_row, four_proc_row
    ss_line = next(line for line in table.splitlines() if "ss -ltnp" in line)
    assert worker_port in ss_line, ss_line


def test_deprecated_three_process_conf_emits_no_presence_warnings():
    text = (ROOT / "deploy" / "nginx-grape.conf").read_text(encoding="utf-8")
    c = dp.check_upstream_role(
        text, ports=dp.parse_ports("mgmt=38080,event=38081,worker=38082,insight=38083"))
    assert c.ok, c.detail
    assert "缺 location" not in c.detail


def test_deprecated_marker_only_counts_in_file_header():
    four_process_with_mention = """
upstream grape_mgmt { server 127.0.0.1:38081; }
upstream grape_event { server 127.0.0.1:38082; }
upstream grape_worker { server 127.0.0.1:38083; }
upstream grape_insight { server 127.0.0.1:38084; }

server {
    listen 38080;
    # 本模板取代了 [DEPRECATED] 三进程 38080-38082 布局，故不再按旧端口校验
    location /api/runtime/ { proxy_pass http://grape_worker; }
    location / { proxy_pass http://grape_mgmt; }
}
"""
    assert not dp._is_deprecated_three_process(four_process_with_mention), (
        "正文（server/location 体内）注释提到废弃布局不算文件头声明"
    )
    c = dp.check_upstream_role(four_process_with_mention)
    assert c.ok, c.detail
    assert "缺 location /api/runs" in c.detail, (
        "四进程模板漏映射 /api/runs/ 必须仍被点名（在场性门禁不得被正文注释静默关掉）"
    )

    real_deprecated = (ROOT / "deploy" / "nginx-grape.conf").read_text(encoding="utf-8")
    assert dp._is_deprecated_three_process(real_deprecated), (
        "真废弃模板（文件头 [DEPRECATED] 三进程）必须仍被识别"
    )
