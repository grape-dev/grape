"""Issue #7420：四进程 conf 的 LLM 网关限速豁免必须同时覆盖 /llm-gw/ 与 /llm-gw-r/。

`~^/llm-gw-r?/` 的真实语义是 `/llm-gw-` 后接可选 `r`，只命中 `/llm-gw-r/`；主前缀
`/llm-gw/` 落 `default` 键，进 20r/s per-IP 限速——沙箱的模型探测与流式对话同源 IP，
探测突发即可 429、长流随时被掐。用例按 nginx map 语义（模式按书写顺序首条命中、
`default` 兜底）对 conf 求值，并校验豁免前缀集合与 `location /llm-gw.../` 前缀集合一致，
防止 location 与 map 各写各的再次脱钩。
"""
import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
CONF = os.path.join(ROOT, "deploy", "nginx-grape-four-process.conf")

MAP_VAR = "$grape_perip_key"
DEFAULT_KEY = "$binary_remote_addr"

_MAP_BLOCK = re.compile(
    r"^map\s+\$uri\s+" + re.escape(MAP_VAR) + r"\s*\{(?P<body>.*?)^\}", re.M | re.S)
_PREFIX_LOCATION = re.compile(r"^\s*location\s+(?P<path>/[^\s{]*)\s*\{", re.M)


def _conf():
    with open(CONF) as f:
        return f.read()


def _unquote(token):
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return token[1:-1]
    return token


def map_entries(text=None):
    """(kind, matcher, value)，按 conf 书写顺序返回。

    kind ∈ {"default", "regex", "literal"}：`regex` 的 matcher 是预编译正则（`~*` 带
    re.I、`~` 区分大小写），`literal` 的 matcher 是精确匹配串，`default` 的 matcher 为 None。
    """
    block = _MAP_BLOCK.search(text if text is not None else _conf())
    assert block, f"{CONF} 缺 map $uri {MAP_VAR} 块"
    entries = []
    for line in block.group("body").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line.endswith(";"):
            continue
        parts = line[:-1].split()
        if len(parts) < 2:
            continue
        key, value = parts[0], _unquote(parts[1])
        if key == "default":
            entries.append(("default", None, value))
        elif key.startswith("~*"):
            entries.append(("regex", re.compile(key[2:], re.I), value))
        elif key.startswith("~"):
            entries.append(("regex", re.compile(key[1:]), value))
        else:
            entries.append(("literal", key, value))
    return entries


def exempt_key(uri, text=None):
    """nginx map 求值结果：首个命中的键生效，未命中落 default 键。"""
    entries = map_entries(text)
    default = [v for kind, _, v in entries if kind == "default"]
    assert default, "map 缺 default 键：未命中的请求不会得到限速 key"
    for kind, matcher, value in entries:
        if kind == "regex" and matcher.search(uri):
            return value
        if kind == "literal" and matcher == uri:
            return value
    return default[0]


def gateway_prefixes(text=None):
    """conf 中挂在限速豁免范围内的 LLM 网关前缀 location（非正则 location）。"""
    paths = _PREFIX_LOCATION.findall(text if text is not None else _conf())
    return sorted({p for p in paths if p.startswith("/llm-gw")})


class TestExemptedPaths:
    def test_gateway_location_prefixes(self):
        """豁免范围由 location 前缀决定：conf 里挂网关转发的精确前缀只有一个集合。"""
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
    """豁免模式对每个网关前缀的命中结果，必须与 location 前缀集合一致。"""

    def test_every_gateway_location_prefix_is_covered_by_map(self):
        for prefix in gateway_prefixes():
            for sub in ("", "chat/completions", "v1/props", "_internal/x"):
                uri = prefix.rstrip("/") + "/" + sub
                assert exempt_key(uri) == "", (
                    f"{uri} 由 location {prefix} 转发但未被限速豁免——"
                    "流式转发会进 20r/s per-IP 限速")
