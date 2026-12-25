import os

from nginx_map import gateway_prefixes as _gateway_prefixes, map_value

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
CONF = os.path.join(ROOT, "deploy", "nginx-grape-four-process.conf")

MAP_VAR = "$grape_perip_key"
DEFAULT_KEY = "$binary_remote_addr"


def _conf():
    with open(CONF) as f:
        return f.read()


def exempt_key(uri, text=None):
    return map_value(text if text is not None else _conf(), MAP_VAR, uri)


def gateway_prefixes(text=None):
    return _gateway_prefixes(text if text is not None else _conf())


class TestExemptedPaths:
    def test_gateway_location_prefixes(self):
        assert set(gateway_prefixes()) == {"/llm-gw/", "/llm-gw-r/"}, (
            "conf 的 LLM 网关前缀 location 变更时需同步评估限速豁免范围")

    def test_main_prefix_is_exempt(self):
        assert exempt_key("/llm-gw/") == ""
        assert exempt_key("/llm-gw/chat/completions") == ""

    def test_alt_prefix_is_exempt(self):
        assert exempt_key("/llm-gw-r/") == ""
        assert exempt_key("/llm-gw-r/v1/props") == ""


class TestNonExemptedPaths:
    def test_other_paths_are_rate_limited_per_ip(self):
        for uri in ("/llm-gw-x/", "/llm-gw", "/api/health"):
            assert exempt_key(uri) == DEFAULT_KEY, f"{uri} 不应落限速豁免（空 key）"


class TestPrefixSetConsistency:

    def test_every_gateway_location_prefix_is_covered_by_map(self):
        for prefix in gateway_prefixes():
            for sub in ("", "chat/completions", "v1/props", "_internal/x"):
                uri = prefix.rstrip("/") + "/" + sub
                assert exempt_key(uri) == "", (
                    f"{uri} 由 location {prefix} 转发但未被限速豁免——"
                    "流式转发会进 20r/s per-IP 限速")
