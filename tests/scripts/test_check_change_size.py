"""Issue #5993 C 档：scripts/check_change_size.py 正反用例。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_change_size.py"
spec = importlib.util.spec_from_file_location("check_change_size", _SCRIPT)
gate = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(gate)


def test_new_file_under_limit_passes():
    result = gate.evaluate("400\t0\tnew.py\n", "A\tnew.py",
                           new_file_limit=400, total_limit=800)
    assert result["violations"] == []


def test_new_file_over_limit_is_rejected():
    result = gate.evaluate("401\t0\tnew.py\n", "A\tnew.py",
                           new_file_limit=400, total_limit=800)
    assert [v["kind"] for v in result["violations"]] == ["new-file-too-large"]


def test_existing_file_large_diff_not_misjudged_as_new_file():
    result = gate.evaluate("500\t0\texisting.py\n", "M\texisting.py",
                           new_file_limit=400, total_limit=800)
    assert result["violations"] == []


def test_total_change_over_limit_is_rejected():
    result = gate.evaluate("500\t301\ta.py\n", "M\ta.py",
                           new_file_limit=400, total_limit=800)
    assert [v["kind"] for v in result["violations"]] == ["total-change-too-large"]


def test_warn_mode_does_not_fail(monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "collect",
                        lambda base, head: {"total": 900,
                                            "violations": [{"message": "too large"}]})
    assert gate.main(["--warn"]) == 0
    assert gate.main([]) == 1
