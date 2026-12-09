"""安装机自报控制器地址：白名单口径与派单取值（2026-12-07）。

实案来源：一键安装失败 `install-worker.sh exit code 1`，真因是派单下发的 `--server`
取了全局 `server_base_url`（公网 EIP），而安装机在内网到不了。方案 = 机器自报其
bootstrap 用的 origin（必然可达）+ 控制器白名单校验（该值决定用户 token 交给谁）+
派单优先用自报值、否则回落配置默认值。
"""
import pytest

from src.domains.mgmt.routes import install


@pytest.mark.parametrize("raw,expect", [
    ("http://192.0.2.85:8080", "http://192.0.2.85:8080"),
    ("http://192.0.2.85:8080/", "http://192.0.2.85:8080"),
    ("  https://Grape.Example.COM  ", "https://grape.example.com:443"),
    ("https://grape.example.com:8443", "https://grape.example.com:8443"),
    ("http://10.0.0.1", "http://10.0.0.1:80"),
])
def test_norm_origin_accepts_and_normalizes(raw, expect):
    assert install._norm_origin(raw) == expect


@pytest.mark.parametrize("raw", [
    "",
    "   ",
    "192.0.2.85:8080",            # 无 scheme
    "ftp://192.0.2.85:8080",      # 非 http(s)
    "http://192.0.2.85:8080/api", # 带路径
    "http://192.0.2.85:8080/?a=1",# 带 query
    "http://192.0.2.85:8080/#x",  # 带 fragment
    "http://u:p@192.0.2.85:8080", # userinfo
    "http://192.0.2.85:8080 x",   # 空白
    "http://192.0.2.85:notaport", # 端口非数字
    "http://" + "a" * 300,          # 超长
])
def test_norm_origin_rejects(raw):
    assert install._norm_origin(raw) == ""


def test_resolve_reported_accepts_listed_and_rejects_rest():
    allowed = ["http://192.0.2.85:8080", "https://grape.example.com:443"]
    assert install._resolve_reported("http://192.0.2.85:8080", allowed) == \
        ("http://192.0.2.85:8080", "")
    value, warn = install._resolve_reported("http://evil.example.com:8080", allowed)
    # 不在白名单：不落库（不覆盖库里既有值），但必须留可检索的 warn
    assert value == ""
    assert "outside the allowlist" in warn and "evil.example.com" in warn
    assert install._resolve_reported("", allowed) == ("", "")


def test_install_base_urls_unions_dedupes_and_contains_default(monkeypatch):
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "install_host_base_urls": ["http://192.0.2.85:8080/", "https://grape.example.com"],
        "install_host_base_url": "https://grape.example.com",
        "server_base_url": "http://93.184.216.34:8080",
    }, raising=False)
    urls = install._install_base_urls()
    assert urls == ["http://192.0.2.85:8080", "https://grape.example.com:443",
                    "http://93.184.216.34:8080"]
    # 兜底值本身必须在白名单里，否则回落值自己都过不了校验
    assert install._norm_origin(install._install_default_base()) in urls


def test_public_ip_base_gets_an_internal_sibling(monkeypatch):
    """主基址是公网 IP → 自动补内网 origin（运维不填）。"""
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "http://93.184.216.34:8080",
    }, raising=False)
    monkeypatch.setattr(install, "_local_private_ipv4", lambda: ["192.0.2.85"])
    monkeypatch.setattr(install, "_PROBE_LOCAL_PORTS", False)
    urls = install._install_base_urls()
    assert urls == ["http://93.184.216.34:8080", "http://192.0.2.85:8080"]
    # 默认派给安装机的就是内网那条（安装机绝大多数在内网）
    assert install._install_default_base() == "http://192.0.2.85:8080"


def test_local_private_ipv4_is_stdlib_only_and_filters(monkeypatch):
    """只用标准库：默认出口地址 + gethostbyname_ex，过滤回环/链路本地/公网并去重。"""
    import socket as _s
    monkeypatch.setattr(install, "_DETECT_LOCAL_IPS", True)
    monkeypatch.setattr(install, "_default_route_ipv4", lambda: "10.1.2.3")
    monkeypatch.setattr(_s, "gethostbyname_ex",
                        lambda h: (h, [], ["127.0.1.1", "10.1.2.3", "169.254.1.1", "8.8.8.8"]),
                        raising=False)
    assert install._local_private_ipv4() == ["10.1.2.3"]


def test_default_route_ipv4_returns_a_local_address():
    """真跑一次（不 mock）：UDP connect 只选路不发包，得到的应是本机私网地址。"""
    import ipaddress
    addr = install._default_route_ipv4()
    assert addr, "本机应当能选出一条默认路由地址"
    assert ipaddress.ip_address(addr).version == 4


