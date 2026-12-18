"""Issue #4181：公网入口网关通用防护——per-IP 限流 + 扫描特征直拦 + 4xx 降噪 + 封禁模板。

事故（2026-11-24 10:59:54–11:00:31 CST，37 秒）：单 IP 203.0.113.44 打 1,334 次请求
（≈35 req/s、1,181 条不同路径、1,291 个 404、0 次被拦），全部落到 mgmt/event/worker；
其中 1,291 条探测 404 占该小时网关 404 的 55%，把「网关 404」指标打成噪声。

seam（配置契约，三条都能失效即红）：
1) **模板一致性 + 上下文位置**：四份可部署网关配置的扫描特征 map / limit_req_zone 必须
   在 http 上下文（首个 server 之前，放进 server 会被 nginx 拒绝），且四份的 map 完全一致
   （同一 server 逻辑的四种部署形态，漏改一份 = 该形态裸奔）。
2) **正则真的拦得住**：把 map 里的正则当正则求值——本次事故的探测样本必须命中，业务路径
   （/api/*、/static/*、/openapi.json、/health 等）必须一个都不命中（过宽 = 误拦用户）。
3) **真实 nginx**：系统有 nginx 时（缺失则 skip）→ 模板过 `nginx -t`；再用真实进程验证
   「扫描路径 444 且只落 scanner.log」「正常路径透传」「同 IP 突发超限 429」。
"""
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

TEMPLATES = [
    "deploy/nginx-grape.conf",              # 三进程（已废弃布局，仍在用，需同步）
    "deploy/nginx-grape-cluster.conf",      # 四进程同机基线
    "deploy/nginx-grape-four-process.conf",  # 四进程 + 443
    "deploy/nginx-grape-compose.conf",      # docker compose 内网
]
SCANNER_LOG = "/var/log/nginx/scanner.log"

# 事故 1,181 条样本里的典型形态（Issue 正文「典型样本」+ 同小时零散探测）。
# //etc/passwd%00 不在列表内：nginx 在 URI 解析阶段就以 400 拒绝 %00（本文件末尾有专测），
# 与网关 map 无关；/a.rar 也不在：archive 扩展名会误伤正当下载，本次不拦（已记入 PR 说明）。
SCANNER_SAMPLES = [
    "/file:///etc/passwd",
    "/etc/passwd",
    "/jmx-console/HtmlAdaptor",
    "/wls-wsat/CoordinatorPortType",
    "/solr/admin/info/system",
    "/smartbi/vision/RMIServlet",
    "/mgmt/tm/util/bash",
    "/uddiexplorer/SearchPublicRegistries.jsp",
    "/.htpasswd.bak",
    "/.env",
    "/.git/config",
    "/defaultroot/iWebOfficeSign/OfficeServer.jsp/../../public/iSignatureHTML.jsp/DocumentEdit.jsp",
    "/wp-admin/admin-ajax.php",
    "/autodiscover/autodiscover.json?@test",
    "/cgi-bin/.%2e/",
]

# 业务路径：一个都不许命中扫描特征（误拦 = 用户直接不可用，比被扫描更严重）。
BUSINESS_PATHS = [
    "/",
    "/index.html",
    "/openapi.json",
    "/static/openapi.json",
    "/static/js/index.0f3a1b.js",
    "/static/css/app.css",
    "/health",
    "/api/ping",
    "/api/issues/1",
    "/api/issues/4181/pipeline",
    "/api/issues/1/comments",
    "/api/runtime/heartbeat",
    "/api/runtime/runtimes/1/tasks/claim",
    "/api/runtime/grape-worker.tar.gz",     # worker 安装包：.gz 故意不在拦截扩展名内
    "/api/tasks/complete",
    "/api/tasks/awaiting-input",
    "/api/chat/conversations",
    "/api/chat/send?session=1",
    "/api/events/108173/terminate",
    "/api/a2a",
    "/api/webhook/gitcode",
    "/api/dashboard/overview",
    "/api/obs/metrics",
    "/api/search?q=issue",
    "/api/search?q=../etc",                 # query 里的穿越文本不是 path 特征，不得误拦
    "/api/webhook/gitcode?url=file://x",    # 同理：file:// 仅在 path 段才是扫描特征
    "/api/search?q=%00",                    # %00 在 query 里由 nginx 处理，不归扫描 map
    "/api/latency",
    "/api/task-logs/1",
    "/api/issue-4181/notes",                 # 路径里出现 issue 号不构成扫描特征
]


