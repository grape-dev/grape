"""Issue #4925：worker 代码指纹可复现回归。

两处缺陷：
1. ``_manifest_version()`` 的 legacy shim 段按 ``packaging/legacy-entry-src`` 取源，
   而 MANIFEST 不含 packaging/、包内 ``src/runtime/*`` 仅构建期注入 → 安装态计 0 条，
   全新安装恒报 VERSION 不一致；
2. ``os.walk`` 的 ``dirs`` 未排序 → 目录物理创建序进入 hash 输入，同内容跨机指纹不同。

验收：安装态树（无 packaging/）与构建态树（有 packaging/legacy-entry-src/）指纹相等；
内容一致、目录创建序不同的两棵树指纹相等。
"""
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)

SHIM_FILES = ("__init__.py", "agent.py", "cloud_worker.py")
SHIM_BODY = {
    "__init__.py": '"""legacy shim"""\n',
    "agent.py": "from src.domains.runtime.engine.agent import main\n",
    "cloud_worker.py": "from src.domains.runtime.engine.agent import main\n",
}


def _write(root, rel, body):
    fp = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "w", encoding="utf-8") as f:
        f.write(body)


def _patch(monkeypatch, wp, root, manifest, legacy_src):
    monkeypatch.setattr(wp, "ROOT", str(root))
    monkeypatch.setattr(wp, "MANIFEST", manifest)
    monkeypatch.setattr(wp, "LEGACY_ENTRY_SRC", str(legacy_src))


def test_install_state_fingerprint_equals_build_state(tmp_path, monkeypatch):
    """构建态（有 packaging/legacy-entry-src）与安装态（包内 src/runtime/*）指纹相等。"""
    import src.kernel.worker_package as wp

    manifest = ["src/__init__.py", "src/kernel/"]

    build_root = tmp_path / "build"
    _write(build_root, "src/__init__.py", "")
    _write(build_root, "src/kernel/config.py", "X = 1\n")
    legacy_src = build_root / "packaging" / "legacy-entry-src"
    for name in SHIM_FILES:
        _write(legacy_src, os.path.join("runtime", name), SHIM_BODY[name])

    _patch(monkeypatch, wp, build_root, manifest, legacy_src)
    build_fp = wp._manifest_version()

    # 安装态：解压后的包只剩 src/runtime/*，没有 packaging/。
    install_root = tmp_path / "install"
    _write(install_root, "src/__init__.py", "")
    _write(install_root, "src/kernel/config.py", "X = 1\n")
    for name in SHIM_FILES:
        _write(install_root, os.path.join("src", "runtime", name), SHIM_BODY[name])

    _patch(monkeypatch, wp, install_root, manifest, install_root / "packaging" / "legacy-entry-src")
    install_fp = wp._manifest_version()

    assert build_fp == install_fp, (
        f"安装态指纹 {install_fp} != 构建态指纹 {build_fp}："
        "shim 段哈希源必须随包走（src/runtime/*）"
    )


def test_build_tree_residual_src_runtime_ignored(tmp_path, monkeypatch):
    """构建树残留与 packaging 源内容不同的 src/runtime，指纹须等于安装态指纹。

    M-1 回归：判据须以 ``legacy_entry_members()``（packaging/legacy-entry-src）优先，
    不能因构建机残留旧 src/runtime 就改用它取源——否则构建期注入用的是 packaging
    源、指纹却哈希残留副本，构建态与安装态指纹分叉。
    """
    import src.kernel.worker_package as wp

    manifest = ["src/__init__.py", "src/kernel/"]

    # 安装态：src/runtime/* = packaging 源内容。
    install_root = tmp_path / "install"
    _write(install_root, "src/__init__.py", "")
    _write(install_root, "src/kernel/config.py", "X = 1\n")
    for name in SHIM_FILES:
        _write(install_root, os.path.join("src", "runtime", name), SHIM_BODY[name])
    _patch(monkeypatch, wp, install_root, manifest, install_root / "packaging" / "legacy-entry-src")
    install_fp = wp._manifest_version()

    # 构建态：packaging 源与上一致，但构建树里残留了内容不同的 src/runtime。
    build_root = tmp_path / "build_residual"
    _write(build_root, "src/__init__.py", "")
    _write(build_root, "src/kernel/config.py", "X = 1\n")
    legacy_src = build_root / "packaging" / "legacy-entry-src"
    for name in SHIM_FILES:
        _write(legacy_src, os.path.join("runtime", name), SHIM_BODY[name])
        _write(build_root, os.path.join("src", "runtime", name), "# stale leftover\n")
    _patch(monkeypatch, wp, build_root, manifest, legacy_src)
    build_fp = wp._manifest_version()

    assert build_fp == install_fp, (
        f"构建树残留 src/runtime 时指纹 {build_fp} != 安装态指纹 {install_fp}："
        "指纹源须以 packaging/legacy-entry-src 优先，不得采信残留副本"
    )


def test_fingerprint_independent_of_directory_creation_order(tmp_path, monkeypatch):
    """内容一致、目录创建顺序不同的两棵树指纹相等。"""
    import src.kernel.worker_package as wp

    manifest = ["src/"]
    dirs = ["zebra", "alpha", "mike"]
    files = {"__init__.py": "", "mod.py": "VALUE = 42\n"}

    def make_tree(root, order):
        _write(root, "src/__init__.py", "")
        for d in order:
            for name, body in files.items():
                _write(root, os.path.join("src", d, name), body)

    tree_a = tmp_path / "order_a"
    tree_b = tmp_path / "order_b"
    make_tree(tree_a, dirs)
    make_tree(tree_b, list(reversed(dirs)))

    _patch(monkeypatch, wp, tree_a, manifest, tree_a / "nonexistent")
    fp_a = wp._manifest_version()
    _patch(monkeypatch, wp, tree_b, manifest, tree_b / "nonexistent")
    fp_b = wp._manifest_version()

    assert fp_a == fp_b, f"目录创建序不同导致指纹不同：{fp_a} != {fp_b}"


def test_runtime_state_still_excluded_from_fingerprint(tmp_path, monkeypatch):
    """非代码变更（data/logs/cache 等）仍不影响指纹，_EXCLUDE_DIR_NAMES 语义不回退。"""
    import src.kernel.worker_package as wp

    manifest = ["src/"]
    root = tmp_path / "tree"
    _write(root, "src/__init__.py", "")
    _write(root, "src/mode.py", "MODE = 'x'\n")
    _patch(monkeypatch, wp, root, manifest, root / "nonexistent")
    before = wp._manifest_version()

    _write(root, "src/data/runtime_state.json", '{"a": 1}')
    _write(root, "src/logs/worker.log", "noise")
    _write(root, "src/cache/blob.bin", "junk")
    after = wp._manifest_version()

    assert before == after, "运行期状态目录不应进入代码指纹"