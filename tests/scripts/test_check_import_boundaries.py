import importlib.util
from pathlib import Path

import pytest


def _load_gate():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "check_import_boundaries", root / "scripts" / "check_import_boundaries.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runtime_reverse_import_and_alias_are_detected(tmp_path):
    gate = _load_gate()
    runtime = tmp_path / "src" / "domains" / "runtime"
    api = tmp_path / "src" / "api"
    runtime.mkdir(parents=True)
    api.mkdir(parents=True)
    (runtime / "new_mod.py").write_text("from src.api.main import thing\n", encoding="utf-8")
    (api / "alias_mod.py").write_text(
        "import sys as _sys\nimport src.kernel.config as _impl\n_sys.modules[__name__] = _impl\n",
        encoding="utf-8")
    reverse = gate.collect_reverse_imports(runtime)
    aliases = gate.find_alias_files(api)
    violations = gate.evaluate(
        reverse, aliases, {"reverse_imports": {}, "alias_files": []},
        runtime_root=runtime, api_root=api)
    assert any("new_mod.py" in v for v in violations)
    assert any("alias_mod.py" in v for v in violations)


def test_baseline_allows_legacy_counts_but_not_growth(tmp_path):
    gate = _load_gate()
    runtime = tmp_path / "src" / "domains" / "runtime"
    api = tmp_path / "src" / "api"
    runtime.mkdir(parents=True)
    api.mkdir(parents=True)
    (runtime / "legacy.py").write_text(
        "from src.api.main import a\nfrom src.api.main import b\n", encoding="utf-8")
    reverse = gate.collect_reverse_imports(runtime)
    baseline = {"reverse_imports": {next(iter(reverse)): 2}, "alias_files": []}
    assert gate.evaluate(reverse, [], baseline, runtime_root=runtime, api_root=api) == []
    (runtime / "legacy.py").write_text(
        "from src.api.main import a\nfrom src.api.main import b\nfrom src.api.main import c\n",
        encoding="utf-8")
    reverse = gate.collect_reverse_imports(runtime)
    assert gate.evaluate(reverse, [], baseline, runtime_root=runtime, api_root=api)


def test_repository_baseline_is_clean():
    gate = _load_gate()
    assert gate.evaluate(
        gate.collect_reverse_imports(), gate.find_alias_files(), gate.load_baseline()) == []
