#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

LIB_FUNCS: dict[str, str] = {
    "mgmt_lib": "mgmt",
    "runtime_lib": "runtime",
    "insight_lib": "insight",
}

IMPORT_SUFFIX = "kernel.domain_read"

NAMED_QUERY_ATTRS: frozenset[str] = frozenset({"read_one", "read_all"})

QUERY_REGISTRY_ATTR = "_READ_QUERIES"

PROBE_NAMES = {"available"}

_SKIP_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

KIND_ATTR = "attr"
KIND_QUERY = "query"
KIND_DYNAMIC = "dynamic_query"


@dataclass(frozen=True)
class LibUsage:

    file: str
    line: int
    domain: str
    kind: str
    name: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"file": self.file, "line": self.line, "domain": self.domain,
                "kind": self.kind, "name": self.name}


@dataclass
class DomainRegistry:
    """目标域 `public` 模块的登记面。

    `functions` 只收公共**可调用**对象，但跨域读不只用函数：`insight_public.USAGE_DETAIL_COLS`
    这类「列名元组」同样是 public 模块对外承诺的一部分（它还在 `__all__` 里）。若登记面只认
    callable，调用方一读常量就被判成「未登记函数」——门禁从此在 main 上恒红。故登记面拆成
    `functions`（可调用）+ `constants`（公共数据常量），判决看两者并集 `names`。
    """

    functions: set[str] = field(default_factory=set)
    queries: set[str] = field(default_factory=set)
    constants: set[str] = field(default_factory=set)

    @property
    def names(self) -> set[str]:
        return self.functions | self.constants


@dataclass
class DomainReport:

    domain: str
    names: set[str] = field(default_factory=set)
    queries: set[str] = field(default_factory=set)
    dynamic: list[LibUsage] = field(default_factory=list)
    registry: DomainRegistry | None = None

    @property
    def unregistered_names(self) -> set[str]:
        if self.registry is None:
            return set(self.names)
        return self.names - self.registry.names

    @property
    def unregistered_queries(self) -> set[str]:
        if self.registry is None:
            return set(self.queries)
        return self.queries - self.registry.queries

    @property
    def ok(self) -> bool:
        return (self.registry is not None
                and not self.unregistered_names
                and not self.unregistered_queries
                and not self.dynamic)


def _scope_nodes(body: Sequence[ast.stmt]):
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, _SKIP_NODES):
            continue
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SKIP_NODES):
                continue
            stack.append(child)


def _iter_scope_bodies(tree: ast.AST):
    yield getattr(tree, "body", [])
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.body


def _lib_aliases(tree: ast.AST) -> tuple[dict[str, str], bool]:
    aliases: dict[str, str] = {}
    has_public = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if (node.module or "").endswith(IMPORT_SUFFIX):
            for alias in node.names:
                domain = LIB_FUNCS.get(alias.name)
                if domain:
                    aliases[alias.asname or alias.name] = domain
        elif _public_module_domain(node):
            has_public = True
    return aliases, has_public


def _public_module_domain(node: ast.ImportFrom) -> str | None:
    module = node.module or ""
    bare = module[len("src."):] if module.startswith("src.") else module
    if not bare.startswith("domains."):
        return None
    parts = bare.split(".")
    if len(parts) == 2 and parts[1] and any(a.name == "public" for a in node.names):
        return parts[1]
    return None


def _module_aliases_from(node: ast.ImportFrom) -> dict[str, str]:
    domain = _public_module_domain(node)
    if domain is None:
        return {}
    return {(a.asname or a.name): domain for a in node.names if a.name == "public"}


def _module_aliases(nodes: Sequence[ast.AST]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            aliases.update(_module_aliases_from(node))
    return aliases


def _local_targets(nodes: Sequence[ast.AST]) -> set[str]:
    targets: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign):
            bound: Sequence[ast.AST | None] = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            bound = (node.target,)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            bound = (node.target,)
        elif isinstance(node, ast.With):
            bound = [item.optional_vars for item in node.items]
        else:
            continue
        for target in bound:
            stack: list[ast.AST] = [target] if target is not None else []
            while stack:
                current = stack.pop()
                if isinstance(current, ast.Name):
                    targets.add(current.id)
                elif isinstance(current, (ast.Tuple, ast.List)):
                    stack.extend(current.elts)
                elif isinstance(current, ast.Starred):
                    stack.append(current.value)
    return targets


