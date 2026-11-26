"""Issue #3414：全仓导入符号完整性冒烟（「cannot import name ...」类缺陷防回归）。

背景：自部署机 engine_model.py 陈旧/部分升级缺 ``detect_engine_model``，调用方
``settings._attach_engine_models`` 的 public 门面 from-import 可能把 ImportError 变成
/api/settings/agent-runtimes 500 → 引擎绑定/派单链路整体断裂（新任务永久 queued）。
历史同类（#2706/#2812/#2292/#1657 移植漏段）均为「模块存在但缺符号 / 缺模块」的
导入齐套性缺陷，逐文件补漏无法根治——本测试用 AST 静态扫描一次性守卫：

对 src/**/*.py 的每个 import（**含 try 包裹的导入**，Issue #4423 收紧）：
1. ``from src.x.y import a, b`` → 目标模块文件必须存在，且 a/b 必须在目标模块
   顶层命名空间有定义（含别名 shim 模块：``sys.modules[__name__] = _impl`` 时
   递归解析到 canonical 实现）；
2. ``from src import a`` → a 或是 src/ 下真实模块文件，或是 src/__init__.py
   LEGACY_MODULE_ALIASES 登记的别名（懒加载 shim，运行期由 meta_path 解析）；
3. ``import src.x.y`` → 目标模块文件必须存在。

Issue #4423（收紧口径）：此前 ``try.body`` 内的导入一律当「故意降级」跳过——而
``direct_executor`` 恰好在函数体 ``try`` 里 ``from ...agent import _build_qa_delivery_env``，
被导入的符号全仓不存在 → 100% ImportError 被 ``except Exception`` 吞成一条 WARNING，
QA 交付环境整整一代没注入、门禁静默降级（Issue #4423）。被宽 except 包裹的**缺失符号**
不是降级设计，是编译期就该发现的缺陷，因此 ``src.*`` 导入无论是否在 ``try`` 内都校验。
存量违规（既有代码里真实存在的可选依赖缺失）按 ``_BASELINE_KNOWN_VIOLATIONS`` 逐条登记，
新回归即红；非 ``src`` 目标（可选第三方依赖，如 ``import yaml``）不在本测试检查范围。

相对导入（from . / from .. import）按文件位置解析为绝对 src 路径后同规则校验。
"""

import ast
import functools
import os
import sys

import src

ROOT = os.path.abspath(os.path.join(os.path.dirname(src.__file__), ".."))
SRC_ROOT = os.path.join(ROOT, "src")


def _module_file(dotted: str):
    """src.x.y → src/x/y.py 或 src/x/y/__init__.py；存在返回路径，否则 None。"""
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
    """识别别名 shim 模块：``import src.x as _impl`` + ``sys.modules[__name__] = _impl``。

    返回 canonical 模块的 dotted 名（如 "src.kernel.time_utils"），非 shim 返回 None。
    """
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
    """模块顶层命名空间可见名（含 if/try 分支内定义；不含函数/类体内局部名）。"""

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
    """返回 (顶层符号集, 是否包)；shim 模块递归解析 canonical 目标。"""
    path = _module_file(dotted)
    if path is None:
        return set(), dotted.count(".") >= 1 and dotted.endswith("__init__")
    tree = _parse(path)
    if _depth < 4:
        shim = _alias_shim_target(tree)
        if shim:
            return _module_names(shim, _depth + 1)
    return _top_level_names(tree), path.endswith("__init__.py")


# Issue #4423：``try.body`` 内的导入不再整体豁免（旧口径见 issue #3414 的 _mark_guarded）。
# 带 ``except Exception`` 的缺失 ``src.*`` 符号正是最贵的缺陷形态：
# direct_executor 函数体 ``try: from ...agent import _build_qa_delivery_env`` 导入了一个
# 全仓不存在的符号 → 100% ImportError 被吞成一条 WARNING，QA 交付环境从未注入、
# 交付基线门禁静默降级。缺失符号是编译期缺陷，不是「故意降级」，因此两个检查函数
# 都不再按「是否被 try 包裹」过滤。


# Issue #3414 rebase 基线豁免（共 **14** 项，临时豁免）：weekly-mys（arch-weekly-11
# 刷新）上**存量**的导入齐套性缺陷——与本 Issue 改动无关（本 PR 未触碰这些文件），
# 修复归后续 Issue；登记在此避免冒烟在当前基线上必然红卡住本 PR，同时保持对新回归
# 的拦截力。新代码出现同类问题时**不得**往此表追加，应修导入本身；后续 Issue 修完
# 后请同步删除对应条目。
#
# Issue #4423（门禁收紧后的存量面）：后 7 项是「一直被 try/except 包裹、旧口径整体跳过
# 所以从未上报」的存量违规——收紧后必须显式登记，否则门禁一上就红在本 Issue 名下。
# 它们与本次改动无关（文件均未改动），但**不再无条件豁免**：任何新增（含新增 try 包裹）
# 的缺符号导入都会直接让本测件红。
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
    # ---- Issue #4423 收紧后才可见的存量违规（原被 try.body 豁免跳过）----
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
                continue  # 语法坏文件由编译守卫负责
            pkg_parts = os.path.relpath(os.path.dirname(path), ROOT).replace(os.sep, ".").split(".")
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    yield path, pkg_parts, node


def _resolve_dotted(path, pkg_parts, node):
    """ImportFrom node → 绝对 dotted 目标（相对导入按文件位置解析）；非 src 返回 None。"""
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
    """``from src... import sym`` 违规清单（模块缺失 / 符号未定义），已过基线豁免。

    Issue #4423：``try.body`` 内的导入同样纳入检查——缺符号被宽 except 吞掉是缺陷，
    不是「故意降级」。拆分出来是为了让回归用例可以直接对合成树上跑同一判据。
    """
    problems = []
    for path, pkg_parts, node in _iter_src_imports():
        if not isinstance(node, ast.ImportFrom):
            continue
        if not (node.module or "").startswith("src") and node.level == 0:
            continue
        if node.module == "src" and node.level == 0:
            continue  # 「from src import x」由 test_from_src_root_imports_resolve_alias_or_submodule 覆盖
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
                    continue  # 子模块导入
                if a.name not in names:
                    file_problems.append(f"cannot import name '{a.name}' from '{dotted}'")
        problems.extend(_filter_baseline(file_problems, path))
    return problems


def test_from_src_imports_resolve_module_and_symbols():
    """``from src... import sym``：模块文件存在且 sym 已定义（含 try 包裹的导入）。"""
    problems = _collect_from_import_problems()
    assert not problems, "导入符号完整性违规（Issue #3414 防回归）:\n" + "\n".join(problems[:80])


def test_try_wrapped_src_import_is_checked(tmp_path, monkeypatch):
    """Issue #4423 回归：``try`` 包裹的缺符号 ``src.*`` 导入必须被门禁抓到。

    旧口径（_mark_guarded）把 ``try.body`` 内的导入整条跳过，于是 direct_executor 里
    ``try: from ...agent import _build_qa_delivery_env``（符号全仓不存在）一年未被发现。
    """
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
    """``from src import x``：x 须是 src/ 下模块或 LEGACY_MODULE_ALIASES 登记别名。"""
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
    """``import src.x.y``：目标模块文件必须存在（含 try 包裹的导入，Issue #4423）。"""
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
