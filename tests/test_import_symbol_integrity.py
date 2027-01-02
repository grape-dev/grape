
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


# 每个模块被 import 之后都会有的属性。门禁是**静态**扫描，看不到这些由导入机制自己
# 写进模块命名空间的名字，于是 `from x import __name__ as _orig` 这种合法写法
# （本仓 `src/api/a2a_dispatch.py` 就这么写）会被判成缺符号。
_IMPLICIT_MODULE_ATTRS = frozenset({
    "__name__", "__doc__", "__file__", "__spec__", "__loader__",
    "__package__", "__builtins__", "__cached__", "__dict__",
})

# `from X import *` 的跟随深度上限。本仓的再导出 shim 只有一层
# （api/pipeline_constants → kernel/pipeline_constants），留 4 层足够，
# 兼作环状再导出的终止条件。
_MAX_STAR_DEPTH = 4


def _declared_all(tree: ast.AST):
    """模块级 `__all__` 里的字符串常量；没定义（或不是字面量）返回 None。"""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            continue
        value = node.value
        if not isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            return None
        return [e.value for e in value.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return None


def _lazy_export_names(tree: ast.AST) -> set:
    """`__getattr__` + 惰性导出表暴露的名字。

    `src/domains/runtime/public/__init__.py` 为了不让 import 期就把整个 runtime 域拉
    起来，把符号写成一张表再配 `__getattr__` 解析：

        _LAZY_CLASS_ATTRS = {
            "VcsApiClient": ("src.domains.runtime.vcs.api_client", "VcsApiClient"),
            ...
        }

    这些名字在 AST 里既不是 import 的目标也不是赋值的名字，静态扫描看不见 —— 于是
    `from src.domains.runtime.public import VcsApiClient` 这类引用全被判成缺符号，
    运行时却完全正常。误报的代价不是「多几条日志」：它会把真缺陷挤出断言输出，
    最后没人再看这个门禁。

    判定刻意收紧到「模块里有 `__getattr__` 函数」+「整张表的键和值都是字面量、值是
    二元字符串元组」；普通配置字典不会被误当成导出表（有反向用例）。
    """
    if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "__getattr__"
               for n in tree.body):
        return set()
    out = set()
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)):
            continue
        if not any(isinstance(t, ast.Name) for t in node.targets):
            continue
        table = node.value
        if not table.keys:
            continue
        is_export_map = all(
            isinstance(k, ast.Constant) and isinstance(k.value, str)
            and isinstance(v, ast.Tuple) and len(v.elts) == 2
            and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in v.elts)
            for k, v in zip(table.keys, table.values))
        if is_export_map:
            out.update(k.value for k in table.keys)
    return out


def _resolve_star_module(node: ast.ImportFrom, dotted: str) -> str:
    """`from X import *` / `from .X import *` 里 X 的完整点号名。"""
    if node.level == 0:
        target = node.module or ""
        return target if target.startswith("src") else ""
    if not dotted:
        return ""
    path = _module_file(dotted)
    if path is not None and path.endswith("__init__.py"):
        package = dotted
    else:
        package = dotted.rsplit(".", 1)[0] if "." in dotted else ""
    parts = package.split(".") if package else []
    drop = node.level - 1
    if drop > len(parts):
        return ""
    tail = (node.module or "").split(".") if node.module else []
    target = ".".join(parts[: len(parts) - drop] + tail)
    return target if target.startswith("src") else ""


def _star_import_names(node: ast.ImportFrom, dotted: str, depth: int) -> set:
    """`from X import *` 实际导入了哪些名字。

    规则就是 Python 的规则：目标模块定义了 `__all__` 就取它，否则取所有不以 `_` 开头的
    名字。门禁此前把字面量 `*` 当成一个普通名字塞进集合，于是**再导出 shim 背后的符号
    永远解析不到**：`src/api/pipeline_constants.py` 全文只有一行

        from src.kernel.pipeline_constants import *  # noqa: F401,F403

    而它是 44 个常量的公共入口，几十个模块从这里取 `FAILED_ISSUE_STATUS` 之类，一次
    就贡献了 85 条误报 —— 87% 的输出是这个。

    代价要说清楚：星号导入本来就把符号集推迟到运行时，所以跟着走等于放宽了对 shim
    背后符号的校验。用两层限制兜住：只跟 `src.*`，并且深度封顶。
    """
    if depth >= _MAX_STAR_DEPTH:
        return set()
    target = _resolve_star_module(node, dotted)
    if not target:
        return set()
    target_path = _module_file(target)
    if target_path is None:
        return set()
    declared = _declared_all(_parse(target_path))
    if declared is not None:
        return set(declared)
    names, _is_pkg = _module_names(target, depth + 1)
    return {n for n in names if not n.startswith("_")}


