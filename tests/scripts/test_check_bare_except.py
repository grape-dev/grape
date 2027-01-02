from __future__ import annotations

import importlib.util
import os
import sys

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check_bare_except.py")

_spec = importlib.util.spec_from_file_location("check_bare_except_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def test_scan_detects_bare_except(tmp_path):
    (tmp_path / "mod.py").write_text("try:\n    pass\nexcept:\n    pass\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert len(hits) == 1
    assert "mod.py:3" in hits[0]


def test_scan_accepts_except_exception(tmp_path):
    (tmp_path / "mod.py").write_text(
        "try:\n    pass\nexcept Exception:\n    pass\n", encoding="utf-8"
    )
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert not hits


def test_scan_skips_vendored_dependencies(tmp_path):
    vendored = tmp_path / "node_modules" / "pkg"
    vendored.mkdir(parents=True)
    (vendored / "mod.py").write_text("try:\n    pass\nexcept:\n    pass\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert not hits


def test_scan_reports_syntax_error(tmp_path):
    (tmp_path / "bad.py").write_text("try:\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not hits
    assert len(errors) == 1


def test_main_fails_on_bare_except(monkeypatch, tmp_path):
    target = tmp_path / "src"
    target.mkdir()
    (target / "mod.py").write_text("try:\n    pass\nexcept:\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check_bare_except.py", str(target)])
    assert gate.main() == 1


def test_main_passes_on_clean_tree(monkeypatch, tmp_path):
    target = tmp_path / "src"
    target.mkdir()
    (target / "mod.py").write_text(
        "try:\n    pass\nexcept Exception:\n    pass\n", encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", ["check_bare_except.py", str(target)])
    assert gate.main() == 0
