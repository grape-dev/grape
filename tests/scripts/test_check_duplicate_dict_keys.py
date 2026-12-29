from __future__ import annotations

import importlib.util
import os
import sys

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check_duplicate_dict_keys.py")

_spec = importlib.util.spec_from_file_location("check_duplicate_dict_keys_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def test_scan_detects_duplicate_literal_key(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text("D = {'name': 1, 'name': 2}\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert len(hits) == 1
    assert "'name'" in hits[0]


def test_scan_detects_equivalent_string_quotes(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text('D = {"name": 1, \'name\': 2}\n', encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert len(hits) == 1


def test_scan_detects_int_bool_collision(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text("D = {1: 'x', True: 'y'}\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert len(hits) == 1


def test_scan_ignores_distinct_keys(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text("D = {'a': 1, 'b': 2, 1: 'x'}\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert not hits


def test_scan_reports_syntax_error(tmp_path):
    src = tmp_path / "bad.py"
    src.write_text("D = {\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not hits
    assert len(errors) == 1


def test_main_fails_on_duplicate(monkeypatch, tmp_path):
    target = tmp_path / "src"
    target.mkdir()
    (target / "mod.py").write_text("D = {'k': 1, 'k': 2}\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check_duplicate_dict_keys.py", str(target)])
    assert gate.main() == 1


def test_main_passes_on_clean_tree(monkeypatch, tmp_path):
    target = tmp_path / "src"
    target.mkdir()
    (target / "mod.py").write_text("D = {'k': 1, 'other': 2}\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check_duplicate_dict_keys.py", str(target)])
    assert gate.main() == 0