def _alias_only_domain(expr: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id)
    if isinstance(expr, ast.IfExp):
        return _alias_only_domain(expr.body, aliases) or _alias_only_domain(expr.orelse, aliases)
    return None


def _scope_aliases(nodes: Sequence[ast.AST], inherited: dict[str, str]) -> dict[str, str]:
    aliases = {**inherited, **_module_aliases(nodes)}
    if not aliases:
        return {}
    shadowed = _local_targets(nodes)
    return {name: domain for name, domain in aliases.items() if name not in shadowed}


def _factory_domains(module_nodes: Sequence[ast.AST],
                     module_aliases: dict[str, str]) -> dict[str, str]:
    factories: dict[str, str] = {}
    for node in module_nodes:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes = list(_scope_nodes(node.body))
        scope = _scope_aliases(nodes, module_aliases)
        if not scope:
            continue
        for stmt in nodes:
            if not isinstance(stmt, ast.Return) or stmt.value is None:
                continue
            domain = _alias_only_domain(stmt.value, scope)
            if domain:
                factories[node.name] = domain
                break
    return factories


def _call_domain(node: ast.AST | None, aliases: dict[str, str],
                 factories: dict[str, str] | None) -> str | None:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
        return None
    if node.func.id in aliases:
        return aliases[node.func.id]
    return (factories or {}).get(node.func.id)


def _handle_vars(nodes: Sequence[ast.AST], aliases: dict[str, str],
                 factories: dict[str, str] | None = None) -> dict[str, str]:
    handles: dict[str, str] = {}
    for node in nodes:
        targets: Sequence[ast.AST] = ()
        value: ast.AST | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = (node.target,), node.value
        domain = _call_domain(value, aliases, factories)
        if not domain:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                handles[target.id] = domain
    return handles


def _resolve_lib_expr(node: ast.AST, handles: dict[str, str], aliases: dict[str, str],
                      factories: dict[str, str] | None = None) -> str | None:
    if isinstance(node, ast.Name):
        if node.id in handles:
            return handles[node.id]
        return aliases.get(node.id)
    return _call_domain(node, aliases, factories)


def collect_usage(source: str, filename: str) -> list[LibUsage]:
    tree = ast.parse(source, filename=filename)
    lib_aliases, has_public_import = _lib_aliases(tree)
    if not lib_aliases and not has_public_import:
        return []
    module_nodes = list(_scope_nodes(getattr(tree, "body", [])))
    module_aliases = _scope_aliases(module_nodes, {})
    factories = (_factory_domains(getattr(tree, "body", []), module_aliases)
                 if has_public_import else {})

    seen: set[tuple[int, str, str, str]] = set()
    usage: list[LibUsage] = []

    def _add(u: LibUsage) -> None:
        key = (u.line, u.kind, u.name, u.domain)
        if key in seen:
            return
        seen.add(key)
        usage.append(u)

    for scope_body in _iter_scope_bodies(tree):
        nodes = list(_scope_nodes(scope_body))
        if not nodes:
            continue
        aliases = {**lib_aliases, **_scope_aliases(nodes, module_aliases)}
        handles = _handle_vars(nodes, aliases, factories)

        named_query_funcs: set[int] = set()
        for node in nodes:
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in NAMED_QUERY_ATTRS
                    and _resolve_lib_expr(node.func.value, handles, aliases, factories)):
                named_query_funcs.add(id(node.func))
                domain = _resolve_lib_expr(node.func.value, handles, aliases, factories)
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    _add(LibUsage(filename, node.lineno, domain or "", KIND_QUERY, first.value))
                else:
                    _add(LibUsage(filename, node.lineno, domain or "", KIND_DYNAMIC))

        for node in nodes:
            if not isinstance(node, ast.Attribute) or id(node) in named_query_funcs:
                continue
            if node.attr in PROBE_NAMES:
                continue
            domain = _resolve_lib_expr(node.value, handles, aliases, factories)
            if domain:
                _add(LibUsage(filename, node.lineno, domain, KIND_ATTR, node.attr))

    return sorted(usage, key=lambda u: (u.line, u.kind, u.name, u.domain))


