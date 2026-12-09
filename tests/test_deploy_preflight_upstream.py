"""Issue #3764：部署预检的 nginx 上游端口归属断言。

背景：master-001 网关把 ``/api/runtime*`` 残留转发到业务 API 端口 127.0.0.1:8181，
1 小时 3,326 次请求仅 173 次成功（claim 405 / install 502）。本用例锁定
``deploy_preflight.check_upstream_role``：``/api/runtime*`` 上游必须是 worker
端口（基线 38083），错配必失败；无配置探测时 skip；``--nginx-conf`` 与
``--nginx-dump`` 两路输入等价。
"""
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

from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL  # noqa: E402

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
    """基线配置：/api/runtime* → worker(38083) 必须通过，且必备 location 无缺失。"""
    c = dp.check_upstream_role(CORRECT_CONF)
    assert c.ok, c.detail
    assert "38083" in c.detail
    assert "缺 location" not in c.detail  # 完整基线不该触发在场性 warn（O1 负控）


def test_runtime_upstream_8181_residue_fails():
    """复刻 001 残留：/api/runtime* 指到业务 API 端口 8181 → 失败且可定位。"""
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
    """业务 API 端口 8181 用在别的 location 不算错，只要 /api/runtime 正确。"""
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
    """upstream 未定义/无法解析必须失败并提示，不能静默放过。"""
    conf = """
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert not c.ok
    assert "无法解析" in c.detail
    assert "grape_worker" in c.detail


def test_no_config_is_skip_not_fail():
    """探测不到配置 → skip（ok=True），避免误伤无网关节点。"""
    c = dp.check_upstream_role("")
    assert c.ok
    assert "skip" in c.detail


def test_ports_override_supports_legacy_8083():
    """001 过渡口径：--ports/GRAPE_PROCESS_PORTS 覆盖 worker=8083 后应通过。"""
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
    """--nginx-conf 与 --nginx-dump 两路输入语义等价。"""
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
    """仓库内 cluster / four-process / compose 三套网关配置都必须通过上游归属校验。

    cluster 与 four-process 为 127.0.0.1 四进程拓扑，按绝对端口事实源校验；
    compose 为容器服务名拓扑（worker=38082），只校验指向 worker 角色。
    """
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
    """废弃三进程布局（38080-38082）按自身端口口径可校验，防止 runtime 漂到 8181。

    默认四进程口径下它必然失败（worker=38082 ≠ 38083），因此 CI 用 --ports 显式声明。
    """
    text = (ROOT / "deploy" / "nginx-grape.conf").read_text(encoding="utf-8")
    assert not dp.check_upstream_role(text).ok
    c = dp.check_upstream_role(
        text, ports=dp.parse_ports("mgmt=38080,event=38081,worker=38082,insight=38083"))
    assert c.ok, c.detail


def test_auto_detection_scans_all_conf_d_files(monkeypatch, tmp_path):
    """conf.d 同时存在 grape-gzip.conf 与 grape.conf 时必须检到后者（Issue #3764 R1）。

    旧实现只取 sorted(glob()) 第一个命中，grape-gzip.conf ASCII 序在前，
    含 /api/runtime* 的网关文件从未被读取 → check 静默 skip。
    """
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
    assert "grape-gzip.conf" in c.detail  # 非网关文件被记录而非丢弃


def test_gateway_file_without_runtime_location_warns_not_silent_pass():
    """网关文件没有 /api/runtime* 时必须 warn 点名文件，不允许静默 PASS。"""
    conf = "server { location / { proxy_pass http://127.0.0.1:38080; } }"
    c = dp.check_upstream_role(conf, source="conf:/etc/nginx/conf.d/grape.conf")
    assert c.ok
    assert "未发现 /api/runtime*" in c.detail
    assert "grape.conf" in c.detail


def test_runtime_location_without_proxy_pass_warns_not_silent_pass():
    """runtime location 没有 proxy_pass 时无法断言，必须 warn 而非静默 PASS。"""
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
    """upstream 只含 unix socket（无 host:port）时给 warn，不静默 PASS。"""
    conf = """
    upstream grape_worker { server unix:/run/grape-worker.sock; }
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert c.ok
    assert "WARN" in c.detail
    assert "无可解析 server" in c.detail


def test_runtime_upstream_server_without_port_warns_not_silent_pass():
    """upstream server 缺端口（无法归属到 worker 端口）时给 warn，不静默 PASS。"""
    conf = """
    upstream grape_worker { server 127.0.0.1 max_fails=3; }
    server { location /api/runtime/ { proxy_pass http://grape_worker; } }
    """
    c = dp.check_upstream_role(conf)
    assert c.ok
    assert "WARN" in c.detail
    assert "无可解析 server" in c.detail


def test_parse_ports_rejects_invalid_values():
    """--ports 非法值（非整数/未知角色/越界端口）必须 ValueError，CLI 退出码 2。"""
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
    """deploy/systemd 四个静态单元端口必须与 UPSTREAM_ROLE_PORT 事实源一致（#3764）。

    历史上静态单元为 38080-38083（worker 38082 = event 端口），按旧习惯安装会把
    网关 worker 上游 38083 打到 insight；本用例锁死静态单元不得再漂移。
    """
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
    """README #3969 拓扑表的 four-process worker 上游口径必须与事实源一致（#3764）。

    第 6 轮复审发现该表仍写 38082（event 端口），sre 照表核对会核错端口；本用例
    锁死 README 口径：four-process 行与 ss 核查行都必须是 worker 事实源端口 38083。
    """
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
    """在场性校验只适用四进程拓扑：废弃三进程布局不得冒出「缺 location」WARN。

    该文件（[DEPRECATED] 38080–38082）自身没有 /api/chat、/api/dashboard 等前缀，
    这些请求本就落单入口兜底 location /，按四进程口径点名会产生 6 条不可执行的告警。
    """
    text = (ROOT / "deploy" / "nginx-grape.conf").read_text(encoding="utf-8")
    c = dp.check_upstream_role(
        text, ports=dp.parse_ports("mgmt=38080,event=38081,worker=38082,insight=38083"))
    assert c.ok, c.detail
    assert "缺 location" not in c.detail


def test_deprecated_marker_only_counts_in_file_header():
    """I-5：废弃标记只认文件头声明，正文注释提到旧布局不得整体跳过在场性校验。

    按全文子串判定时，四进程模板只要在 location 注释里提到「历史上的三进程布局」，
    整份文件就被当作废弃模板 → 在场性校验（缺 location 点名）对该文件静默失效。
    本用例同时反证真废弃模板（deploy/nginx-grape.conf）仍被识别。
    """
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