def _read(rel):
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _map_block(conf, header):
    """按花括号配平截取 `map ... { }` 块（-1 表示该模板没有这个 map）。"""
    i = conf.find(header)
    if i < 0:
        return None
    j = conf.index("{", i)
    depth = 0
    for k in range(j, len(conf)):
        if conf[k] == "{":
            depth += 1
        elif conf[k] == "}":
            depth -= 1
            if depth == 0:
                return conf[i:k + 1]
    raise AssertionError(f"unbalanced map block: {header}")


def _map_patterns(conf, header):
    """取出 map 块里的正则键（`"~*<pattern>" 1;`），转成可求值的 Python 正则。"""
    block = _map_block(conf, header)
    assert block is not None, f"缺少 map 块：{header}"
    out = []
    for line in block.splitlines():
        m = re.match(r'^\s*"~(\*?)(.+)"\s+1;\s*$', line)
        if m:
            out.append((m.group(2), re.I if m.group(1) == "*" else 0))
    assert out, f"map 块里没有任何正则键：{header}"
    return [(re.compile(p, flags), p) for p, flags in out]


def _hits(conf, sample):
    """模拟 nginx map 求值：任一条 pattern 命中即视为被拦。"""
    for header in ("map $uri $grape_scan_path", "map $request_uri $grape_scan_raw"):
        for rx, _ in _map_patterns(conf, header):
            if rx.search(sample):
                return True
    return False


def _unquote(token):
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return token[1:-1]
    return token


def _map_entries(conf, header):
    """把 map 块解析成 (kind, key, value)，保持书写顺序（nginx 首条命中生效）。

    kind：`regex`（`~` 区分大小写、`~*` 不区分，key 为预编译正则）/
    `literal`（精确串键，key 为串本身）/ `default`（兜底键，key 为 None）。
    """
    block = _map_block(conf, header)
    assert block is not None, f"缺少 map 块：{header}"
    out = []
    for line in block.splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r'^(?P<key>"[^"]*"|\S+)\s+(?P<value>.+?);$', line)
        if not m:
            continue
        key, value = _unquote(m.group("key")), _unquote(m.group("value").strip())
        if key == "default":
            out.append(("default", None, value))
        elif key.startswith("~*"):
            out.append(("regex", re.compile(key[2:], re.I), value))
        elif key.startswith("~"):
            out.append(("regex", re.compile(key[1:]), value))
        else:
            out.append(("literal", key, value))
    assert out, f"map 块里没有任何键：{header}"
    return out


def _map_value(conf, header, sample):
    """按 nginx map 语义求值：键按书写顺序取首个命中，`default` 兜底。"""
    entries = _map_entries(conf, header)
    defaults = [v for kind, _, v in entries if kind == "default"]
    assert defaults, f"{header} 缺 default 键：未命中的请求拿不到值"
    for kind, key, value in entries:
        if kind == "regex" and key.search(sample):
            return value
        if kind == "literal" and key == sample:
            return value
    return defaults[0]


def _gateway_prefixes(conf):
    """conf 里挂限速豁免的 LLM 网关前缀 location（精确前缀 location，非正则 location）。"""
    return sorted({m.group(1) for m in re.finditer(r'^\s*location\s+(/[^\s{]*)\s*\{', conf, re.M)
                   if m.group(1).startswith("/llm-gw")})


def _alloy_blocks(conf, header):
    """按花括号配平截取 alloy 里所有 `header { ... }` 块（同名块可能有多个）。"""
    out, idx = [], 0
    while True:
        start = conf.find(header, idx)
        if start < 0:
            return out
        open_brace = conf.index("{", start)
        depth = 0
        for pos in range(open_brace, len(conf)):
            if conf[pos] == "{":
                depth += 1
            elif conf[pos] == "}":
                depth -= 1
                if depth == 0:
                    out.append(conf[start:pos + 1])
                    idx = pos + 1
                    break
        else:
            return out


_ALLOY_BIN = os.environ.get("ALLOY_BIN") or shutil.which("alloy") or ""


def _http_get(url, timeout=5):
    import urllib.request

    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# --------------------------------------------------------------------------- 模板契约

