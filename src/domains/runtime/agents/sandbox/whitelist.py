from __future__ import annotations

import logging
from urllib.parse import unquote

from .types import WhitelistRule, CompiledRule

log = logging.getLogger("devops-bot")



def normalize_path(path: str) -> str:
    if not path:
        return "/"
    path = unquote(path)
    if '%' in path:
        raise ValueError(f"path contains unresolved percent-encoding: {path[:50]}")
    parts: list[str] = []
    for seg in path.split('/'):
        if seg == '..':
            if parts:
                parts.pop()
            continue
        if seg == '.' or not seg:
            continue
        parts.append(seg)
    result = '/' + '/'.join(parts)
    if len(result) > 1 and result.endswith('/'):
        result = result.rstrip('/')
    return result


def match_path_prefix(path: str, prefix: str) -> bool:
    if prefix == '*':
        return True
    norm_path = normalize_path(path)
    norm_prefix = normalize_path(prefix)
    if norm_path == norm_prefix:
        return True
    return norm_path.startswith(norm_prefix + '/')


# ===== domain 匹配（复用 P1 match_domain 语义） =====

def match_domain(host: str, pattern: str) -> bool:
    host = host.lower()
    pattern = pattern.lower()
    if pattern.startswith("*."):
        suffix = pattern[2:]
        if "." not in suffix or suffix.startswith(".") or suffix.endswith("."):
            return False
        host_base = host.split(":")[0]
        return host_base.endswith("." + suffix)
    host_base = host.split(":")[0]
    pattern_base = pattern.split(":")[0]
    return host_base == pattern_base



def match_whitelist(
    host: str, method: str, path: str,
    scheme: str = "https", port: int = 443,
    rules: list[CompiledRule] | None = None,
) -> tuple[bool, str]:
    if not rules:
        return False, "no_match"

    host_lower = host.lower()
    method_upper = method.upper()
    scheme_lower = scheme.lower()

    for rule in rules:
        if not match_domain(host_lower, rule.domain):
            continue
        if rule.method != "*" and method_upper != rule.method:
            continue
        if not match_path_prefix(path, rule.path_prefix_norm):
            continue
        if rule.scheme != scheme_lower:
            continue
        if rule.port != 0 and rule.port != port:
            continue
        return True, f"matched:rule_id={rule.id}"

    return False, "no_match"


# ===== 规则编译 + 缓存 =====

def compile_rules(raw_rules: list[WhitelistRule]) -> list[CompiledRule]:
    compiled: list[CompiledRule] = []
    for raw in raw_rules:
        try:
            norm_prefix = normalize_path(raw.path_prefix) if raw.path_prefix != "*" else "*"
            compiled.append(CompiledRule(
                id=raw.id,
                domain=raw.domain.lower(),
                method=raw.method.upper(),
                path_prefix_norm=norm_prefix,
                scheme=raw.scheme.lower(),
                port=raw.port,
            ))
        except ValueError as e:
            log.error(f"skip invalid whitelist rule id={raw.id}: {e}")
    return compiled


class RuleCache:

    def __init__(self):
        self._cache: dict[str, list[CompiledRule]] = {}

    def get(self, backend_name: str) -> list[CompiledRule]:
        cached = self._cache.get(backend_name)
        if cached is not None:
            return cached
        return self._load_from_db(backend_name)

    def invalidate(self, backend_name: str | None = None) -> None:
        if backend_name is None:
            self._cache.clear()
        else:
            self._cache.pop(backend_name, None)

    def _load_from_db(self, backend_name: str) -> list[CompiledRule]:
        raw_rules: list[WhitelistRule] = []
        try:
            from src.domains.mgmt import public as _mg_wl2
            rows = _mg_wl2.engine_sandbox_whitelist_rows(backend_name)
            for row in rows:
                raw_rules.append(WhitelistRule(
                    id=row[0], backend_name=row[1], domain=row[2],
                    method=row[3], path_prefix=row[4], scheme=row[5], port=row[6],
                ))
        except Exception as e:
            log.error(f"load whitelist from DB failed: {e}")

        compiled = compile_rules(raw_rules)
        self._cache[backend_name] = compiled
        return compiled


# 全局实例——main.py 构造后注入 app.state。
# 向后兼容：模块级函数保留，内部委托全局 _rule_cache。
_rule_cache = RuleCache()


def get_compiled_rules(backend_name: str) -> list[CompiledRule] | None:
    return _rule_cache._cache.get(backend_name)


def set_compiled_rules(backend_name: str, rules: list[CompiledRule]) -> None:
    _rule_cache._cache[backend_name] = rules


def invalidate_cache(backend_name: str | None = None) -> None:
    _rule_cache.invalidate(backend_name)


def load_rules_from_db(backend_name: str) -> list[CompiledRule]:
    return _rule_cache._load_from_db(backend_name)


def get_rules(backend_name: str) -> list[CompiledRule]:
    return _rule_cache.get(backend_name)
