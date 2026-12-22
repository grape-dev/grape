"""nginx `map` 块解析与求值的单一测试实现。

网关限速豁免（#7420）与扫描特征（#4181）的契约用例都按 nginx map 语义求值：
键按书写顺序首条命中生效，`default` 兜底。map 语义或 conf 写法变化时只改这里，
避免两份解析口径分叉（一处正则值可含空白、另一处只取首 token）导致假绿。
"""
import re


def map_block(conf, header):
    """按花括号配平截取 `header ... { }` 块；该模板没有这个 map 时返回 None。"""
    start = conf.find(header)
    if start < 0:
        return None
    open_brace = conf.index("{", start)
    depth = 0
    for pos in range(open_brace, len(conf)):
        if conf[pos] == "{":
            depth += 1
        elif conf[pos] == "}":
            depth -= 1
            if depth == 0:
                return conf[start:pos + 1]
    raise AssertionError(f"unbalanced map block: {header}")


def _unquote(token):
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return token[1:-1]
    return token


def map_entries(conf, header):
    """把 map 块解析成 (kind, key, value)，保持书写顺序。

    kind：`regex`（`~` 区分大小写、`~*` 不区分，key 为预编译正则）/
    `literal`（精确串键，key 为串本身）/ `default`（兜底键，key 为 None）。
    值按整行剩余部分取，允许含空白（nginx 值可带空格，写死取首 token 会误判）。
    """
    block = map_block(conf, header)
    assert block is not None, f"缺少 map 块：{header}"
    entries = []
    for line in block.splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r'^(?P<key>"[^"]*"|\S+)\s+(?P<value>.+?);$', line)
        if not m:
            continue
        key = _unquote(m.group("key"))
        value = _unquote(m.group("value").strip())
        if key == "default":
            entries.append(("default", None, value))
        elif key.startswith("~*"):
            entries.append(("regex", re.compile(key[2:], re.I), value))
        elif key.startswith("~"):
            entries.append(("regex", re.compile(key[1:]), value))
        else:
            entries.append(("literal", key, value))
    assert entries, f"map 块里没有任何键：{header}"
    return entries


def map_value(conf, header, sample):
    """按 nginx map 语义求值：键按书写顺序取首个命中，`default` 兜底。"""
    entries = map_entries(conf, header)
    defaults = [value for kind, _, value in entries if kind == "default"]
    assert defaults, f"{header} 缺 default 键：未命中的请求拿不到值"
    for kind, key, value in entries:
        if kind == "regex" and key.search(sample):
            return value
        if kind == "literal" and key == sample:
            return value
    return defaults[0]


def gateway_prefixes(conf, prefix="/llm-gw"):
    """conf 里挂在限速豁免范围内的 LLM 网关前缀 location（精确前缀 location）。"""
    paths = re.findall(r'^\s*location\s+(/[^\s{]*)\s*\{', conf, re.M)
    return sorted({p for p in paths if p.startswith(prefix)})