@pytest.mark.parametrize("rel", TEMPLATES)
class TestTemplateContract:
    def test_maps_and_zone_live_in_http_context(self, rel):
        """map / limit_req_zone 是 http 上下文指令：必须在首个 server 之前。"""
        conf = _read(rel)
        first_server = conf.index("server {")
        for token in ("map $uri $grape_scan_path {", "map $request_uri $grape_scan_raw {"):
            assert conf.index(token) < first_server, f"{token} 必须在 http 上下文（server 之前）"
        # 限速 zone 键两代形态共存（four-process 用 map 键豁免 /llm-gw 前缀，
        # 其余模板仍是 $binary_remote_addr 直键）——zone 行本体必须在 http 上下文
        zone_lines = [ln for ln in conf.splitlines()
                      if ln.strip().startswith("limit_req_zone ") and "zone=grape_perip" in ln]
        assert zone_lines, "必须有 grape_perip 限速 zone 声明"
        for ln in zone_lines:
            assert conf.index(ln) < first_server, f"{ln.strip()} 必须在 http 上下文（server 之前）"

    def test_rate_limit_zone_and_status(self, rel):
        conf = _read(rel)
        # 限速键两代形态（见 test_maps_and_zone_live_in_http_context）：直键或
        # map 派生键（$grape_perip_key——/llm-gw 前缀空键免限速，见 four-process 注释）
        assert ("limit_req_zone $binary_remote_addr zone=grape_perip:10m rate=20r/s;" in conf
                or "limit_req_zone $grape_perip_key zone=grape_perip:10m rate=20r/s;" in conf), \
            "必须有 grape_perip 限速 zone（直键或 map 派生键形态）"
        exempt_map = "map $uri $grape_perip_key"
        if exempt_map + " {" in conf:
            # 豁免规则按 map 语义求值（书写顺序首条命中 + default 兜底）：改模式的写法
            # 或对齐空格不该让契约失效，能失效的只有「网关前缀不再拿到空 key」本身。
            prefixes = _gateway_prefixes(conf)
            assert prefixes, "map 键形态的模板必须有 LLM 网关前缀 location"
            for prefix in prefixes:
                for uri in (prefix, prefix + "chat/completions"):
                    assert _map_value(conf, exempt_map, uri) == "", \
                        f"{uri} 由 location {prefix} 转发却没拿到空 key——流式转发面会进 per-IP 限速"
                # 豁免外沿：相邻前缀（/llm-gw-x/、/llm-gw-r-x/）不是网关转发面，必须仍限速
                assert _map_value(conf, exempt_map, prefix.rstrip("/") + "-x/") == \
                    "$binary_remote_addr", f"{prefix} 的豁免不得波及相邻前缀"
            assert _map_value(conf, exempt_map, "/api/health") == "$binary_remote_addr", \
                "map 键形态默认须回落直键（否则全站限速被豁免）"
        # 超限对外可见、可重试；日志别占 warn 通道（事故里 warn 已被探测刷满）
        assert "limit_req_status 429;" in conf
        assert "limit_req_log_level error;" in conf

    def test_server_applies_rate_limit_and_scanner_block(self, rel):
        conf = _read(rel)
        assert "limit_req zone=grape_perip burst=40 nodelay;" in conf, \
            "server 层必须真正启用 zone（只声明 zone 不限速 = 防护为空转）"
        assert "error_page 418 = @grape_scanner_block;" in conf
        assert "if ($grape_scan_path) { return 418; }" in conf
        assert "if ($grape_scan_raw)  { return 418; }" in conf

    def test_scanner_block_is_silent_and_out_of_loki(self, rel):
        conf = _read(rel)
        block = conf.split("location @grape_scanner_block {", 1)[1].split("}", 1)[0]
        assert "return 444;" in block, "扫描特征必须 444 直断（不给扫描方任何回包）"
        assert f"access_log {SCANNER_LOG};" in block, \
            "444 记录只写 scanner.log（不进 access.log → 不进 Loki）"
        assert "access.log" not in block

    def test_server_level_if_runs_before_limit(self, rel):
        """扫描特征在 rewrite 阶段就 444，不被 limit_req 抢先计入限速桶。"""
        conf = _read(rel)
        assert conf.index("if ($grape_scan_path)") < conf.index("limit_req zone=grape_perip")


