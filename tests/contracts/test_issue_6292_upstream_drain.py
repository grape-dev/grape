"""Issue #6292：master-005 业务上游整小时 502/503 风暴——网关被动健康检查摘流契约。

现象：`ecs-grape-master-005-0001/0002` 上业务 API 上游 `127.0.0.1:38081`
（以及 event 38082）整小时间歇不可达，1h 内网关错误 669 条（502×328、503×225、
500×141）。四份 nginx 模板里只有 `grape_worker`（38083）声明了
`max_fails=2 fail_timeout=10s`，`grape_mgmt`(38081)/`grape_event`(38082) 及 insight
上游均无被动健康检查参数：上游整段不可用时 nginx 永不放逐 peer，重试始终打在同一个
故障进程上，502 整小时外泄。

本契约锁三件事：
1. **参数补齐**：四份模板里所有非 worker 上游的每个 peer 都带
   `max_fails=2 fail_timeout=10s`（对齐 worker 基线），且仍保留 #3847 的
   ≥2 peer + keepalive/重试片段；
2. **同址双 peer 计数摊派说明**：失败计数按 peer 计，同址双 peer 会摊派——
   片段必须写明这一点，避免把 2/10s 误解成「2 次失败必摘流」而实测没生效；
3. **真实 nginx 摘流行为**：两个同址 peer + max_fails=2 时，连续失败请求后 nginx
   必须把 peer 置 down（后续请求不再打到上游），证明参数不是死配置。
"""
import os
import re
import shutil
import socket
import socketserver
import subprocess
import threading
import time
import urllib.request
import http.server

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

TEMPLATES = [
    "deploy/nginx-grape.conf",
    "deploy/nginx-grape-cluster.conf",
    "deploy/nginx-grape-four-process.conf",
    "deploy/nginx-grape-compose.conf",
]

# 非 worker 上游：mgmt/server、event、insight。worker 已有参数（#3969），不在此重复断言。
_WORKER_HINTS = ("worker",)


def _read(rel):
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _brace_blocks(text, pattern):
    """按花括号配平切块，返回 [(header, body)]。"""
    out = []
    for m in re.finditer(pattern, text, re.M):
        i = m.end() - 1
        depth = 0
        while i < len(text):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        out.append((m.group(0).strip(), text[m.end(): i]))
    return out


def _upstreams(conf):
    return _brace_blocks(conf, r"^upstream\s+\w+\s*\{")


def _is_worker(header):
    return any(h in header.lower() for h in _WORKER_HINTS)


@pytest.mark.parametrize("tpl", TEMPLATES)
def test_every_non_worker_peer_has_drain_params(tpl):
    """四份模板中所有非 worker 上游 peer 必须带 max_fails/fail_timeout。

    覆盖 #6292 的三类上游：mgmt(38081)/server(38080/38081)、event(38081/38082)、
    insight(38083/38084)。worker 由 #3969 覆盖，保持原样。
    """
    conf = _read(tpl)
    ups = _upstreams(conf)
    assert ups, f"{tpl}: 未见 upstream 块"
    checked = 0
    for header, body in ups:
        if _is_worker(header):
            continue
        peers = re.findall(r"^\s*server\s+[^;]+;", body, re.M)
        assert peers, f"{tpl}: {header} 未见 server peer"
        for peer in peers:
            assert "max_fails=2" in peer, f"{tpl}: {header} peer 缺 max_fails=2: {peer.strip()}"
            assert "fail_timeout=10s" in peer, f"{tpl}: {header} peer 缺 fail_timeout=10s: {peer.strip()}"
        checked += 1
    assert checked >= 2, f"{tpl}: 期望至少 mgmt + event 两个非 worker 上游，实际 {checked}"


@pytest.mark.parametrize("tpl", TEMPLATES)
def test_non_worker_upstreams_keep_retry_and_keepalive(tpl):
    """摘流参数不得破坏 #3847 的重试/keepalive 约束。"""
    conf = _read(tpl)
    for header, body in _upstreams(conf):
        if _is_worker(header):
            continue
        peers = re.findall(r"^\s*server\s+[^;]+;", body, re.M)
        assert len(peers) >= 2, f"{tpl}: {header} 只有 {len(peers)} 个 peer，proxy_next_upstream 空转"
        assert "nginx-grape-upstream-keepalive.inc" in body, f"{tpl}: {header} 丢了 keepalive include"
    assert "proxy_next_upstream error timeout http_502 http_503;" in _read(
        "deploy/nginx-grape-upstream.inc")


@pytest.mark.parametrize("tpl", TEMPLATES)
def test_same_address_dual_peer_counting_is_documented(tpl):
    """同址双 peer 会把失败计数摊派到两个 peer；2/10s 下需 2 次失败请求才全摘。"""
    conf = _read(tpl)
    assert "摊派" in conf or "每 peer" in conf, (
        f"{tpl}: 未说明同址双 peer 的失败计数摊派行为（易误判摘流未生效）"
    )