def _top_level_names(tree: ast.AST, dotted: str = "", _depth: int = 0) -> set:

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
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name == "*":
                        out |= _star_import_names(node, dotted, _depth)
                    else:
                        out.add(a.asname or a.name.split(".")[0])
            elif isinstance(node, ast.Import):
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

    out: set = set(_IMPLICIT_MODULE_ATTRS) | _lazy_export_names(tree)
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
    return _top_level_names(tree, dotted, _depth), path.endswith("__init__.py")




# 只放「确认违规、但不在本次修改范围内」的存量债务。每一条都必须还能被复现——
# `test_baseline_entries_are_not_stale` 会逐条重算，不再复现就要求删掉。
#
# 原有 14 条里有 10 条早已失效（对应代码后来自己修好了，或者本来就是这个门禁的误报），
# 其中 3 条 VcsApiClient 和 `src/domains/runtime/public/__init__.py` 的惰性导出表是
# 同一件事：运行时能导入、静态扫描看不见。留着过期条目不是无害的死代码——基线按
# 「文件 + 问题文本」精确匹配来豁免，同一个文件后来真的再犯，门禁会静默放行。
_BASELINE_KNOWN_VIOLATIONS = frozenset({
    "src/domains/runtime/storage/plugin_sync.py: "
    "cannot import name 'plugin_key' from 'src.domains.runtime.storage'",
    "src/domains/mgmt/plugin_tester/runner.py: "
    "cannot import name 'plugin_l0' from 'src.api'",
    "src/domains/runtime/routes/events.py: "
    "cannot import name 'detect_and_mark_expired' from 'src.kernel.token_service'",
    "src/api/deps.py: "
    "import target module missing: src.domains.mgmt.user.grape_account_db",
})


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


def _iter_problems():
    """逐条产出 `(相对路径, 问题描述)`，**不过滤基线**。"""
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
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        if _module_file(dotted) is None:
            yield rel, f"import target module missing: {dotted}"
            continue
        names, is_pkg = _module_names(dotted)
        for a in node.names:
            if a.name == "*":
                continue
            if is_pkg and _module_file(f"{dotted}.{a.name}") is not None:
                continue
            if a.name not in names:
                yield rel, f"cannot import name '{a.name}' from '{dotted}'"


def _collect_from_import_problems() -> list:
    return [p for rel, p in _iter_problems()
            if f"{rel}: {p}" not in _BASELINE_KNOWN_VIOLATIONS]


def test_from_src_imports_resolve_module_and_symbols():
    problems = _collect_from_import_problems()
    shown = 80
    # 这个门禁的误报是**成片**的：一个聚合出口的写法不对，几十个使用方一起红。
    # 而断言只印前 80 条，真缺陷通常排在后面，正好被截断——「红了但看不出问题在哪」
    # 于是变成常态。所以剩余条数必须写出来。
    tail = (f"\n... 共 {len(problems)} 条，仅显示前 {shown} 条。"
            f"被截断的部分同样要修，别当成只有这些。" if len(problems) > shown else "")
    assert not problems, (
        f"导入符号完整性违规（Issue #3414 防回归），共 {len(problems)} 条:\n"
        + "\n".join(problems[:shown]) + tail)


def test_baseline_entries_are_not_stale():
    """基线里的每一条都必须还能复现。

    基线按「文件 + 问题文本」精确匹配来豁免。一条已经不再复现的旧条目不是死代码，
    而是一把随时会打开的后门：同一个文件后来真的再犯同样的错，门禁会静默通过。
    所以过期条目要在同一次提交里删掉，而不是留给下一个人考古。
    """
    real = {f"{rel}: {p}" for rel, p in _iter_problems()}
    stale = sorted(_BASELINE_KNOWN_VIOLATIONS - real)
    assert not stale, (
        "以下基线条目已经不再复现，请从 _BASELINE_KNOWN_VIOLATIONS 删除：\n"
        + "\n".join(stale))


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


