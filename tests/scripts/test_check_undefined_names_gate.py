from __future__ import annotations

import importlib.util
import json
import os
import sys

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check_undefined_names.py")

_spec = importlib.util.spec_from_file_location("check_undefined_names_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
undef = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(undef)

CORRUPT = "{ 不是 JSON"


def _main(monkeypatch, tmp_path, *, baseline_text: str, argv: list[str],
          hits: list[str]) -> tuple[int, object]:
    root = tmp_path / "repo"
    (root / "configs").mkdir(parents=True)
    baseline = root / "configs" / "undefined_names_baseline.json"
    baseline.write_text(baseline_text, encoding="utf-8")
    monkeypatch.setattr(undef, "ROOT", root)
    monkeypatch.setattr(undef, "BASELINE", baseline)
    monkeypatch.setattr(undef, "_count", lambda: (len(hits), "ruff", list(hits)))
    monkeypatch.setattr(sys, "argv", ["check_undefined_names.py", *argv])
    return undef.main(), baseline


class TestCorruptBaseline:
    def test_corrupt_baseline_fails_closed_without_update(self, monkeypatch, tmp_path):
        rc, _ = _main(monkeypatch, tmp_path, baseline_text=CORRUPT, argv=[], hits=[])
        assert rc == 1

    def test_update_rebuilds_corrupt_baseline(self, monkeypatch, tmp_path):
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update"], hits=[])
        assert rc == 0
        data = json.loads(baseline.read_text(encoding="utf-8"))
        assert data["undefined_names"] == 0

    def test_update_rebuild_of_corrupt_baseline_requires_allow_when_nonzero(
            self, monkeypatch, tmp_path):
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update"], hits=["src/a.py:1: F821 x"])
        assert rc == 1
        assert baseline.read_text(encoding="utf-8") == CORRUPT

    def test_update_rebuild_with_allow_writes_nonzero_baseline(
            self, monkeypatch, tmp_path):
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update", "--allow-increase"],
                             hits=["src/a.py:1: F821 x"])
        assert rc == 0
        data = json.loads(baseline.read_text(encoding="utf-8"))
        assert data["undefined_names"] == 1