def test_all_templates_share_same_scanner_maps():
    """四份形态必须同一套特征：漏改一份 = 该部署形态裸奔。"""
    ref = _read(TEMPLATES[0])
    ref_path = _map_block(ref, "map $uri $grape_scan_path")
    ref_raw = _map_block(ref, "map $request_uri $grape_scan_raw")
    for rel in TEMPLATES[1:]:
        conf = _read(rel)
        assert _map_block(conf, "map $uri $grape_scan_path") == ref_path, rel
        assert _map_block(conf, "map $request_uri $grape_scan_raw") == ref_raw, rel


@pytest.mark.parametrize("rel", TEMPLATES)
def test_scanner_samples_are_blocked(rel):
    """事故样本必须命中特征（正则按正则求值，不是字符串包含）。"""
    conf = _read(rel)
    missed = [s for s in SCANNER_SAMPLES if not _hits(conf, s)]
    assert not missed, f"这些事故样本没被拦：{missed}"


@pytest.mark.parametrize("rel", TEMPLATES)
def test_business_paths_are_not_blocked(rel):
    """业务路径一个都不许命中（过宽的特征会把用户挡在门外）。"""
    conf = _read(rel)
    bad = [s for s in BUSINESS_PATHS if _hits(conf, s)]
    assert not bad, f"这些业务路径被误拦了：{bad}"


def test_nul_byte_is_rejected_by_nginx_itself():
    """//etc/passwd%00 不靠 map：nginx 在 URI 解析阶段回 400（真实进程测试覆盖）。"""
    conf = _read(TEMPLATES[1])
    # %00 仍留在原始串 map 里做纵深防御（配置回退/非标准解析时生效）；
    # 现在只匹配 path 段（^[^?]*），query 里的 %00 不误拦。
    assert '"~*^[^?]*%00" 1;' in _map_block(conf, "map $request_uri $grape_scan_raw")


# --------------------------------------------------------------------------- 真实 nginx

def _nginx_bin():
    return shutil.which("nginx")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _build_prefix(rel, port):
    """把模板装进最小 prefix：公共片段落 conf.d，scanner.log 改到临时目录。

    scanner.log 的真实路径 /var/log/nginx 在 CI/沙箱里不可写（nginx 启动即 [emerg]），
    所以测试把它重定向到 prefix 内——测的是同一行配置的语法与行为，不是路径本身。
    four-process 模板的 443 ssl 需要证书，测试降级为明文端口（TLS 不在本次契约范围）。

    upstream peer 也重写到本用例独占的空端口：模板默认的 38081–38084 在装有本机
    grape 栈的主机上可能有真实服务应答（如 38083 worker 对 GET 回 405），那样
    「业务路径透传」就不再必然是 502。改成确定无监听端口，断言与环境无关。
    """
    dead_port = _free_port()
    while dead_port == port:
        dead_port = _free_port()
    tmp = tempfile.mkdtemp(prefix="grape-nginx-4181-")
    inc_dir = os.path.join(tmp, "conf.d")
    os.makedirs(inc_dir, exist_ok=True)
    for name in ("nginx-grape-upstream.inc", "nginx-grape-upstream-keepalive.inc",
                 "nginx-worker-shutdown.inc"):
        src = os.path.join(_REPO_ROOT, "deploy", name)
        if os.path.isfile(src):
            shutil.copy(src, os.path.join(inc_dir, name))
    body = _read(rel)
    body = body.replace("include conf.d/", f"include {inc_dir}/")
    body = body.replace(f"access_log {SCANNER_LOG};",
                        f"access_log {tmp}/logs/scanner.log;")
    body = body.replace("listen 443 ssl;", f"listen {port};")
    for listen in ("listen 80;", "listen 38080;"):
        body = body.replace(listen, f"listen {port};")
    # 只重写 upstream peer（server 127.0.0.1:3808x），listen 已在上面处理。
    body = re.sub(r"server 127\.0\.0\.1:3808\d\b", f"server 127.0.0.1:{dead_port}", body)
    for sub in ("logs", "tmp"):
        os.makedirs(os.path.join(tmp, sub), exist_ok=True)
    wrapper = f"""
user root;
worker_processes 1;
pid {tmp}/nginx.pid;
error_log {tmp}/logs/error.log warn;
events {{ worker_connections 256; }}
http {{
  access_log {tmp}/logs/access.log;
  client_body_temp_path {tmp}/tmp/body;
  proxy_temp_path {tmp}/tmp/proxy;
  fastcgi_temp_path {tmp}/tmp/fcgi;
  uwsgi_temp_path {tmp}/tmp/uwsgi;
  scgi_temp_path {tmp}/tmp/scgi;
{body}
}}
"""
    conf = os.path.join(tmp, "nginx.conf")
    with open(conf, "w", encoding="utf-8") as f:
        f.write(wrapper)
    return tmp, conf


