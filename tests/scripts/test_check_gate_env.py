"""Issue #5417：门禁环境探测（scripts/check_gate_env.py）正反用例。

缺陷面：探测把缺失项与声明来源一起报出，门禁才分得清「环境缺包」与「PR 真失败」；
退出码 3 是 make 前置依赖的契约（缺依赖必须先停，不落到 ModuleNotFoundError）。
"""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_gate_env.py"
spec = importlib.util.spec_from_file_location("check_gate_env", _SCRIPT)
gate = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(gate)

_ALL_PRESENT = lambda name, *a, **kw: object()  # noqa: E731
_APP_OK = lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", "")  # noqa: E731


def _app_missing(module: str):
    def _run(*a, **kw):
        return subprocess.CompletedProcess(
            a[0], 1, "", f"Traceback (most recent call last):\nModuleNotFoundError: No module named '{module}'\n")
    return _run


def test_missing_toolchain_reports_declaring_source():
    report = gate.collect_report(
        find_spec=lambda name, *a, **kw: None if name == "pytest" else object(),
        run=_APP_OK,
    )
    assert report["ok"] is False
    item = next(i for i in report["missing"] if i["module"] == "pytest")
    assert "pyproject.toml [dev]" in item["declared_by"]
    assert "pytest" in item["requirement"]


def test_app_import_failure_reports_top_level_module_and_source():
    report = gate.collect_report(find_spec=_ALL_PRESENT, run=_app_missing("uvicorn.protocols"))
    assert report["ok"] is False
    item = next(i for i in report["missing"] if i["module"] == "uvicorn")
    assert "pyproject.toml dependencies" in item["declared_by"]


def test_undeclared_missing_module_is_labelled():
    report = gate.collect_report(find_spec=_ALL_PRESENT, run=_app_missing("some_private_pkg"))
    item = next(i for i in report["missing"] if i["module"] == "some_private_pkg")
    assert item["declared_by"] == "undeclared"


def test_non_module_import_error_not_reported_as_missing():
    def _run(*a, **kw):
        return subprocess.CompletedProcess(a[0], 1, "", "RuntimeError: boom\n")

    report = gate.collect_report(find_spec=_ALL_PRESENT, run=_run)
    assert report["ok"] is True and report["missing"] == []
    assert report["import_error"].endswith("boom")


def test_ok_when_everything_present():
    report = gate.collect_report(find_spec=_ALL_PRESENT, run=_APP_OK)
    assert report["ok"] is True and report["missing"] == []


def test_main_exit_code_contract(monkeypatch, capsys):
    monkeypatch.setattr(gate, "collect_report", lambda *a, **kw: {"ok": False, "python": "x", "root": ".", "missing": [
        {"module": "pytest", "requirement": "pytest", "declared_by": "pyproject.toml [dev]",
         "used_by": "make test"},
    ], "import_error": None})
    assert gate.main([]) == gate.MISSING_EXIT
    assert "环境缺失" in capsys.readouterr().out

    monkeypatch.setattr(gate, "collect_report", lambda *a, **kw: {
        "ok": True, "python": "x", "root": ".", "missing": [], "import_error": None})
    assert gate.main([]) == 0
    assert capsys.readouterr().out == ""


def test_main_import_error_is_code_failure_not_environment(monkeypatch, capsys):
    monkeypatch.setattr(gate, "collect_report", lambda *a, **kw: {
        "ok": True, "python": "x", "root": ".", "missing": [],
        "import_error": "RuntimeError: boom"})
    assert gate.main([]) == 1
    out = capsys.readouterr().out
    assert "导入链失败（非环境缺失）" in out and "boom" in out