def test_detected_ip_that_is_not_listening_is_dropped(monkeypatch):
    """网卡地址在、但该 ip:port 没人监听 → 不是候选（假候选最常见的来源）。"""
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "http://93.184.216.34:8080",
    }, raising=False)
    monkeypatch.setattr(install, "_local_private_ipv4", lambda: ["10.9.9.9"])
    monkeypatch.setattr(install, "_port_open", lambda h, p, timeout=0.4: False)
    assert install._install_base_urls() == ["http://93.184.216.34:8080"]
    assert install._install_default_base() == "http://93.184.216.34:8080"   # 不留假兜底


def test_probe_keeps_a_listening_address(monkeypatch):
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "http://93.184.216.34:8080",
    }, raising=False)
    monkeypatch.setattr(install, "_local_private_ipv4", lambda: ["10.9.9.9"])
    seen = []
    monkeypatch.setattr(install, "_port_open",
                        lambda h, p, timeout=0.4: seen.append((h, p)) or True)
    assert install._install_base_urls() == ["http://93.184.216.34:8080",
                                            "http://10.9.9.9:8080"]
    assert seen == [("10.9.9.9", 8080)]
    assert install._install_default_base() == "http://10.9.9.9:8080"


def test_decision_is_logged_once_until_it_changes(monkeypatch):
    """最终选定结果必须落日志（定位用），但每 30s 一次 claim 不许刷屏。"""
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "http://93.184.216.34:8080",
    }, raising=False)
    monkeypatch.setattr(install, "_DETECT_LOCAL_IPS", False)
    monkeypatch.setattr(install, "_PROBE_LOCAL_PORTS", False)
    monkeypatch.setattr(install, "_LAST_DECISION", ())
    lines = []
    monkeypatch.setattr(install, "log", type("L", (), {
        "info": staticmethod(lambda m: lines.append(m))})())
    install._install_base_urls()
    install._install_base_urls()                       # 同结果：不重复
    assert len(lines) == 1, lines
    assert "kind=public-ip" in lines[0] and "default=" in lines[0] and "allowlist=" in lines[0]
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "https://grape.example.com",
    }, raising=False)
    install._install_base_urls()                       # 变了：再打一条
    assert len(lines) == 2
    assert "kind=domain" in lines[1]


def test_domain_base_does_no_ip_juggling(monkeypatch):
    """主基址是域名 → 就不搞 IP：不探测网卡、不补候选，默认仍是域名。"""
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "https://grape.example.com",
    }, raising=False)
    called = []
    monkeypatch.setattr(install, "_local_private_ipv4", lambda: called.append(1) or [])
    assert install._install_base_urls() == ["https://grape.example.com:443"]
    assert called == []                                  # 域名场景不探测
    assert install._install_default_base() == "https://grape.example.com"


def test_private_ip_base_is_left_alone(monkeypatch):
    """主基址已是内网 IP → 不需要补，也不探测。"""
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "http://10.1.2.3:8080",
    }, raising=False)
    called = []
    monkeypatch.setattr(install, "_local_private_ipv4", lambda: called.append(1) or [])
    assert install._install_base_urls() == ["http://10.1.2.3:8080"]
    assert called == []
    assert install._install_default_base() == "http://10.1.2.3:8080"


def test_zero_config_derives_from_existing_keys(monkeypatch):
    """两个新键都不用填：白名单/默认值从既有键派生（公网基址 + 内网回调基址）。"""
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "server_base_url": "http://93.184.216.34:8080",
        "browser_callback_url": "http://192.0.2.85:8080",
    }, raising=False)
    monkeypatch.setattr(install, "_local_private_ipv4", lambda: [])
    monkeypatch.setattr(install, "_PROBE_LOCAL_PORTS", False)
    assert install._install_base_urls() == ["http://192.0.2.85:8080",
                                           "http://93.184.216.34:8080"]
    # 默认走内网回调（安装机通常与用户浏览器同网络），而不是公网 EIP
    assert install._install_default_base() == "http://192.0.2.85:8080"


def test_install_default_base_prefers_install_host_base_url(monkeypatch):
    from src.kernel import config as kcfg
    monkeypatch.setattr(kcfg, "read_server_config", lambda: {
        "install_host_base_url": "https://grape.example.com/",
        "server_base_url": "http://93.184.216.34:8080",
    }, raising=False)
    assert install._install_default_base() == "https://grape.example.com"


def test_task_payload_prefers_self_reported_server():
    """派单取值顺序必须写死在代码里：host 自报 > 配置默认。"""
    src = install.__file__
    text = open(src, encoding="utf-8").read()
    assert "server = host_server or _server_base()" in text
    assert "last_server_url" in text