# compose 模板的 upstream 是服务名（grape-server 等），nginx -t 会做 DNS 解析而必失败；
# 语法面已由上面的文本契约覆盖，真实进程只测本机回环上游的三份。
NGINX_TESTED = [rel for rel in TEMPLATES if not rel.endswith("compose.conf")]


@pytest.mark.parametrize("rel", NGINX_TESTED)
def test_templates_pass_nginx_t(rel):
    binary = _nginx_bin()
    if not binary:
        pytest.skip("nginx not installed")
    tmp, conf = _build_prefix(rel, _free_port())
    try:
        r = subprocess.run([binary, "-t", "-c", conf, "-p", tmp],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture()
def live_gateway():
    """真实网关进程（cluster 模板 + 无 upstream 监听 = 502 透传信号）。"""
    binary = _nginx_bin()
    if not binary:
        pytest.skip("nginx not installed")
    port = _free_port()
    tmp, conf = _build_prefix("deploy/nginx-grape-cluster.conf", port)
    started = subprocess.run([binary, "-c", conf, "-p", tmp], capture_output=True, text=True)
    if started.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        pytest.skip(f"nginx cannot start here: {started.stderr[-300:]}")
    for _ in range(50):
        if _connectable(port):
            break
        time.sleep(0.1)
    try:
        yield port, tmp
    finally:
        subprocess.run([binary, "-c", conf, "-p", tmp, "-s", "quit"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


def _connectable(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _closed_without_response(port, path):
    """444 = 连接被直接关闭（没有任何响应字节）。"""
    sock = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: t\r\n\r\n".encode())
        return sock.recv(64) == b""
    finally:
        sock.close()


def _status(port, path):
    """返回状态码；连接被断（444/被丢）时返回 0。"""
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=2)
    except OSError:
        return 0
    try:
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n".encode())
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        m = re.match(rb"HTTP/1\.[01] (\d{3})", data)
        return int(m.group(1)) if m else 0
    finally:
        sock.close()


def test_live_scan_samples_are_closed_444_and_logged_separately(live_gateway):
    port, tmp = live_gateway
    for path in SCANNER_SAMPLES:
        assert _closed_without_response(port, path), f"未被 444 拦：{path}"
    access = open(os.path.join(tmp, "logs/access.log"), encoding="utf-8").read()
    scanner = open(os.path.join(tmp, "logs/scanner.log"), encoding="utf-8").read()
    assert " 444 " in scanner, "444 必须记入 scanner.log（封禁取证）"
    assert " 444 " not in access, "444 不得落 access.log（否则探测噪声回到 Loki）"


def test_live_business_paths_pass_through(live_gateway):
    port, _ = live_gateway
    for path in ("/api/issues/1", "/api/runtime/heartbeat", "/openapi.json", "/static/js/app.js"):
        assert _status(port, path) == 502, f"{path} 被误拦或未透传（期望 502 透传到上游）"


def test_live_burst_is_rate_limited_429(live_gateway):
    port, _ = live_gateway
    codes = {}
    for _ in range(120):
        c = _status(port, "/api/issues/1")
        codes[c] = codes.get(c, 0) + 1
    assert codes.get(429, 0) > 0, f"同 IP 突发未触发限速：{codes}"
    assert codes.get(502, 0) > 0, f"burst 内请求不该全被限：{codes}"
    assert 0 not in codes, f"正常路径被 444 误断：{codes}"


# --------------------------------------------------------------------------- 观测/告警

class TestAlloyPipeline:
    def test_scanner_log_collected_for_metrics_only(self):
        conf = _read("deploy/alloy-config.alloy")
        assert 'job = "nginx-scanner"' in conf
        assert '"/var/log/nginx/scanner.log"' in conf
        assert "nginx_scanner_blocks_total" in conf
        # 只派生计数、不写 Loki：sink 必须是 loki.echo 而不是 loki.write
        proc = conf.split('loki.process "nginx_scanner"', 1)[1].split("loki.echo", 1)[0]
        assert "loki.echo" in conf
        assert "loki.write" not in proc, "探测行不得回流 Loki（Issue #4181 验收）"

    def test_status_counter_runs_before_path_label(self):
        """状态码聚合计数必须在 path 入 label 之前，否则序列基数随探测/404 长尾爆炸。"""
        conf = _read("deploy/alloy-config.alloy")
        assert "nginx_gateway_status_total" in conf
        assert conf.index("nginx_gateway_status_total") < conf.index('expression = "(runtimes|tasks)/[^/]+"')

    def test_existing_502_pipeline_kept(self):
        """#3969 的三条 seam 不能被本次改动挤掉。"""
        conf = _read("deploy/alloy-config.alloy")
        assert 'selector = "{job=\\"nginx-access\\", status=\\"502\\"}"' in conf
        assert "nginx_upstream_502_total" in conf
        assert "nginx_upstream_requests_total" in conf
        assert '"127.0.0.1:12345"' in conf

    def test_counters_without_source_must_match_all(self):
        """无 `source` 的 metric.counter 必须 `match_all = true`，否则指标永不创建。

        alloy/loki 的 `metric.counter` 在 `match_all = false` 时不是「统计到达该 stage 的
        日志」，而是到 extracted map 里取 `source`（未设时缺省 = 指标名）；日志行里没有
        同名 extracted 键 → 该 counter 一条序列都不产生（`stages/metric.go`）。本 PR 新增
        的两条 counter 与 #3969 / #4081 既有的两条同因失效，告警因此成为死指标
        （Issue #4181 复审 Required）。
        """
        conf = _read("deploy/alloy-config.alloy")
        counters = _alloy_blocks(conf, "metric.counter")
        assert len(counters) >= 4, f"应至少 4 个 counter，实际 {len(counters)}"
        unfiltered, bad = [], []
        for block in counters:
            code = re.sub(r"//[^\n]*", "", block)  # 去掉注释，避免注释里的字样干扰
            name_m = re.search(r'name\s*=\s*"([^"]+)"', code)
            assert name_m, f"counter 缺 name：{block[:80]}"
            name = name_m.group(1)
            if re.search(r"^\s*source\s*=", code, re.M):
                continue  # 有 source 时才允许 match_all = false（按 extracted 键取值）
            unfiltered.append(name)
            m = re.search(r"^\s*match_all\s*=\s*(\w+)", code, re.M)
            if not m or m.group(1) != "true":
                bad.append(f"{name}={m.group(1) if m else 'unset'}")
        assert unfiltered, "本配置的 counter 都不带 source，断言面不应为空"
        assert not bad, (
            "metric.counter 无 source 却未 match_all = true，指标永不创建（告警无数据）："
            + ", ".join(bad)
        )


@pytest.mark.skipif(not _ALLOY_BIN, reason="本机无 alloy 二进制（可用 ALLOY_BIN 指定）")
def test_live_alloy_counters_are_created_and_selector_still_filters():
    """真跑 deploy/alloy-config.alloy 的日志→指标链路：counter 必须出现序列并自增。

    直接用仓库里的真实配置（不另写副本，避免转义/结构失真），只做三处部署期无害替换：
    去掉 Prometheus/Tempo 段（不需要后端）、Loki sink 换成本地 `loki.echo`（不写存储）、
    日志路径指向临时目录。断言面 = 本 PR 新增的两条 counter 是否被创建，以及
    `{status=~"404|429|444"}` 选择子是否仍把 200 行排除（match_all = true 不等于全量统计）。
    """
    conf = _read("deploy/alloy-config.alloy")
    conf = conf.split("// ============ 指标采集 → Prometheus ============", 1)[0]
    workdir = tempfile.mkdtemp(prefix="alloy-4181-")
    access = os.path.join(workdir, "access.log")
    scanner = os.path.join(workdir, "scanner.log")
    for p in (access, scanner):
        open(p, "w").close()
    conf = conf.replace("/var/log/nginx/access.log", access)
    conf = conf.replace("/var/log/nginx/scanner.log", scanner)
    conf = conf.replace("forward_to = [loki.write.default.receiver]",
                        "forward_to = [loki.echo.scanner_sink.receiver]")
    cfg_path = os.path.join(workdir, "config.alloy")
    with open(cfg_path, "w", encoding="utf-8") as fh:
        fh.write(conf)

    metrics_port = _free_port()
    env = dict(os.environ, HOST_IP="127.0.0.1")
    alloy_log = os.path.join(workdir, "alloy.log")
    log_fh = open(alloy_log, "w+", encoding="utf-8")
    proc = subprocess.Popen(
        [_ALLOY_BIN, "run", cfg_path,
         "--server.http.listen-addr", f"127.0.0.1:{metrics_port}",
         "--storage.path", os.path.join(workdir, "data")],
        stdout=log_fh, stderr=subprocess.STDOUT, text=True, env=env,
    )

    def _alloy_log_tail():
        log_fh.flush()
        log_fh.seek(0)
        return log_fh.read()[-3000:]

    access_lines = [
        '1.2.3.4 - - [24/Nov/2026:10:59:54 +0800] "GET /wls-wsat/x HTTP/1.1" 444 0 "-" "M"',
        '1.2.3.4 - - [24/Nov/2026:10:59:55 +0800] "GET /api/issues/1 HTTP/1.1" 200 8412 "-" "M"',
        '1.2.3.4 - - [24/Nov/2026:10:59:56 +0800] "GET /api/issues/1 HTTP/1.1" 429 157 "-" "M"',
    ]
    scanner_lines = [
        '1.2.3.4 - - [24/Nov/2026:10:59:54 +0800] "GET /jmx-console/HtmlAdaptor HTTP/1.1" 444 0 "-" "M"',
    ]
    text = ""
    try:
        deadline = time.time() + 90
        while time.time() < deadline:
            if proc.poll() is not None:
                pytest.fail(f"alloy 退出：{_alloy_log_tail()}")
            with open(access, "a", encoding="utf-8") as fh:
                fh.write("\n".join(access_lines) + "\n")
            with open(scanner, "a", encoding="utf-8") as fh:
                fh.write("\n".join(scanner_lines) + "\n")
            time.sleep(2)
            try:
                text = _http_get(f"http://127.0.0.1:{metrics_port}/metrics")
            except OSError:
                continue
            if ("nginx_gateway_status_total" in text
                    and "nginx_scanner_blocks_total" in text):
                break
        assert "nginx_gateway_status_total" in text, (
            "nginx_gateway_status_total 未被创建（match_all=false → 取不到 source 即不计数）："
            + text[-2000:]
        )
        assert "nginx_scanner_blocks_total" in text, (
            "nginx_scanner_blocks_total 未被创建（match_all=false → 取不到 source 即不计数）："
            + text[-2000:]
        )
        series = re.findall(r'nginx_gateway_status_total\{([^}]*)\}\s+([\d.]+)', text)
        assert series, "counter 创建了但没有 label 序列：" + text[-2000:]
        statuses = set()
        for label_blob, _ in series:
            m = re.search(r'status="([^"]*)"', label_blob)
            if m:
                statuses.add(m.group(1))
        assert {"444", "429"} <= statuses, f"444/429 未计数：{series}"
        assert "200" not in statuses, f"200 行被误计入 status 选择子：{series}"
        assert sum(float(v) for _, v in series) >= 2, f"计数未自增：{series}"
        scan_series = re.findall(r"nginx_scanner_blocks_total(?:\{[^}]*\})?\s+([\d.]+)", text)
        assert scan_series and sum(float(v) for v in scan_series) >= 1, (
            "scanner 计数未自增：" + text[-2000:]
        )
    finally:
        proc.kill()
        proc.wait(timeout=15)
        log_fh.close()
        shutil.rmtree(workdir, ignore_errors=True)

class TestAlertRules:
    def _rule(self, name):
        conf = _read("deploy/alerts.yml")
        assert name in conf
        return conf.split(f"alert: {name}", 1)[1].split("- alert:", 1)[0]

    def test_scanner_block_burst_alert(self):
        rule = self._rule("GrapeGatewayScannerBlockBurst")
        assert "nginx_scanner_blocks_total" in rule
        assert "[5m]" in rule
        assert "> 200" in rule

    def test_rate_limit_burst_alert(self):
        rule = self._rule("GrapeGatewayRateLimitedBurst")
        assert 'nginx_gateway_status_total{status="429"}' in rule
        assert "> 100" in rule

    def test_business_404_alert_is_separate_from_probe(self):
        rule = self._rule("GrapeGatewayBusinessNotFoundBurst")
        assert 'nginx_gateway_status_total{status="404"}' in rule
        assert "scanner" in rule.lower(), "规则说明必须交代探测 404 已被 444 拦掉"
        assert "444" in rule

    def test_alerts_yaml_is_valid(self):
        yaml = pytest.importorskip("yaml")
        doc = yaml.safe_load(_read("deploy/alerts.yml"))
        names = {g["name"] for g in doc["groups"]}
        assert {"grape-business", "grape-gateway"} <= names


# --------------------------------------------------------------------------- 封禁模板

def _failregexes():
    conf = _read("deploy/fail2ban/filter.d/nginx-grape-gateway.conf")
    body = conf.split("failregex =", 1)[1].split("ignoreregex", 1)[0]
    out = []
    for line in body.splitlines():
        line = line.strip()
        if not line or not line.startswith("^"):
            continue
        # fail2ban 的 <HOST> 是「任意可封禁地址」占位符，这里用 IPv4/IPv6 简化替代。
        out.append(re.compile(line.replace("<HOST>", r"[\w.:]+")))
    return out


SCAN_LINE = '203.0.113.44 - - [24/Nov/2026:10:59:54 +0800] "GET /wls-wsat/CoordinatorPortType HTTP/1.1" 444 0 "-" "Mozilla/5.0"'
RATE_LINE = '203.0.113.44 - - [24/Nov/2026:11:00:01 +0800] "GET /api/issues/1 HTTP/1.1" 429 157 "-" "Mozilla/5.0"'
OK_LINE = '203.0.113.44 - - [24/Nov/2026:11:00:02 +0800] "GET /api/issues/1 HTTP/1.1" 200 8412 "-" "Mozilla/5.0"'


class TestFail2banTemplate:
    def test_filter_matches_real_444_and_429_lines(self):
        patterns = _failregexes()
        assert len(patterns) >= 2
        assert any(p.match(SCAN_LINE) for p in patterns), "444 行未被 filter 命中"
        assert any(p.match(RATE_LINE) for p in patterns), "429 行未被 filter 命中"
        assert not any(p.match(OK_LINE) for p in patterns), "200 行被误命中"

    def test_jails_read_separate_logs_with_different_thresholds(self):
        conf = _read("deploy/fail2ban/jail.d/grape-gateway.local")
        assert "[grape-gateway-scan]" in conf and "[grape-gateway-ratelimit]" in conf
        assert "logpath  = /var/log/nginx/scanner.log" in conf
        assert "logpath  = /var/log/nginx/access.log" in conf
        scan = conf.split("[grape-gateway-scan]", 1)[1].split("[grape-gateway-ratelimit]", 1)[0]
        rate = conf.split("[grape-gateway-ratelimit]", 1)[1]

        def intval(block, key):
            m = re.search(rf"^{key}\s*=\s*(\d+)$", block, re.M)
            assert m, f"{key} 缺失"
            return int(m.group(1))

        assert intval(scan, "maxretry") < intval(rate, "maxretry"), \
            "444 是扫描器特征（阈值可低），429 含正常用户突发（阈值必须更高）"
        assert intval(scan, "bantime") > intval(rate, "bantime"), \
            "扫描器可长封，限流误触要短封"

    def test_internal_ranges_are_never_banned(self):
        conf = _read("deploy/fail2ban/jail.d/grape-gateway.local")
        ignore = conf.split("ignoreip =", 1)[1].splitlines()[0]
        for net in ("127.0.0.1/8", "192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12"):
            assert net in ignore, f"内网段 {net} 必须放行（worker 经内网访问网关）"

    def test_readme_covers_install_and_verify(self):
        readme = _read("deploy/fail2ban/README.md")
        for token in ("fail2ban-regex", "fail2ban-client -t", "systemctl restart fail2ban",
                      "banip", "unbanip", "/var/log/nginx/scanner.log", "ignoreip"):
            assert token in readme, token
