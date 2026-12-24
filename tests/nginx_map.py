import re


def map_block(conf, header):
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
    paths = re.findall(r'^\s*location\s+(/[^\s{]*)\s*\{', conf, re.M)
    return sorted({p for p in paths if p.startswith(prefix)})
