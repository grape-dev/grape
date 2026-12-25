import ast
import os
import re

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
_ROOT = os.path.dirname(_SRC)

def _discover_toplevel_vcs_importers():
    roots = [os.path.join(_ROOT, "src", "domains", "runtime"),
             os.path.join(_ROOT, "src", "api"),
             os.path.join(_ROOT, "src", "kernel")]
    found = []
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            if "__pycache__" in dirpath:
                continue
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, fn), _ROOT)
                if _module_toplevel_vcs_imports(rel):
                    found.append(rel)
    return found


_CLOSURE_MODULES_USING_VCS: list = []


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _module_toplevel_vcs_imports(rel_path):
    src = _read(rel_path)
    tree = ast.parse(src)
    hits = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and (
            node.module == "src.domains.runtime.vcs" or node.module.startswith("src.domains.runtime.vcs.")
        ):
            hits.append(f"line {node.lineno}: from {node.module} import ...")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "src.domains.runtime.vcs" or a.name.startswith("src.domains.runtime.vcs."):
                    hits.append(f"line {node.lineno}: import {a.name}")
    return hits


def _load_release_pack():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "release_pack", os.path.join(_ROOT, "scripts", "release_pack.py"))
    assert spec and spec.loader, "release_pack.py 装载失败"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWorkerPkgClosure:
    def test_manifest_contains_vcs(self):
        from src.kernel.worker_package import MANIFEST
        assert "src/domains/runtime/vcs/" in MANIFEST, (
            "MANIFEST 缺 src/domains/runtime/vcs/ —— domains/runtime/engine/service.py + api/session_store.py "
            "顶层 import src.domains.runtime.vcs，缺目录则 worker agent 启动即 ModuleNotFoundError"
            "（D84 事故回潮）"
        )

    def test_release_pack_tools_closure_contains_vcs(self):
        rp = _load_release_pack()
        files = rp.tools_manifest_files()
        assert "src/domains/runtime/vcs/" in files, (
            "release_pack tools 闭包缺 src/domains/runtime/vcs/ —— 与 worker_package.MANIFEST 漂移，"
            "release 包 worker 会缺 src.domains.runtime.vcs"
        )

    def test_release_pack_loop_handles_directories(self):
        src = _read(os.path.join("scripts", "release_pack.py"))
        rp = _load_release_pack()
        has_dir_item = any(x.endswith("/") for x in rp.tools_manifest_files())
        if not has_dir_item:
            return
        loop = src[src.index("for f in tools_manifest_files"):] if "for f in tools_manifest_files" in src else src[src.index("for f in manifest_files"):]
        loop = loop[: loop.find("# 整目录")] if "# 整目录" in loop else loop
        assert "os.path.isdir" in loop, (
            "manifest_files 含目录项但取项循环只处理 isfile —— 目录项被静默跳过"
            "（D84 假绿回潮：release 包缺目录、守卫却绿）"
        )

    def test_release_pack_closure_aligned_with_manifest(self):
        import ast as _ast
        from src.kernel.worker_package import MANIFEST
        rp = _load_release_pack()
        rp_items = set(rp.tools_manifest_files())
        assert rp_items, "release_pack.py tools_manifest_files() 派生为空"
        norm = lambda s: s.rstrip("/")
        man = {norm(x) for x in MANIFEST if x != "requirements-worker.txt"}
        rp_set = {norm(x) for x in rp_items}
        missing = man - rp_set
        assert not missing, (
            f"release_pack tools 闭包缺 MANIFEST 项（基线 a7cf5ffc4 漂移形态回潮）: {sorted(missing)}"
        )
        extra = rp_set - man
        assert not extra, (
            f"release_pack tools 闭包有 MANIFEST 无的项（对齐 event_archive 先例：停写即移除）: {sorted(extra)}"
        )

    def test_closure_toplevel_vcs_import_face_covered(self):
        from src.kernel.worker_package import MANIFEST
        if "src/domains/runtime/vcs/" in MANIFEST:
            return
        offenders = []
        for rel in _discover_toplevel_vcs_importers():
            hits = _module_toplevel_vcs_imports(rel)
            if hits:
                offenders.append(f"{rel}: {hits}")
        assert not offenders, (
            f"worker 闭包模块顶层 import src.domains.runtime.vcs 但 MANIFEST 无 src/domains/runtime/vcs/（D84 回潮）: {offenders}"
        )

    def test_known_vcs_import_sites_are_toplevel_documented(self):
        from src.kernel.worker_package import MANIFEST
        importers = _discover_toplevel_vcs_importers()
        covered = [p for p in MANIFEST if p.endswith("/") and "runtime/vcs" in p]
        assert covered, "MANIFEST 缺 src/domains/runtime/vcs/（动态发现到顶层 importer 时必须入包）"
        for rel in importers:
            assert os.path.isfile(os.path.join(_ROOT, rel)), f"动态扫码文件消失: {rel}"

    def test_vcs_package_dependency_free_of_third_party(self):
        import sys
        std_mods = set(sys.stdlib_module_names)
        offenders = []
        for dirpath, _dirs, files in os.walk(os.path.join(_SRC, "vcs")):
            if "__pycache__" in dirpath:
                continue
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, _ROOT)
                tree = ast.parse(open(path, encoding="utf-8").read())
                for node in ast.walk(tree):
                    mods = []
                    if isinstance(node, ast.Import):
                        mods = [a.name.split(".")[0] for a in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        mods = [node.module.split(".")[0]]
                    for m in mods:
                        if m not in std_mods and not m.startswith("src"):
                            offenders.append(f"{rel}: import {m}")
        assert not offenders, (
            f"src/vcs 引入第三方依赖（worker 闭包需同步 requirements-worker.txt）: {offenders}"
        )
