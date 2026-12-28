import os
import subprocess
import sys
from pathlib import Path

PROBE = Path(__file__).resolve().parents[2] / "scripts" / "probe" / "route_contract_probe.py"


def _run(args, env_extra):
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run([sys.executable, str(PROBE), *args],
                          capture_output=True, text=True, env=env, timeout=120)


def test_probe_fails_loud_when_all_processes_unreachable(tmp_path):
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "upstream grape_server {\n    server 127.0.0.1:39991;\n}\n"
        "server {\n    listen 443;\n    location / {\n        proxy_pass http://grape_server;\n    }\n}\n",
        encoding="utf-8",
    )
    r = _run(["--conf", str(conf)],
             {"GRAPE_PROBE_PORTS": "mgmt=39981,event=39982,worker=39983,insight=39984"})
    assert r.returncode != 0, r.stdout
    assert "liveness" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_probe_reports_single_config_mismatch_when_ports_disagree(tmp_path):
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "upstream grape_server {\n    server 127.0.0.1:39982;\n}\n"
        "upstream grape_event_server {\n    server 127.0.0.1:39982;\n}\n"
        "server {\n    listen 443;\n    location / {\n        proxy_pass http://grape_server;\n    }\n}\n",
        encoding="utf-8",
    )
    r = _run(["--conf", str(conf)],
             {"GRAPE_PROBE_PORTS": "mgmt=39981,event=39982,worker=39983,insight=39984"})
    assert r.returncode != 0, r.stdout
    assert "config-mismatch" in r.stdout
    assert r.stdout.count("config-mismatch") <= 2
    assert r.stdout.count("config-mismatch") <= 2  # 单条结论，不刷屏

def test_probe_routes_a2a_base_sha_resolve_to_worker():
    """Issue #7649：探针通用循环必须把 base-sha resolve 判到 worker，且不误伤 /api/a2a。

    这条路径由 worker OpenAPI 自动进入探针受检集合；这里用真实四进程模板校验 nginx
    分流口径，location 缺失或改指 event 时即失败。
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("route_contract_probe", PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    conf = PROBE.parents[2] / "deploy" / "nginx-grape-four-process.conf"
    rules, upstreams = probe.parse_nginx(str(conf))
    cases = (
        ("/api/a2a/base-sha/resolve", 38083),  # worker
        ("/api/a2a", 38082),                   # event
        ("/api/a2a/status", 38082),            # event
    )
    for path, want in cases:
        target, why = probe.pick(path, rules, probe.DEFAULT_PORTS, upstreams)
        assert target == want, (path, target, want, why)