def collect_registry(domain: str) -> DomainRegistry | None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        module = importlib.import_module(f"src.domains.{domain}.public")
    except ModuleNotFoundError:
        return None
    public = {
        name: value for name, value in vars(module).items()
        if not name.startswith("_") and not inspect.ismodule(value)
    }
    functions = {name for name, value in public.items() if callable(value)} - PROBE_NAMES
    # 公共数据常量（列名元组、能力表字典等）也是登记面的一部分：调用方按属性读它
    # 和调函数没有区别，登记面若不收就会把合法用法判成漂移。
    constants = {name for name, value in public.items() if not callable(value)} - PROBE_NAMES
    _lazy_attrs = getattr(module, "_LAZY_CLASS_ATTRS", None)
    if isinstance(_lazy_attrs, dict):
        functions |= {str(name) for name in _lazy_attrs if not str(name).startswith("_")}
    queries = getattr(module, QUERY_REGISTRY_ATTR, None)
    return DomainRegistry(
        functions=functions,
        queries=set(queries) if isinstance(queries, dict) else set(),
        constants=constants,
    )


def iter_source_files(paths: list[Path]):
    for path in paths:
        if path.is_file():
            if path.suffix == ".py":
                yield path
            continue
        for child in sorted(path.rglob("*.py")):
            parts = set(child.parts)
            if "__pycache__" in parts or {".venv", "venv", "node_modules"} & parts:
                continue
            yield child


def check(paths: list[Path],
          *,
          registry: dict[str, DomainRegistry | None] | None = None) -> list[DomainReport]:
    files = list(iter_source_files(paths))
    injected = registry is not None
    regs: dict[str, DomainRegistry | None] = dict(registry or {})

    reports: dict[str, DomainReport] = {}
    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            rel = str(path.relative_to(REPO_ROOT))
        except ValueError:
            rel = str(path)
        for usage in collect_usage(source, rel):
            report = reports.setdefault(usage.domain, DomainReport(usage.domain))
            if usage.kind == KIND_ATTR:
                report.names.add(usage.name)
            elif usage.kind == KIND_QUERY:
                report.queries.add(usage.name)
            else:
                report.dynamic.append(usage)

    for domain, report in reports.items():
        if not injected or domain not in regs:
            regs[domain] = collect_registry(domain)
        report.registry = regs.get(domain)

    return sorted(reports.values(), key=lambda r: r.domain)


def _render(reports: list[DomainReport], files_scanned: int) -> str:
    lines = [">>> lib query-name closure (A3)", f"    files scanned: {files_scanned}"]
    for report in reports:
        if report.registry is None:
            lines.append(f"    {report.domain}: {len(report.names) + len(report.queries)} used / "
                         f"registry missing → {'FAIL' if (report.names or report.queries) else 'N/A'}")
        else:
            verdict = "OK" if report.ok else "FAIL"
            lines.append(
                f"    {report.domain}: {len(report.names)} funcs + {len(report.queries)} named queries used / "
                f"{len(report.registry.functions)} funcs + {len(report.registry.constants)} consts "
                f"+ {len(report.registry.queries)} queries registered → {verdict}"
            )
        for name in sorted(report.unregistered_names):
            lines.append(f"      - unregistered function/attr: {name}")
        for name in sorted(report.unregistered_queries):
            lines.append(f"      - unregistered named query: {name}")
        for usage in report.dynamic:
            lines.append(f"      - dynamic query name (unverifiable): {usage.file}:{usage.line}")
    failed = [r for r in reports if not r.ok]
    lines.append(">>> PASS: 全部查询名已登记" if not failed else f">>> FAIL: {len(failed)} 个域未闭合")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A3 gate: lib query names must be registered")
    parser.add_argument("paths", nargs="*", default=["src"], help="待扫路径（默认 src/）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    argv_paths = args.paths or ["src"]
    targets = [p if p.is_absolute() else (REPO_ROOT / p) for p in map(Path, argv_paths)]
    files = list(iter_source_files(targets))
    if not files:
        print(f">>> FAIL: fail-closed，未扫到任何 .py 文件（{', '.join(argv_paths)}）")
        return 2

    reports = check(targets)
    if args.json:
        print(json.dumps({
            "files_scanned": len(files),
            "reports": [
                {
                    "domain": r.domain,
                    "functions_used": sorted(r.names),
                    "named_queries_used": sorted(r.queries),
                    "registry_present": r.registry is not None,
                    "unregistered_functions": sorted(r.unregistered_names),
                    "unregistered_queries": sorted(r.unregistered_queries),
                    "dynamic_queries": [u.as_dict() for u in r.dynamic],
                    "ok": r.ok,
                }
                for r in reports
            ],
            "ok": all(r.ok for r in reports) if reports else True,
        }, ensure_ascii=False, indent=2))
    else:
        print(_render(reports, len(files)))
    return 0 if all(r.ok for r in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())