import re

import pytest

from src.kernel import worker_package as wp


BASH_SCRIPTS = ("scripts/install-worker.sh", "scripts/install-pull.sh")


def _bash_deps(path="scripts/install-worker.sh"):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    m = re.search(r'^WORKER_DEPS="([^"]+)"', src, re.M)
    assert m, f"bash WORKER_DEPS list not found in {path}"
    return [wp._dep_base_name(d) for d in m.group(1).split() if d]


def _py_deps():
    return [wp._dep_base_name(d) for d in wp.WORKER_DEPS]


class TestWorkerDepsListsSync:
    @pytest.mark.parametrize("script", BASH_SCRIPTS)
    def test_bash_list_covers_python_deps(self, script):
        py = set(_py_deps())
        bash = set(_bash_deps(script))
        missing = py - bash
        assert not missing, (
            f"{script} bash WORKER_DEPS missing entries present in "
            f"worker_package.WORKER_DEPS: {sorted(missing)} "
            f"(bash list: {sorted(bash)}; py list: {sorted(py)})")

    @pytest.mark.parametrize("script", BASH_SCRIPTS)
    def test_no_bash_list_drops_python_deps(self, script):
        py = set(_py_deps())
        bash = set(_bash_deps(script))
        extra = bash - py
        assert not extra, (
            f"{script} bash WORKER_DEPS carries entries absent from "
            f"worker_package.WORKER_DEPS: {sorted(extra)}")


class TestWorkerManifestImportClosure:
    def test_manifest_covers_manifest_imports(self):
        missing = wp.worker_manifest_import_closure()
        assert not missing, (
            "worker_package: MANIFEST 未覆盖顶层依赖模块: " + ", ".join(
                f"{src} -> {dotted} -> {rel}" for src, dotted, rel in missing))