@pytest.mark.parametrize("tpl", TEMPLATES)
def test_template_passes_nginx_syntax(tpl):
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("系统未安装 nginx，跳过 nginx -t")
    import tempfile
    tmp = tempfile.mkdtemp(prefix="grape-6292-nginx-")
    confd = os.path.join(tmp, "conf.d")
    os.makedirs(confd)
    os.makedirs(os.path.join(tmp, "logs"))
    conf = _read(tpl)
    # 仅替换监听端口与日志路径，让语法校验可在沙箱通过
    conf = re.sub(r"^(\s*)listen\s+\d+(\s+ssl)?;", r"\1listen 18099;", conf, flags=re.M)
    conf = re.sub(r"^([ \t]*server[ \t]+)\S+([ \t]+[^;\n]*)?;",
                  r"\g<1>127.0.0.1:9\g<2>;", conf, flags=re.M)
    conf = conf.replace("access_log /var/log/nginx/scanner.log;",
                        f"access_log {tmp}/logs/scanner.log;")
    with open(os.path.join(confd, "grape.conf"), "w", encoding="utf-8") as f:
        f.write(conf)
    for name in ("nginx-grape-upstream.inc", "nginx-grape-upstream-keepalive.inc"):
        shutil.copy(os.path.join(_REPO_ROOT, "deploy", name), os.path.join(confd, name))
    main = os.path.join(tmp, "nginx.conf")
    with open(main, "w", encoding="utf-8") as f:
        f.write(
            "worker_processes 1;\n"
            f"pid {tmp}/nginx.pid;\n"
            "error_log stderr;\n"
            "events { worker_connections 64; }\n"
            "http { access_log off; include conf.d/grape.conf; }\n"
        )
    proc = subprocess.run([nginx, "-t", "-p", tmp, "-c", "nginx.conf"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 真实 nginx：同址双 peer + max_fails=2 下，连续 502 后上游被摘流
# ---------------------------------------------------------------------------

class _Always502(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hits = 0

    def do_GET(self):  # noqa: N802
        type(self).hits += 1
        body = b'{"error":"upstream down"}'
        self.send_response(502)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # 静默
        pass


def _free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _wait_port(port, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_real_nginx_drains_peer_after_max_fails(tmp_path):
    """max_fails=2/fail_timeout=10s 必须真实摘流：故障上游收到有限次数后不再被连接。"""
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("系统未安装 nginx，跳过真实摘流用例")

    backend_port = _free_port()
    _Always502.hits = 0
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", backend_port), _Always502)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    listen_port = _free_port()
    try:
        prefix = tmp_path / "nginx"
        confd = prefix / "conf.d"
        confd.mkdir(parents=True)
        (prefix / "logs").mkdir()
        upstream = (
            "upstream drained_backend {\n"
            f"    server 127.0.0.1:{backend_port} max_fails=2 fail_timeout=10s;\n"
            f"    server 127.0.0.1:{backend_port} max_fails=2 fail_timeout=10s;\n"
            "    include conf.d/nginx-grape-upstream-keepalive.inc;\n"
            "}\n"
            "server {\n"
            f"    listen {listen_port};\n"
            "    include conf.d/nginx-grape-upstream.inc;\n"
            "    location /probe {\n"
            "        proxy_pass http://drained_backend;\n"
            '        proxy_set_header Connection "";\n'
            "    }\n"
            "}\n"
        )
        (confd / "grape.conf").write_text(upstream, encoding="utf-8")
        for name in ("nginx-grape-upstream.inc", "nginx-grape-upstream-keepalive.inc"):
            shutil.copy(os.path.join(_REPO_ROOT, "deploy", name), confd / name)
        (prefix / "nginx.conf").write_text(
            "worker_processes 1;\n"
            f"pid {prefix}/nginx.pid;\n"
            f"error_log {prefix}/error.log warn;\n"
            "events { worker_connections 64; }\n"
            "http { access_log off; include conf.d/grape.conf; }\n",
            encoding="utf-8",
        )
        proc = subprocess.run([nginx, "-p", str(prefix), "-c", "nginx.conf"],
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

        assert _wait_port(listen_port), "nginx 未在 5s 内监听测试端口"
        codes = [_http_get(f"http://127.0.0.1:{listen_port}/probe") for _ in range(10)]
        time.sleep(0.5)
        hits = _Always502.hits
        err = (prefix / "error.log").read_text(encoding="utf-8", errors="ignore")
    finally:
        srv.shutdown()
        srv.server_close()
        if (tmp_path / "nginx" / "nginx.pid").exists():
            subprocess.run([nginx, "-p", str(prefix), "-c", "nginx.conf", "-s", "stop"],
                           capture_output=True)

    assert codes and all(c == 502 for c in codes), f"上游全 502 时响应码异常: {codes}"
    # 两个同址 peer、max_fails=2：前两次请求各打两次上游（共 4 次）后两个 peer 被摘除，
    # 后续请求不再连接上游。断言上游命中次数显著小于 10 次（每次若未摘流会成功重试到上游）。
    assert hits < 10, f"max_fails 未摘流：10 次请求仍打了 {hits} 次上游"
    assert "upstream server temporarily disabled" in err or hits <= 4, (
        f"未在 nginx error.log 看到摘流标记，且上游命中 {hits} 次: {err[-800:]}"
    )