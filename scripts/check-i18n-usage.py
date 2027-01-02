#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_SRC = REPO / 'src/api/frontend'
DEFAULT_LOCALES = REPO / 'src/api/frontend/shell/locales'

FUNC_NAMES = ('tOr', 't2', 'td', 'tf', 'tc', 'tp', 't')
FUNC_RE = re.compile(r'function\s+(' + '|'.join(FUNC_NAMES) + r')\s*\(')
ARROW_RE = re.compile(
    r'(?:const|let|var)\s+(' + '|'.join(FUNC_NAMES) + r')\s*=\s*'
    r'(?:\(\s*[^)]*\)|[A-Za-z_$][\w$]*)\s*=>')
PREFIX_RE = re.compile(r"""['"]([A-Za-z_][\w.-]*)\.\s*['"]\s*\+\s*key""")
RAW_RE = re.compile(r"""I18N\s*\.\s*t\(\s*key\b""")
ALIAS_RE = re.compile(r'\b(' + '|'.join(FUNC_NAMES) + r')\s*\(')
CALL_RE = re.compile(
    r'(?<![\w.])(' + '|'.join(FUNC_NAMES) + r")\(\s*(['\"])([^'\"\n]+)\2")
DIRECT_RE = re.compile(r"""I18N\s*\.\s*t\(\s*(['\"])([^'\"\n]+)\1""")
DEFAULTS_DECL_RE = re.compile(
    r'(?:const|let|var)\s+[A-Za-z_$][\w$]*DEFAULTS[A-Za-z0-9_$]*\s*=\s*\{')

# 前端目录里会混进依赖树与构建产物：`npm install` 之后 `node_modules/shepherd.js`
# 是一个**目录**却以 `.js` 结尾，直接 read_text() 会 IsADirectoryError 把门禁崩掉；
# 构建产物里的 key 也不是源码调用点。两类都不该进扫描面。
SKIP_DIRS = frozenset({'node_modules', 'dist', '.vite', '__pycache__', '.git'})


def flat_keys(obj, prefix=''):
    keys = set()
    for k, v in obj.items():
        full = f'{prefix}.{k}' if prefix else k
        if isinstance(v, dict):
            keys |= flat_keys(v, full)
        else:
            keys.add(full)
    return keys


def load_pack_keys(locales_dir):
    packs = {}
    lang_dirs = [p for p in Path(locales_dir).iterdir() if p.is_dir()]
    for lang_dir in lang_dirs:
        merged = set()
        for path in sorted(lang_dir.glob('*.json')):
            with open(path, encoding='utf-8') as f:
                merged |= flat_keys(json.load(f), path.stem)
        packs[lang_dir.name] = merged
    return packs


def _read_js_string(txt, start):
    quote = txt[start]
    i = start + 1
    out = []
    while i < len(txt):
        c = txt[i]
        if c == '\\':
            out.append(txt[i:i + 2])
            i += 2
            continue
        if c == quote:
            return ''.join(out), i + 1
        out.append(c)
        i += 1
    return ''.join(out), i


def _skip_ws_comments(txt, i):
    n = len(txt)
    while i < n:
        if txt[i].isspace():
            i += 1
        elif txt.startswith('//', i):
            j = txt.find('\n', i)
            i = n if j < 0 else j + 1
        elif txt.startswith('/*', i):
            j = txt.find('*/', i + 2)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def extract_object_keys(txt, brace_start):
    keys = set()
    depth = 0
    i = brace_start
    n = len(txt)
    while i < n:
        c = txt[i]
        if c in '\'"`':
            _, i = _read_js_string(txt, i)
            continue
        if c == '{':
            depth += 1
            i += 1
            continue
        if c == '}':
            depth -= 1
            i += 1
            if depth == 0:
                break
            continue
        if depth == 1:
            i = _skip_ws_comments(txt, i)
            if i >= n:
                break
            if txt[i] == ',':
                i += 1
                continue
            if txt[i] in '\'"':
                key, i = _read_js_string(txt, i)
            else:
                m = re.match(r'[A-Za-z_$][\w$]*', txt[i:])
                if not m:
                    i += 1
                    continue
                key = m.group(0)
                i += len(key)
            i = _skip_ws_comments(txt, i)
            if i < n and txt[i] == ':':
                keys.add(key)
                i += 1
            continue
        i += 1
    return keys


def extract_defaults_keys(txt):
    keys = set()
    for m in DEFAULTS_DECL_RE.finditer(txt):
        brace = txt.find('{', m.end() - 1)
        if brace < 0:
            continue
        keys |= extract_object_keys(txt, brace)
    return keys


