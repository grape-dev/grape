
import ast
import functools
import os
import sys

import src

ROOT = os.path.abspath(os.path.join(os.path.dirname(src.__file__), ".."))
SRC_ROOT = os.path.join(ROOT, "src")


def _module_file(dotted: str):
    parts = dotted.split(".")
    if parts[0] != "src" or len(parts) < 2:
        return None
    rel = os.path.join(*parts[1:])
    for cand in (os.path.join(SRC_ROOT, rel + ".py"), os.path.join(SRC_ROOT, rel, "__init__.py")):
        if os.path.isfile(cand):
            return cand
    return None


@functools.lru_cache(maxsize=4096)
def _parse(path: str) -> ast.AST:
    return ast.parse(open(path, encoding="utf-8").read(), filename=path)


def _alias_shim_target(tree: ast.AST):
    impl_binding = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname and a.name.startswith("src"):
                    impl_binding[a.asname] = a.name
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
            continue
        t = node.targets[0]
        if (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Attribute)
                and t.value.attr == "modules"
                and isinstance(t.slice, ast.Name) and t.slice.id == "__name__"
                and isinstance(node.value, ast.Name)
                and node.value.id in impl_binding):
            return impl_binding[node.value.id]
    return None


def _top_level_names(tree: ast.AST) -> set:

    def walk_body(body, out):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(node.name)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        out.add(t.id)
                    elif isinstance(t, (ast.Tuple, ast.List)):
                        for e in t.elts:
                            if isinstance(e, ast.Name):
                                out.add(e.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                out.add(node.target.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    out.add(a.asname or a.name.split(".")[0])
            elif isinstance(node, (ast.If, ast.Try)):
                containers = [node.body, getattr(node, "orelse", []), getattr(node, "finalbody", [])]
                for h in getattr(node, "handlers", []):
                    containers.append(h.body)
                for b in containers:
                    walk_body(b, out)
            elif isinstance(node, ast.With):
                walk_body(node.body, out)

    out: set = set()
    walk_body(tree.body, out)
    return out


@functools.lru_cache(maxsize=4096)
def _module_names(dotted: str, _depth: int = 0) -> tuple[set, bool]:
    path = _module_file(dotted)
    if path is None:
        return set(), dotted.count(".") >= 1 and dotted.endswith("__init__")
    tree = _parse(path)
    if _depth < 4:
        shim = _alias_shim_target(tree)
        if shim:
            return _module_names(shim, _depth + 1)
    return _top_level_names(tree), path.endswith("__init__.py")




_BASELINE_KNOWN_VIOLATIONS = frozenset({
    "src/domains/insight/observability/master_usage.py: "
    "cannot import name 'UsageCollector' from 'src.domains.runtime.public'",
    "src/domains/runtime/storage/plugin_sync.py: "
    "cannot import name 'plugin_key' from 'src.domains.runtime.storage'",
    "src/domains/mgmt/admin/platform_cards/service.py: "
    "cannot import name 'PlatformCardError' from 'src.domains.runtime.public'",
    "src/domains/mgmt/plugin_tester/runner.py: "
    "cannot import name 'plugin_l0' from 'src.api'",
    "src/domains/mgmt/plugin_tester/runner.py: "
    "import target module missing: src.api.plugin_l0",
    "src/domains/mgmt/routes/repos.py: "
    "cannot import name 'VcsApiClient' from 'src.domains.runtime.public'",
    "src/domains/mgmt/routes/scenes.py: "
    "cannot import name 'VcsApiClient' from 'src.domains.runtime.public'",
    "src/domains/runtime/engine/plugin_negotiation.py: "
    "import target module missing: src.api.plugin_market",
    "src/domains/runtime/routes/events.py: "
    "import target module missing: src.kernel.storage",
    "src/domains/runtime/routes/events.py: "
    "cannot import name 'detect_and_mark_expired' from 'src.kernel.token_service'",
    "src/domains/mgmt/plugin_market/l0_entry.py: "
    "import target module missing: src.api.plugin_security",
    "src/domains/mgmt/routes/im.py: "
    "import target module missing: src.auth",
    "src/domains/mgmt/routes/templates.py: "
    "cannot import name 'VcsApiClient' from 'src.domains.runtime.public'",
    "src/api/deps.py: "
    "import target module missing: src.domains.mgmt.user.grape_account_db",
})


def _filter_baseline(problems: list, path: str) -> list:
    rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
    return [p for p in problems
            if f"{rel}: {p}" not in _BASELINE_KNOWN_VIOLATIONS]


def _iter_src_imports():
    for base, _dirs, files in os.walk(SRC_ROOT):
        if "__pycache__" in base:
            continue
        for f in sorted(files):
            if not f.endswith(".py"):
                continue
            path = os.path.join(base, f)
            try:
                tree = _parse(path)
            except SyntaxError:
                continue
            pkg_parts = os.path.relpath(os.path.dirname(path), ROOT).replace(os.sep, ".").split(".")
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    yield path, pkg_parts, node


def _resolve_dotted(path, pkg_parts, node):
    if node.level == 0:
        dotted = node.module or ""
    else:
        if node.level > len(pkg_parts):
            return None
        base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
        tail = (node.module or "").split(".") if node.module else []
        dotted = ".".join(base + tail)
    if not dotted or not dotted.startswith("src"):
        return None
    return dotted


def _collect_from_import_problems() -> list:
    problems = []
    for path, pkg_parts, node in _iter_src_imports():
        if not isinstance(node, ast.ImportFrom):
            continue
        if not (node.module or "").startswith("src") and node.level == 0:
            continue
        if node.module == "src" and node.level == 0:
            continue
        dotted = _resolve_dotted(path, pkg_parts, node)
        if dotted is None:
            continue
        file_problems = []
        if _module_file(dotted) is None:
            file_problems.append(f"import target module missing: {dotted}")
        else:
            names, is_pkg = _module_names(dotted)
            for a in node.names:
                if a.name == "*":
                    continue
                if is_pkg and _module_file(f"{dotted}.{a.name}") is not None:
                    continue
                if a.name not in names:
                    file_problems.append(f"cannot import name '{a.name}' from '{dotted}'")
        problems.extend(_filter_baseline(file_problems, path))
    return problems


def test_from_src_imports_resolve_module_and_symbols():
    problems = _collect_from_import_problems()
    assert not problems, "导入符号完整性违规（Issue #3414 防回归）:\n" + "\n".join(problems[:80])


def test_try_wrapped_src_import_is_checked(tmp_path, monkeypatch):
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "target.py").write_text("KNOWN = 1\n", encoding="utf-8")
    (pkg / "caller.py").write_text(
        "try:\n"
        "    from src.demo.target import MISSING_SYMBOL\n"
        "except Exception:\n"
        "    pass\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", str(tmp_path / "src"))

    problems = _collect_from_import_problems()
    assert any("MISSING_SYMBOL" in p for p in problems), \
        f"try 包裹的缺符号导入未被门禁拦截（Issue #4423 回归）: {problems!r}"


def test_from_src_root_imports_resolve_alias_or_submodule():
    problems = []
    for path, _pkg, node in _iter_src_imports():
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module != "src":
            continue
        for a in node.names:
            if a.name == "*":
                continue
            if _module_file(f"src.{a.name}") is not None:
                continue
            if a.name in dir(src) or f"src.{a.name}" in src.LEGACY_MODULE_ALIASES:
                continue
            problems.append(f"{path}: 'from src import {a.name}' 无法解析（非模块/非别名）")
    assert not problems, "\n".join(problems[:40])


def test_import_src_modules_resolve_files():
    problems = []
    for path, _pkg, node in _iter_src_imports():
        if not isinstance(node, ast.Import):
            continue
        for a in node.names:
            if not a.name.startswith("src"):
                continue
            if _module_file(a.name) is None:
                problems.append(f"{path}: imported module missing: {a.name}")
    assert not problems, "\n".join(problems[:40])
