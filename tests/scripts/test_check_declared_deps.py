"""Issue #7578 — 依赖清单驱动的安装预检。

审查环境只按声明装包：缺 `cubesandbox` 时 pytest 在收集阶段 ImportError（rc=2）整轮中断，
其余用例结果一并丢失，运维也拿不到「该补哪个包」。本套用例锁四条契约：清单派生与
分发名→import 名映射、缺失判定与 pip 建议、CLI 退出码、安装脚本清单未落后于 pyproject。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _REPO / "scripts" / "check_declared_deps.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_declared_deps", _SCRIPT)
    assert spec and spec.loader, "scripts/check_declared_deps.py 缺失"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def dep_check():
    return _load()


def _all_present(_module):
    return True


class TestManifestDerivation:
    def test_derives_modules_from_declared_dists(self, dep_check):
        """分发包名与 import 名不一致的包必须被映射对，否则已装包会被判成缺失。"""
        manifest = dep_check.derive_manifest(str(_REPO))
        pairs = {pkg: module for specs in manifest.values()
                 for pkg, module in dep_check.expected_modules(specs)}

        assert pairs["python-jose[cryptography]>=3.3"] == "jose"
        assert pairs["pyyaml>=6.0"] == "yaml"
        assert pairs["SQLAlchemy>=2.0"] == "sqlalchemy"
        assert pairs["DBUtils>=3.0"] == "dbutils"
        assert pairs["python-multipart>=0.0.9"] == "multipart"
        assert pairs["cubesandbox>=0.7"] == "cubesandbox"

    def test_core_and_worker_come_from_their_declaration(self, dep_check):
        """core 只取 pyproject 主依赖；worker 取 [worker] extra + requirements-worker.txt。"""
        manifest = dep_check.derive_manifest(str(_REPO))
        core = {dep_check.normalized_dist(spec) for spec in manifest["core"]}
        worker = {dep_check.normalized_dist(spec) for spec in manifest["worker"]}

        assert {"fastapi", "croniter", "python-jose", "cubesandbox"} <= core
        assert {"cubesandbox", "cryptography", "openpyxl", "opentelemetry-sdk"} <= worker
        # ruff 是 F811 门禁的 CLI 工具，不在运行期模块集里（缺席由 check-all 的 SKIP 承接）
        assert "ruff" in worker
        assert "ruff" not in {dep_check.normalized_dist(spec)
                              for spec, _ in dep_check.expected_modules(manifest["worker"])}

    def test_31_fallback_parse_matches_tomllib(self, dep_check):
        """Python 3.10 无 tomllib 时的窄解析必须与 tomllib 读出同一份依赖清单。"""
        tomllib = pytest.importorskip("tomllib")
        text = (_REPO / "pyproject.toml").read_text(encoding="utf-8")
        expected = tomllib.loads(text)["project"]

        fallback = dep_check._pyproject_from_text(text)["project"]

        assert fallback["dependencies"] == expected["dependencies"]
        assert fallback["optional-dependencies"]["worker"] == expected["optional-dependencies"]["worker"]


class TestMissingDetection:
    def test_missing_reports_group_spec_and_import_name(self, dep_check):
        manifest = {"core": ["fastapi>=0.100"], "worker": ["cubesandbox>=0.7"]}
        missing = dep_check.find_missing(manifest, probe=lambda mod: mod != "cubesandbox")

        assert [(group, spec, module) for group, spec, module in missing] == [
            ("worker", "cubesandbox>=0.7", "cubesandbox")
        ]

    def test_complete_environment_reports_nothing(self, dep_check):
        manifest = dep_check.derive_manifest(str(_REPO))
        assert dep_check.find_missing(manifest, probe=_all_present) == []


class TestCliExitCode:
    def test_missing_dependency_fails_loudly_with_pip_hint(self, dep_check, capsys):
        rc = dep_check.main(["--root", str(_REPO), "--group", "worker"],
                            probe=lambda mod: mod != "cubesandbox")

        out = capsys.readouterr().out
        assert rc == 1
        assert "cubesandbox" in out
        assert "pip install" in out

    def test_complete_environment_exits_zero(self, dep_check, capsys):
        rc = dep_check.main(["--root", str(_REPO), "--group", "core"], probe=_all_present)

        assert rc == 0
        assert "pip install" not in capsys.readouterr().out


class TestInstallScriptsCoverDeclaredWorkerDeps:
    def test_install_worker_shell_list_is_not_behind_pyproject(self, dep_check):
        """回归守卫：2026-11-10 / 12-03 两次「pyproject 加了、bash 硬列表没跟上」同形事故。"""
        assert dep_check.check_install_scripts(str(_REPO)) == []