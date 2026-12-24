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

_WORKER_HINTS = ("worker",)


def _read(rel):
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _brace_blocks(text, pattern):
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



class _Always502(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        body = b'{"error":"upstream down"}'
        self.send_response(502)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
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
    assert hits < 10, f"max_fails 未摘流：10 次请求仍打了 {hits} 次上游"
    assert "upstream server temporarily disabled" in err or hits <= 4, (
        f"未在 nginx error.log 看到摘流标记，且上游命中 {hits} 次: {err[-800:]}"
    )