def test_star_reexport_shim_symbols_are_visible(tmp_path, monkeypatch):
    """`from X import *` 再导出的符号必须能被静态解析。

    `src/api/pipeline_constants.py` 全文就是一行 `from src.kernel.pipeline_constants
    import *`，而它是几十个模块取 `FAILED_ISSUE_STATUS` 之类常量的公共入口。门禁此前
    把字面量 `*` 当成一个普通名字塞进集合，于是一口气报 85 条「cannot import name」，
    占全部输出 87%，真缺陷被挤到看不见。
    """
    impl = tmp_path / "src" / "demo_star_impl"
    impl.mkdir(parents=True)
    (impl / "__init__.py").write_text("", encoding="utf-8")
    (impl / "constants.py").write_text(
        "FAILED = 'failed'\n_PUBLIC_EXCLUDED = 'x'\n\ndef helper():\n    return 1\n",
        encoding="utf-8")
    shim = tmp_path / "src" / "demo_star_shim"
    shim.mkdir(parents=True)
    (shim / "__init__.py").write_text(
        "from src.demo_star_impl.constants import *\n", encoding="utf-8")
    probe = tmp_path / "src" / "demo_star_probe"
    probe.mkdir(parents=True)
    (probe / "__init__.py").write_text("", encoding="utf-8")
    (probe / "caller.py").write_text(
        "from src.demo_star_shim import FAILED, helper, _PUBLIC_EXCLUDED\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", str(tmp_path / "src"))

    problems = _collect_from_import_problems()
    # 星号导入带过来的公开名不该报；下划线开头的照样要报 —— 否则门禁等于放弃校验。
    assert not any("FAILED" in p for p in problems), f"星号再导出被误判: {problems!r}"
    assert not any("helper" in p for p in problems), f"星号再导出被误判: {problems!r}"
    assert any("_PUBLIC_EXCLUDED" in p for p in problems), (
        f"下划线名字不该被 import * 带出来，门禁漏了: {problems!r}")


def test_star_reexport_honours_dunder_all(tmp_path, monkeypatch):
    """目标模块定义 `__all__` 时，`import *` 只带它列出的名字。"""
    impl = tmp_path / "src" / "demo_all_impl"
    impl.mkdir(parents=True)
    (impl / "__init__.py").write_text("", encoding="utf-8")
    (impl / "constants.py").write_text(
        "__all__ = ['LISTED']\nLISTED = 1\nUNLISTED = 2\n", encoding="utf-8")
    shim = tmp_path / "src" / "demo_all_shim"
    shim.mkdir(parents=True)
    (shim / "__init__.py").write_text(
        "from src.demo_all_impl.constants import *\n", encoding="utf-8")
    probe = tmp_path / "src" / "demo_all_probe"
    probe.mkdir(parents=True)
    (probe / "__init__.py").write_text("", encoding="utf-8")
    (probe / "caller.py").write_text(
        "from src.demo_all_shim import LISTED, UNLISTED\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", str(tmp_path / "src"))

    problems = _collect_from_import_problems()
    assert not any("'LISTED'" in p for p in problems)
    assert any("'UNLISTED'" in p for p in problems), (
        f"__all__ 之外的符号不该被 import * 带出来: {problems!r}")


def test_lazy_export_table_and_module_dunders_are_visible(tmp_path, monkeypatch):
    """惰性导出表里的名字、以及模块自带的 dunder，都不该被判成缺符号。

    `src/domains/runtime/public/__init__.py` 就是这么写的：

        _LAZY_CLASS_ATTRS = {"VcsApiClient": ("...vcs.api_client", "VcsApiClient"), ...}
        def __getattr__(name): ...

    运行时 `from src.domains.runtime.public import VcsApiClient` 完全正常，静态扫描
    却报缺符号。
    """
    exports = tmp_path / "src" / "demo_exports"
    exports.mkdir(parents=True)
    (exports / "__init__.py").write_text(
        '_EXPORTS = {"Thing": ("src.demo_exports.impl", "Thing")}\n'
        "\n"
        "def __getattr__(name):\n"
        "    module, attr = _EXPORTS[name]\n"
        "    return getattr(__import__(module, fromlist=[attr]), attr)\n",
        encoding="utf-8")
    (exports / "impl.py").write_text("class Thing:\n    pass\n", encoding="utf-8")
    probe = tmp_path / "src" / "demo_probe"
    probe.mkdir(parents=True)
    (probe / "__init__.py").write_text("", encoding="utf-8")
    (probe / "caller.py").write_text(
        "from src.demo_exports import Thing\n"
        "from src.demo_exports.impl import __name__ as _orig\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", str(tmp_path / "src"))

    problems = _collect_from_import_problems()
    assert not problems, f"惰性导出表 / dunder 被误判成缺符号: {problems!r}"


def test_dict_without_getattr_is_not_treated_as_export_table(tmp_path, monkeypatch):
    """没有 `__getattr__` 的普通字典不能被当成导出表，否则门禁会成片漏报。"""
    plain = tmp_path / "src" / "demo_plain"
    plain.mkdir(parents=True)
    (plain / "__init__.py").write_text(
        '_CFG = {"Cache": ("a", "b")}\n', encoding="utf-8")
    probe = tmp_path / "src" / "demo_probe_plain"
    probe.mkdir(parents=True)
    (probe / "__init__.py").write_text("", encoding="utf-8")
    (probe / "caller.py").write_text(
        "from src.demo_plain import Cache\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", str(tmp_path / "src"))

    problems = _collect_from_import_problems()
    assert any("Cache" in p for p in problems), (
        f"普通配置字典被误当成导出表，缺符号被放行: {problems!r}")