def _function_body(txt, start):
    brace = txt.find('{', start)
    if brace < 0:
        return ''
    depth = 0
    i = brace
    n = len(txt)
    while i < n:
        c = txt[i]
        if c in '\'"`':
            _, i = _read_js_string(txt, i)
            continue
        if txt.startswith('//', i):
            j = txt.find('\n', i)
            i = n if j < 0 else j + 1
            continue
        if txt.startswith('/*', i):
            j = txt.find('*/', i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return txt[brace:i + 1]
        i += 1
    return txt[brace:]


def _arrow_body(txt, start):
    i = _skip_ws_comments(txt, start)
    n = len(txt)
    if i < n and txt[i] == '{':
        return _function_body(txt, i)
    depth = 0
    out_start = i
    while i < n:
        c = txt[i]
        if c in '\'"`':
            _, i = _read_js_string(txt, i)
            continue
        if c in '([{':
            depth += 1
        elif c in ')]}':
            if depth == 0:
                break
            depth -= 1
        elif c == ';' and depth == 0:
            break
        elif c == '\n' and depth == 0:
            break
        i += 1
    return txt[out_start:i]


def scan_file(path, merged_keys):
    txt = Path(path).read_text(encoding='utf-8')
    if 'I18N' not in txt:
        return []

    func_prefixes = {}
    func_raw = {}
    func_alias = {}
    for m in FUNC_RE.finditer(txt):
        name = m.group(1)
        body = _function_body(txt, m.end())
        if 'I18N' in body:
            func_prefixes[name] = set(PREFIX_RE.findall(body))
            func_raw[name] = bool(RAW_RE.search(body))
        else:
            alias = [a for a in FUNC_NAMES if re.search(r'\b' + a + r'\s*\(', body)]
            if alias:
                func_alias[name] = alias[0]
    for m in ARROW_RE.finditer(txt):
        name = m.group(1)
        body = _arrow_body(txt, m.end())
        if 'I18N' in body:
            func_prefixes[name] = set(PREFIX_RE.findall(body))
            func_raw[name] = bool(RAW_RE.search(body))
        else:
            alias = [a for a in FUNC_NAMES if re.search(r'\b' + a + r'\s*\(', body)]
            if alias:
                func_alias[name] = alias[0]

    def resolve(name, seen=None):
        seen = seen or set()
        if name in seen:
            return set(), False
        seen.add(name)
        if name in func_prefixes:
            return func_prefixes[name], func_raw.get(name, False)
        if name in func_alias:
            return resolve(func_alias[name], seen)
        return set(), False

    defaults = extract_defaults_keys(txt)
    issues = []
    seen = set()
    for m in CALL_RE.finditer(txt):
        name, _quote, key = m.groups()
        if name not in func_prefixes and name not in func_alias:
            continue
        if _is_dynamic(key):
            continue
        prefixes, raw = resolve(name)
        candidates = {f'{p}.{key}' for p in prefixes}
        if raw:
            candidates.add(key)
        if not candidates:
            continue
        if candidates & merged_keys:
            continue
        # raw 直通（`I18N.t(key)`）意味着调用方自己可能按命名空间前缀重试：
        # `permissions/helpers.js::createTranslator` 就是拿
        # `['app.account.', 'permissions.']` 逐个拼前缀再查。前缀由数组变量给出，
        # PREFIX_RE 抓不到，这里若只认「裸 key 存在」，`role_domain_org` 这种
        # 只以 `permissions.role_domain_org` 存在的词条会被全部误判成缺失。
        if raw and _exists_in_any_module(key, merged_keys):
            continue
        if key in seen:
            continue
        seen.add(key)
        has_fallback = name in ('tOr', 'tf', 'tc') or _is_fallback(key, defaults)
        issues.append(('fallback' if has_fallback else 'leak', key))

    for m in DIRECT_RE.finditer(txt):
        key = m.group(2)
        if _is_dynamic(key) or key in seen or key in merged_keys:
            continue
        seen.add(key)
        issues.append(('fallback' if _is_fallback(key, defaults) else 'leak', key))
    return issues


def _is_dynamic(key):
    return (not key or key.endswith('.') or key.endswith('_')
            or any(c in key for c in '+$`{}'))


def _exists_in_any_module(key: str, merged_keys) -> bool:
    """key 是否以 `<module>.<key>` 的形式存在于任一语言包模块。"""
    tail = '.' + key
    return any(k.endswith(tail) for k in merged_keys)


def _is_fallback(key, defaults):
    if key in defaults:
        return True
    if key.startswith('detail.'):
        return key[len('detail.'):] in defaults
    return f'detail.{key}' in defaults


def scan_tree(src_dir, locales_dir):
    packs = load_pack_keys(locales_dir)
    merged = set()
    for keys in packs.values():
        merged |= keys
    src = Path(src_dir)
    findings = []
    for path in sorted(src.rglob('*')):
        if path.suffix not in ('.vue', '.js'):
            continue
        # is_file() 不能省：`rglob('*')` 会把**目录**也吐出来，而 npm 包里
        # `node_modules/shepherd.js` 这种「目录名带 .js」的包名会让 read_text() 崩。
        if not path.is_file() or SKIP_DIRS.intersection(path.parts):
            continue
        for kind, key in scan_file(path, merged):
            findings.append((str(path), kind, key))
    return findings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--src-dir', default=str(DEFAULT_SRC))
    parser.add_argument('--locales-dir', default=str(DEFAULT_LOCALES))
    args = parser.parse_args(argv)

    findings = scan_tree(args.src_dir, args.locales_dir)
    leaks = [f for f in findings if f[1] == 'leak']
    fallbacks = [f for f in findings if f[1] == 'fallback']

    if leaks:
        print('FAIL: 调用处静态 key 在语言包缺失（t() 会返回 key 原文）:')
        for path, _kind, key in leaks:
            print(f'  - {path}: {key}')
    if fallbacks:
        print('FAIL: 调用处静态 key 仅靠组件 DEFAULTS 兜底（英文环境会显示中文）:')
        for path, _kind, key in fallbacks:
            print(f'  - {path}: {key}')
    if not findings:
        print(f'OK: 前端静态 i18n key 与语言包一致（扫描 {args.src_dir}）')
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())
